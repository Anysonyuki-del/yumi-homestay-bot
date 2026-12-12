from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    BusinessTaskType,
    CustomerIdentityProvider,
    JobStatus,
    Language,
    MessageOrigin,
    ReminderStatus,
    ReminderType,
)
from homestay_bot.domain.errors import OperationRefused
from homestay_bot.domain.models import (
    AuditLog,
    Base,
    BusinessTask,
    Conversation,
    Customer,
    CustomerIdentity,
    Job,
    LifecycleReminder,
    Message,
    PropertyProfile,
    StayOrder,
)
from homestay_bot.repositories.jobs import SQLAlchemyJobRepository
from homestay_bot.repositories.lifecycle_reminders import (
    SQLAlchemyLifecycleReminderRepository,
    fail_scheduled_reminder,
)
from homestay_bot.repositories.operations import (
    SQLAlchemyOperationsRepository,
)
from homestay_bot.services.business_task_service import BusinessTaskService
from homestay_bot.services.lifecycle_reminders import LifecycleReminderService


async def seed_order_context(session):
    """建立两位客户，供客户隔离和消息计数测试使用。"""
    target = Customer(display_name="订单客户")
    other = Customer(display_name="其他客户")
    property_profile = PropertyProfile(
        id=101,
        title="长江中心",
        district="武昌区",
        address_hint="地铁站步行约 5 分钟",
        parking_instructions="到店前联系管家确认车位",
    )
    session.add_all([target, other, property_profile])
    await session.flush()
    order = StayOrder(
        hostex_reservation_code="R-1",
        stay_code="S-1",
        customer_id=target.id,
        property_id=property_profile.id,
        check_in_date=date(2026, 8, 2),
        check_out_date=date(2026, 8, 3),
        status="confirmed",
    )
    target_conversation = Conversation(
        customer_id=target.id,
        open_kfid="wk-target",
        external_userid="wm-target",
        language=Language.ZH,
    )
    other_conversation = Conversation(
        customer_id=other.id,
        open_kfid="wk-other",
        external_userid="wm-other",
        language=Language.ZH,
    )
    session.add_all([order, target_conversation, other_conversation])
    await session.flush()
    session.add_all(
        [
            CustomerIdentity(
                customer_id=target.id,
                provider=CustomerIdentityProvider.WECOM_KF,
                external_id="wm-target",
                is_verified=True,
            ),
            CustomerIdentity(
                customer_id=other.id,
                provider=CustomerIdentityProvider.WECOM_KF,
                external_id="wm-other",
                is_verified=True,
            ),
            Message(
                conversation_id=target_conversation.id,
                external_message_id="target-guest",
                origin=MessageOrigin.GUEST,
                message_type="text",
                content="明天见",
                sent_at=datetime(2026, 8, 1, 8, tzinfo=UTC),
            ),
            Message(
                conversation_id=target_conversation.id,
                external_message_id="target-bot",
                origin=MessageOrigin.BOT,
                message_type="text",
                content="好的",
                sent_at=datetime(2026, 8, 1, 8, 1, tzinfo=UTC),
            ),
            Message(
                conversation_id=target_conversation.id,
                external_message_id="target-servicer",
                origin=MessageOrigin.SERVICER,
                message_type="text",
                content="欢迎入住",
                sent_at=datetime(2026, 8, 1, 8, 2, tzinfo=UTC),
            ),
            Message(
                conversation_id=other_conversation.id,
                external_message_id="other-newer",
                origin=MessageOrigin.GUEST,
                message_type="text",
                content="不属于订单客户",
                sent_at=datetime(2026, 8, 1, 9, tzinfo=UTC),
            ),
        ]
    )
    await session.flush()
    return order


@pytest.mark.asyncio
async def test_reminder_is_idempotent_and_context_is_customer_isolated() -> None:
    """提醒唯一，且只能使用订单客户已验证的最近微信会话。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        fields = {
            "order_id": order.id,
            "reminder_type": ReminderType.PRE_ARRIVAL,
            "scheduled_local_date": date(2026, 8, 1),
            "scheduled_at": datetime(2026, 8, 1, 10, tzinfo=UTC),
        }

        first = await repository.ensure_reminder(**fields)
        second = await repository.ensure_reminder(**fields)
        context = await repository.require_send_context(first.id, now=fields["scheduled_at"])
        await session.commit()

        count = await session.scalar(
            select(func.count(LifecycleReminder.id))
        )
        assert first.id == second.id
        assert count == 1
        assert context.open_kfid == "wk-target"
        assert context.external_userid == "wm-target"
        assert context.last_guest_at == datetime(
            2026, 8, 1, 8, tzinfo=UTC
        )
        assert context.sent_count == 2

    await engine.dispose()


@pytest.mark.asyncio
async def test_accepted_and_async_failure_create_safe_manual_task() -> None:
    """平台受理后仍可按异步失败转为幂等人工联系任务。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        reminder = await repository.ensure_reminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=date(2026, 8, 1),
            scheduled_at=datetime(2026, 8, 1, 10, tzinfo=UTC),
        )
        await repository.mark_platform_accepted(
            reminder.id,
            "accepted-msg-1",
        )
        service = LifecycleReminderService(
            repository,
            AsyncMock(),
            AsyncMock(),
            BusinessTaskService(SQLAlchemyOperationsRepository(session)),
        )
        # 已受理的提醒不能被迟到的作业失败回调接管，真正的失败回执必须仍可派单。
        await fail_scheduled_reminder(session, reminder.id, "send_result_uncertain")
        assert reminder.status is ReminderStatus.PLATFORM_ACCEPTED
        assert await service.handle_send_failure("accepted-msg-1", 10)
        assert await service.handle_send_failure("accepted-msg-1", 10)
        await session.commit()

        task = await session.scalar(select(BusinessTask))
        audits = list(
            (
                await session.scalars(
                    select(AuditLog)
                    .where(
                        AuditLog.target_type.in_(
                            ["lifecycle_reminder", "business_task"]
                        )
                    )
                    .order_by(AuditLog.id)
                )
            ).all()
        )

        assert reminder.status is ReminderStatus.MANUAL_FOLLOWUP
        assert reminder.external_message_id == "accepted-msg-1"
        assert reminder.failure_reason == "wecom_fail_10"
        assert task is not None
        assert task.task_type is BusinessTaskType.MANUAL_CONTACT
        assert task.status is BusinessTaskStatus.PENDING_CONFIRMATION
        assert "客户拒收" in task.description
        assert (
            await session.scalar(select(func.count(BusinessTask.id)))
            == 1
        )
        assert "订单客户" not in str([item.details for item in audits])

        await repository.resolve_many([reminder.id], 1)
        assert await service.handle_send_failure("accepted-msg-1", 10)
        assert reminder.status is ReminderStatus.RESOLVED

    await engine.dispose()


@pytest.mark.asyncio
async def test_cancel_for_order_only_closes_scheduled_reminders() -> None:
    """订单取消只撤销尚未发送的提醒，并保持历史平台受理记录。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        scheduled = await repository.ensure_reminder(
            order_id=order.id,
            reminder_type=ReminderType.ARRIVAL_DAY,
            scheduled_local_date=date(2026, 8, 2),
            scheduled_at=datetime(2026, 8, 2, 2, tzinfo=UTC),
        )
        accepted = await repository.ensure_reminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=date(2026, 8, 1),
            scheduled_at=datetime(2026, 8, 1, 10, tzinfo=UTC),
        )
        await repository.mark_platform_accepted(accepted.id, "msg-history")

        changed = await repository.cancel_for_order(order.id)
        await session.commit()

        assert changed == 1
        assert scheduled.status is ReminderStatus.CANCELLED
        assert accepted.status is ReminderStatus.PLATFORM_ACCEPTED

    await engine.dispose()


@pytest.mark.asyncio
async def test_reschedule_cancels_obsolete_pending_reminder() -> None:
    """订单改期后旧日期提醒必须撤销，避免旧任务误发。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        obsolete = await repository.ensure_reminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=date(2026, 7, 31),
            scheduled_at=datetime(2026, 7, 31, 10, tzinfo=UTC),
        )

        changed = await repository.cancel_obsolete_for_order(
            order.id,
            [
                (ReminderType.PRE_ARRIVAL, date(2026, 8, 1)),
                (ReminderType.ARRIVAL_DAY, date(2026, 8, 2)),
            ],
        )
        await session.commit()

        assert changed == 1
        assert obsolete.status is ReminderStatus.CANCELLED
        assert obsolete.failure_reason == "order_rescheduled"

    await engine.dispose()


@pytest.mark.asyncio
async def test_reconfirmed_same_dates_rearms_cancelled_schedule() -> None:
    """取消后按相同日期恢复的订单必须重新激活唯一提醒和旧任务。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        fields = {
            "order_id": order.id,
            "reminder_type": ReminderType.PRE_ARRIVAL,
            "scheduled_local_date": date(2026, 8, 1),
            "scheduled_at": datetime(2026, 8, 1, 10, tzinfo=UTC),
        }
        reminder = await repository.ensure_reminder(**fields)
        job = Job(
            job_type="lifecycle_send",
            dedupe_key="lifecycle:1:pre_arrival:2026-08-01",
            payload={"reminder_id": reminder.id},
            status=JobStatus.COMPLETED,
            attempts=1,
            available_at=fields["scheduled_at"],
        )
        session.add(job)
        await repository.cancel_for_order(order.id)

        reactivated = await repository.ensure_reminder(**fields)
        await session.commit()

        assert reactivated.id == reminder.id
        assert reactivated.status is ReminderStatus.SCHEDULED
        assert reactivated.failure_reason is None
        assert job.status is JobStatus.PENDING
        assert job.attempts == 0

    await engine.dispose()


@pytest.mark.asyncio
async def test_resolve_many_gives_manual_followup_an_exit() -> None:
    """人工跟进必须有出口，否则「待我关注」只增不减。

    提醒转入人工跟进后原本再也出不来：它是否显示在关注页取决于那条派生任务
    是否还在、还停在哪一格，而任务被处理或被永久删除都是完全合法的操作。
    RESOLVED 把判据交还给提醒自己。
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        first = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.ARRIVAL_DAY,
            scheduled_local_date=date(2026, 8, 2),
            scheduled_at=datetime(2026, 8, 2, 1, tzinfo=UTC),
            status=ReminderStatus.MANUAL_FOLLOWUP,
        )
        second = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=date(2026, 8, 1),
            scheduled_at=datetime(2026, 8, 1, 1, tzinfo=UTC),
            status=ReminderStatus.MANUAL_FOLLOWUP,
        )
        session.add_all([first, second])
        await session.commit()

        resolved = await repository.resolve_many([first.id, second.id], 1)
        await session.commit()

        assert resolved == 2
        assert first.status is ReminderStatus.RESOLVED
        assert second.status is ReminderStatus.RESOLVED

    await engine.dispose()


@pytest.mark.asyncio
async def test_resolve_many_refuses_the_whole_batch_on_a_wrong_state() -> None:
    """混入非人工跟进的提醒时整批拒绝，与批量归档、批量删除同一种失败方式。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        followup = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.ARRIVAL_DAY,
            scheduled_local_date=date(2026, 8, 2),
            scheduled_at=datetime(2026, 8, 2, 1, tzinfo=UTC),
            status=ReminderStatus.MANUAL_FOLLOWUP,
        )
        scheduled = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=date(2026, 8, 1),
            scheduled_at=datetime(2026, 8, 1, 1, tzinfo=UTC),
            status=ReminderStatus.SCHEDULED,
        )
        session.add_all([followup, scheduled])
        await session.commit()

        with pytest.raises(OperationRefused) as refused:
            await repository.resolve_many([followup.id, scheduled.id], 1)

        assert str(scheduled.id) in str(refused.value)
        assert followup.status is ReminderStatus.MANUAL_FOLLOWUP

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected", "sends"),
    [
        ("cancel", ReminderStatus.CANCELLED, 0),
        ("expired", ReminderStatus.CANCELLED, 0),
        ("reschedule", ReminderStatus.CANCELLED, 0),
        ("midnight", ReminderStatus.CANCELLED, 0),
        ("quota", ReminderStatus.MANUAL_FOLLOWUP, 0),
        ("property", ReminderStatus.PLATFORM_ACCEPTED, 1),
        ("cancel_during_send", ReminderStatus.CANCELLED, 1),
        ("cancel_during_timeout", ReminderStatus.CANCELLED, 1),
    ],
)
async def test_delivery_rechecks_after_external_work(tmp_path, change, expected, sends) -> None:
    """模拟天气或发送期间另一事务先提交，验证旧会话不能误发、覆盖撤销或派错任务。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reminders.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        order = await seed_order_context(session)
        repository = SQLAlchemyLifecycleReminderRepository(session)
        now = datetime(2026, 8, 1, 10, tzinfo=UTC)
        reminder = await repository.ensure_reminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=date(2026, 8, 1),
            scheduled_at=now,
        )
        await session.commit()
        active_transactions = []

        async def cancel_order() -> None:
            """按同步流程同时撤销订单和计划。"""
            async with factory.begin() as other:
                current = await other.get(StayOrder, order.id)
                current.status = "cancelled"
                await SQLAlchemyLifecycleReminderRepository(other).cancel_for_order(order.id)

        async def forecast(district, target_date):
            """在准备天气期间改变订单、发送额度或武汉日期。"""
            nonlocal now
            active_transactions.append(session.in_transaction())
            if change == "cancel":
                await cancel_order()
            elif change == "midnight":
                now = datetime(2026, 8, 1, 16, tzinfo=UTC)
            else:
                async with factory.begin() as other:
                    current = await other.get(StayOrder, order.id)
                    if change == "expired":
                        current.status = "expired"
                    elif change == "reschedule":
                        current.check_in_date = date(2026, 8, 4)
                        current.check_out_date = date(2026, 8, 5)
                    elif change == "property":
                        profile = await other.get(PropertyProfile, order.property_id)
                        profile.title = "新房名"
                        profile.district = "洪山区"
                    elif change == "quota":
                        conversation_id = await other.scalar(
                            select(Conversation.id).where(
                                Conversation.customer_id == order.customer_id
                            )
                        )
                        for number in range(3):
                            other.add(
                                Message(
                                    conversation_id=conversation_id,
                                    external_message_id=f"new-{number}",
                                    origin=MessageOrigin.SERVICER,
                                    message_type="text",
                                    content="补充消息",
                                    sent_at=now,
                                )
                            )
            return "原区域天气"

        async def send_text(open_kfid, external_userid, content):
            """发送后再发生撤销，结果成功或超时均不能覆盖撤销。"""
            active_transactions.append(session.in_transaction())
            if change in {"cancel_during_send", "cancel_during_timeout"}:
                await cancel_order()
            if change == "cancel_during_timeout":
                raise httpx.ReadTimeout("uncertain")
            return "msg-1"

        sender = AsyncMock()
        sender.send_text.side_effect = send_text
        weather = AsyncMock()
        weather.forecast.side_effect = forecast
        service = LifecycleReminderService(
            repository,
            AsyncMock(),
            sender,
            BusinessTaskService(SQLAlchemyOperationsRepository(session)),
            weather=weather,
            now_provider=lambda: now,
            before_external=session.commit,
        )
        await service.deliver(reminder.id)
        await session.commit()

        assert sender.send_text.await_count == sends
        assert active_transactions == [False] * (1 + sends)
        await session.refresh(reminder)
        assert reminder.status is expected
        assert await session.scalar(select(func.count(BusinessTask.id))) == int(change == "quota")
        if change == "property":
            content = sender.send_text.await_args.args[2]
            assert "新房名" in content
            assert "原区域天气" not in content
    await engine.dispose()


@pytest.mark.parametrize("result", ["accepted", "timeout", "stale", "receipt"])
async def test_reconfirm_after_inflight_cancellation(sqlite_factory, result):
    """同日恢复不得重放已受理、结果未知或中断清空载荷的发送。"""
    now = datetime(2026, 8, 1, 10, tzinfo=UTC)
    async with sqlite_factory() as session:
        order = await seed_order_context(session)
        sender = AsyncMock()
        jobs = SQLAlchemyJobRepository(session)
        service = LifecycleReminderService(
            SQLAlchemyLifecycleReminderRepository(session), jobs, sender,
            BusinessTaskService(SQLAlchemyOperationsRepository(session)),
            now_provider=lambda: now, before_external=session.commit,
        )
        reminder = (await service.schedule_for_order(order.id))[0]
        job = await jobs.claim_next(now=now)
        assert job.payload == {"reminder_id": reminder.id}
        await session.commit()
        await jobs.release_claim_lock()

        async def cancel():
            """另一事务先提交订单取消及提醒撤销。"""
            async with sqlite_factory.begin() as other:
                current = await other.get(StayOrder, order.id)
                current.status = "cancelled"
                await SQLAlchemyLifecycleReminderRepository(other).cancel_for_order(order.id)

        async def send(*args):
            """已发出请求，取消先于平台返回或读超时。"""
            await cancel()
            if result == "timeout":
                raise httpx.ReadTimeout("uncertain")
            return "accepted-before-cancel"

        if result == "stale":
            await cancel()
            await jobs.recover_stale(before=now + timedelta(seconds=1))
        else:
            sender.send_text.side_effect = send
            await service.deliver(reminder.id)
            await jobs.mark_completed(job)
        await session.commit()
        await session.refresh(reminder)
        assert reminder.status is ReminderStatus.CANCELLED
        assert await session.scalar(select(func.count(BusinessTask.id))) == 0

        if result == "receipt":
            assert await service.handle_send_failure("accepted-before-cancel", 5)
            await session.commit()
        await session.refresh(order)
        order.status = "confirmed"
        await session.flush()
        for _ in range(2):
            await service.schedule_for_order(order.id)
            await session.commit()
        await session.refresh(job)
        await session.refresh(reminder)
        assert job.status in {JobStatus.COMPLETED, JobStatus.FAILED}
        manual_count = await session.scalar(select(func.count(BusinessTask.id)))
        assert manual_count == int(result != "accepted")
        if result == "accepted":
            assert reminder.status is ReminderStatus.PLATFORM_ACCEPTED
            assert reminder.external_message_id == "accepted-before-cancel"
        else:
            assert reminder.status is ReminderStatus.MANUAL_FOLLOWUP
            expected = "wecom_fail_5" if result == "receipt" else "send_result_uncertain"
            assert reminder.failure_reason == expected


@pytest.mark.parametrize("event", [True, False])
@pytest.mark.parametrize("multiple", [True, False])
async def test_conflicting_stay_pauses_scheduled_reminders(sqlite_factory, event, multiple):
    """同批多住宿和跨批冲突都不准继续用旧单发送，明确恢复后可重排。"""
    from homestay_bot.domain.stay_status import StayIdentityConflict
    from homestay_bot.integrations.hostex_client import Reservation
    from homestay_bot.services.hostex_sync import (
        HostexReservationPort,
        HostexSyncConflict,
        HostexSyncService,
    )

    now = datetime(2026, 8, 1, 10, tzinfo=UTC)
    async with sqlite_factory() as session:
        order = await seed_order_context(session)
        ops = SQLAlchemyOperationsRepository(session)
        sender = AsyncMock()
        sender.send_text.return_value = "unexpected"
        lifecycle = LifecycleReminderService(
            SQLAlchemyLifecycleReminderRepository(session), SQLAlchemyJobRepository(session),
            sender, BusinessTaskService(ops),
            now_provider=lambda: now, before_external=session.commit,
        )
        reminder = (await lifecycle.schedule_for_order(order.id))[0]
        original = Reservation(
            reservation_code="R-1", stay_code="S-1", property_id=101,
            check_in_date=order.check_in_date, check_out_date=order.check_out_date,
            status="cancelled", created_at="2026-07-30T00:00:00Z",
        )
        other = original.model_copy(update={"stay_code": "S-2", "property_id": 102})
        api = AsyncMock(spec=HostexReservationPort)
        api.list_reservations.return_value = [original, other] if multiple else [other]
        sync = HostexSyncService(api, ops, lifecycle=lifecycle, before_external=session.commit)
        if event:
            await ops.record_hostex_event(
                event_key="conflict", event_type="updated", reservation_code="R-1", payload={},
            )
            await session.commit()
            with pytest.raises((HostexSyncConflict, StayIdentityConflict)):
                await sync.handle_event("conflict")
        else:
            assert await sync.reconcile(now.date(), order.check_out_date) is None
        await session.commit()
        await lifecycle.deliver(reminder.id)
        assert sender.send_text.await_count == 0
        await session.refresh(order)
        assert (order.stay_code, order.status) == ("S-1", "confirmed")
        await session.refresh(reminder)
        assert reminder.status is ReminderStatus.CANCELLED
        api.list_reservations.return_value = [original.model_copy(update={"status": "confirmed"})]
        assert await sync.reconcile(now.date(), order.check_out_date) == 1
        await session.refresh(reminder)
        assert reminder.status is ReminderStatus.SCHEDULED
