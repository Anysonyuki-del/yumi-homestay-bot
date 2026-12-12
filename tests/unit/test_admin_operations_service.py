from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    BusinessTaskType,
    ComplaintReviewStatus,
    CredentialDeliveryStatus,
    CustomerMergeStatus,
    ReminderStatus,
    ReminderType,
    RoomOccupancyStatus,
    RoomOperationalStatus,
)
from homestay_bot.domain.models import (
    Base,
    BusinessTask,
    ComplaintReview,
    Conversation,
    CredentialDelivery,
    Customer,
    CustomerMergeSuggestion,
    LifecycleReminder,
    PropertyProfile,
    RoomCredential,
    RoomOperationalState,
    StayOrder,
)
from homestay_bot.repositories.admin_operations import (
    ActiveRoomRecord,
    AttentionRecord,
    RoomTaskCountRecord,
    StayRecord,
)
from homestay_bot.services.admin_dashboard_service import AdminDashboardService
from homestay_bot.services.admin_operations_service import AdminOperationsService


async def _factory() -> tuple[object, async_sessionmaker[AsyncSession]]:
    """创建每个测试独立的内存数据库。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def test_snapshot_keeps_attention_statuses_separate_and_returns_safe_links() -> None:
    """五类人工事项应保留领域状态，且摘要不得暴露客户或凭证内容。"""
    engine, factory = await _factory()
    today = date(2026, 8, 29)
    async with factory() as session:
        room = PropertyProfile(id=7, room_number="0701", title="江景大床房", is_active=True)
        customer_a = Customer(display_name="敏感客户甲")
        customer_b = Customer(display_name="敏感客户乙")
        conversation = Conversation(open_kfid="kf-secret", external_userid="guest-secret")
        session.add_all([room, customer_a, customer_b, conversation])
        await session.flush()
        order = StayOrder(
            hostex_reservation_code="reservation-secret",
            stay_code="stay-secret",
            property_id=room.id,
            check_in_date=today,
            check_out_date=today + timedelta(days=2),
            status="confirmed",
        )
        credential = RoomCredential(
            property_id=room.id,
            version=3,
            password_ciphertext=b"password-secret",
            guide_ciphertext=b"guide-secret",
            qr_file_id="qr-secret",
            is_active=True,
        )
        session.add_all([order, credential])
        await session.flush()
        session.add_all(
            [
                ComplaintReview(
                    conversation_id=conversation.id,
                    source_message_id="message-secret",
                    reason="service_issue",
                    risk_level="high",
                    status=ComplaintReviewStatus.DELIVERY_FAILED,
                    analysis={"raw": "private-message"},
                    draft="private-draft",
                ),
                CredentialDelivery(
                    order_id=order.id,
                    credential_id=credential.id,
                    status=CredentialDeliveryStatus.NEEDS_REVIEW,
                ),
                LifecycleReminder(
                    order_id=order.id,
                    reminder_type=ReminderType.ARRIVAL_DAY,
                    scheduled_local_date=today,
                    scheduled_at=datetime(2026, 8, 29, 1, tzinfo=UTC),
                    status=ReminderStatus.MANUAL_FOLLOWUP,
                    failure_reason="provider-secret",
                ),
                CustomerMergeSuggestion(
                    source_customer_id=customer_a.id,
                    target_customer_id=customer_b.id,
                    reason="phone",
                    status=CustomerMergeStatus.PENDING,
                ),
                BusinessTask(
                    task_type=BusinessTaskType.SPECIAL_SERVICE,
                    status=BusinessTaskStatus.PENDING_CONFIRMATION,
                    description="客户要求 secret service",
                ),
            ]
        )
        await session.commit()

        snapshot = await AdminOperationsService(session).snapshot(
            datetime(2026, 8, 28, 16, 30, tzinfo=UTC)
        )

    items = {item.kind: item for item in snapshot.attention_items}
    assert items["complaint"].status is ComplaintReviewStatus.DELIVERY_FAILED
    assert items["credential"].status is CredentialDeliveryStatus.NEEDS_REVIEW
    assert items["reminder"].status is ReminderStatus.MANUAL_FOLLOWUP
    assert items["customer_merge"].status is CustomerMergeStatus.PENDING
    assert items["task"].status is BusinessTaskStatus.PENDING_CONFIRMATION
    assert items["complaint"].target_url.startswith("/employee/complaints/")
    assert items["customer_merge"].target_url.startswith("/employee/customers/merge/")
    assert items["task"].target_url.startswith("/employee/tasks/")
    # 凭证投递不是任务：送进任务列表必然什么也看不到，它的归宿是房源凭证页签。
    assert items["credential"].target_url == "/employee/properties/7?tab=credentials"
    # 提醒既不是任务也没有自己的页面，因此不给跳转，改为在关注页就地了结。
    assert items["reminder"].target_url == ""
    assert all(item.title and item.summary for item in snapshot.attention_items)
    snapshot_text = repr(snapshot)
    for secret in (
        "敏感客户",
        "guest-secret",
        "reservation-secret",
        "password-secret",
        "guide-secret",
        "private-message",
        "private-draft",
        "provider-secret",
        "secret service",
    ):
        assert secret not in snapshot_text
    await engine.dispose()  # type: ignore[attr-defined]


async def test_snapshot_groups_repeated_room_followups_without_hiding_total() -> None:
    """同房源的提醒应汇总为一张卡，同时保留真实待处理数量。"""

    class RepositoryStub:
        """提供重复提醒并实现运营服务所需的空房态查询。"""

        async def prepare_consistent_read(self) -> None:
            """测试仓储无需准备事务。"""

        async def list_attention(self) -> tuple[AttentionRecord, ...]:
            """返回同一房源的三条历史人工提醒。"""
            return tuple(
                AttentionRecord(
                    kind="reminder",
                    record_id=record_id,
                    status=ReminderStatus.MANUAL_FOLLOWUP,
                    property_id=7,
                    room_title="江景大床房",
                    updated_at=datetime(2026, 8, record_id, tzinfo=UTC),
                )
                for record_id in (1, 2, 3)
            )

        async def list_active_rooms(self) -> tuple[ActiveRoomRecord, ...]:
            """当前场景不需要房间矩阵。"""
            return ()

        async def list_room_stays(
            self,
            start_date: date,
            end_date: date,
        ) -> tuple[StayRecord, ...]:
            """当前场景不需要订单。"""
            return ()

        async def list_open_task_counts(
            self,
            local_date: date,
        ) -> tuple[RoomTaskCountRecord, ...]:
            """当前场景不需要任务统计。"""
            return ()

    service = AdminOperationsService(  # type: ignore[arg-type]
        None,
        repository=RepositoryStub(),
    )

    snapshot = await service.snapshot(datetime(2026, 8, 29, tzinfo=UTC))

    assert snapshot.attention_count == 3
    assert len(snapshot.attention_items) == 1
    assert snapshot.attention_items[0].related_count == 3
    assert "3 项" in snapshot.attention_items[0].summary
    assert snapshot.attention_items[0].target_url == ""


async def test_snapshot_groups_repeated_business_tasks_into_one_work_queue() -> None:
    """待确认业务任务应汇总为工作队列，避免历史任务铺满关注页。"""

    class RepositoryStub:
        """提供重复业务任务并实现运营服务所需的空房态查询。"""

        async def prepare_consistent_read(self) -> None:
            """测试仓储无需准备事务。"""

        async def list_attention(self) -> tuple[AttentionRecord, ...]:
            """返回三条等待管理员确认的业务任务。"""
            return tuple(
                AttentionRecord(
                    kind="task",
                    record_id=record_id,
                    status=BusinessTaskStatus.PENDING_CONFIRMATION,
                    property_id=None,
                    room_title=None,
                    updated_at=datetime(2026, 8, record_id, tzinfo=UTC),
                )
                for record_id in (1, 2, 3)
            )

        async def list_active_rooms(self) -> tuple[ActiveRoomRecord, ...]:
            """当前场景不需要房间矩阵。"""
            return ()

        async def list_room_stays(
            self,
            start_date: date,
            end_date: date,
        ) -> tuple[StayRecord, ...]:
            """当前场景不需要订单。"""
            return ()

        async def list_open_task_counts(
            self,
            local_date: date,
        ) -> tuple[RoomTaskCountRecord, ...]:
            """当前场景不需要任务统计。"""
            return ()

    service = AdminOperationsService(  # type: ignore[arg-type]
        None,
        repository=RepositoryStub(),
    )

    snapshot = await service.snapshot(datetime(2026, 8, 29, tzinfo=UTC))

    assert snapshot.attention_count == 3
    assert len(snapshot.attention_items) == 1
    assert snapshot.attention_items[0].related_count == 3
    assert "3 项" in snapshot.attention_items[0].summary
    # 少了状态条件就会落到全部开放任务上，而用户点的是「待确认」。
    assert (
        snapshot.attention_items[0].target_url
        == "/employee/tasks?status_filter=pending_confirmation"
    )


async def test_snapshot_counts_manual_reminder_and_derived_task_once() -> None:
    """同一次提醒失败及其人工任务只能形成一个待关注事项。"""
    engine, factory = await _factory()
    today = date(2026, 8, 29)
    async with factory() as session:
        room = PropertyProfile(id=7, title="江景房", is_active=True)
        order = StayOrder(
            hostex_reservation_code="reservation-one",
            stay_code="stay-one",
            property_id=7,
            check_in_date=today,
            check_out_date=today + timedelta(days=1),
            status="accepted",
        )
        session.add_all([room, order])
        await session.flush()
        reminder = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.ARRIVAL_DAY,
            scheduled_local_date=today,
            scheduled_at=datetime(2026, 8, 29, 2, tzinfo=UTC),
            status=ReminderStatus.MANUAL_FOLLOWUP,
        )
        session.add(reminder)
        await session.flush()
        session.add(
            BusinessTask(
                dedupe_key=f"lifecycle-manual:{reminder.id}",
                task_type=BusinessTaskType.MANUAL_CONTACT,
                status=BusinessTaskStatus.PENDING_CONFIRMATION,
                order_id=order.id,
                property_id=room.id,
                service_date=today,
                description="人工联系",
            )
        )
        await session.commit()

        snapshot = await AdminOperationsService(session).snapshot(
            datetime(2026, 8, 29, 3, tzinfo=UTC)
        )

    assert snapshot.attention_count == 1
    assert len(snapshot.attention_items) == 1
    assert snapshot.attention_items[0].kind == "task"
    await engine.dispose()  # type: ignore[attr-defined]


async def test_snapshot_batches_room_recent_operations_and_next_actions() -> None:
    """近期运营板应批量聚合入住事实、任务风险与下一步。"""
    engine, factory = await _factory()
    query_count = 0

    def count_query(*_: object) -> None:
        """记录 SQL 次数，防止查询数随房间数量增长。"""
        nonlocal query_count
        query_count += 1

    event.listen(engine.sync_engine, "before_cursor_execute", count_query)  # type: ignore[attr-defined]
    today = date(2026, 8, 29)
    async with factory() as session:
        session.add_all(
            [
                PropertyProfile(id=1, room_number="0101", title="一号房", is_active=True),
                PropertyProfile(id=2, room_number="0201", title="二号房", is_active=True),
                PropertyProfile(id=3, room_number="0301", title="停用房", is_active=False),
                RoomOperationalState(property_id=1, status=RoomOperationalStatus.OCCUPIED),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.ASSIGNED,
                    property_id=1,
                    service_date=today,
                    description="清洁一号房",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.COMPLETED,
                    property_id=1,
                    service_date=today,
                    description="已完成任务",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.EXPIRED,
                    property_id=1,
                    service_date=today - timedelta(days=1),
                    description="已失效任务",
                ),
                StayOrder(
                    hostex_reservation_code="active-one",
                    stay_code="active-one",
                    property_id=1,
                    check_in_date=today,
                    check_out_date=today + timedelta(days=2),
                    status="confirmed",
                ),
                StayOrder(
                    hostex_reservation_code="next-two",
                    stay_code="next-two",
                    property_id=2,
                    check_in_date=today + timedelta(days=3),
                    check_out_date=today + timedelta(days=5),
                    status="confirmed",
                ),
                StayOrder(
                    hostex_reservation_code="cancelled-two",
                    stay_code="cancelled-two",
                    property_id=2,
                    check_in_date=today,
                    check_out_date=today + timedelta(days=1),
                    status=" CANCELLED ",
                ),
                StayOrder(
                    hostex_reservation_code="inactive-three",
                    stay_code="inactive-three",
                    property_id=3,
                    check_in_date=today,
                    check_out_date=today + timedelta(days=1),
                    status="confirmed",
                ),
            ]
        )
        await session.commit()
        query_count = 0

        snapshot = await AdminOperationsService(session).snapshot(
            datetime(2026, 8, 28, 16, 30, tzinfo=UTC),
            horizon_days=3,
            source_synced_at=datetime(2026, 8, 28, 16, tzinfo=UTC),
        )

    assert snapshot.local_date == today
    assert [room.room_title for room in snapshot.rooms] == ["一号房", "二号房"]
    first, second = snapshot.rooms
    assert first.status is RoomOperationalStatus.OCCUPIED
    assert first.occupancy_status is RoomOccupancyStatus.ARRIVING_TODAY
    assert first.today_arrival_count == 1
    assert first.today_departure_count == 0
    assert first.open_task_count == 1
    assert first.overdue_task_count == 0
    assert first.next_arrival == today
    assert first.next_departure == today + timedelta(days=2)
    assert "入住" in first.next_action
    assert second.status is RoomOperationalStatus.NOT_STARTED
    assert second.occupancy_status is RoomOccupancyStatus.VACANT
    assert second.today_arrival_count == 0
    assert second.next_arrival == today + timedelta(days=3)
    assert snapshot.horizon_days == 3
    assert snapshot.source_stale is False
    assert len(snapshot.seven_day_rooms) == 2
    assert len(snapshot.seven_day_rooms[0].days) == 6
    assert snapshot.seven_day_rooms[0].days[2].arrival_count == 1
    assert snapshot.seven_day_rooms[0].days[2].occupied is True
    assert snapshot.seven_day_rooms[0].days[4].occupied is False
    assert snapshot.seven_day_rooms[1].days[5].arrival_count == 1
    assert query_count <= 10
    await engine.dispose()  # type: ignore[attr-defined]


async def test_snapshot_marks_occupancy_unknown_when_hostex_sync_is_stale() -> None:
    """同步心跳超过六小时后不得把本地订单投影冒充实时房态。"""
    engine, factory = await _factory()
    observed_at = datetime(2026, 8, 29, 3, tzinfo=UTC)
    today = date(2026, 8, 29)
    async with factory() as session:
        session.add_all(
            [
                PropertyProfile(id=1, title="一号房", is_active=True),
                StayOrder(
                    hostex_reservation_code="stale-one",
                    stay_code="stale-one",
                    property_id=1,
                    check_in_date=today,
                    check_out_date=today + timedelta(days=1),
                    status="confirmed",
                ),
            ]
        )
        await session.commit()

        snapshot = await AdminOperationsService(session).snapshot(
            observed_at,
            source_synced_at=observed_at - timedelta(hours=7),
        )

    assert snapshot.source_stale is True
    assert snapshot.rooms[0].occupancy_status is RoomOccupancyStatus.UNKNOWN
    assert snapshot.rooms[0].next_action == "同步恢复前不判断入住安排"
    await engine.dispose()  # type: ignore[attr-defined]


async def test_snapshot_returns_complete_empty_collections() -> None:
    """空数据库仍应返回可直接渲染的完整快照。"""
    engine, factory = await _factory()
    async with factory() as session:
        snapshot = await AdminOperationsService(session).snapshot(
            datetime(2026, 8, 29, tzinfo=UTC)
        )

    assert snapshot.local_date == date(2026, 8, 29)
    assert snapshot.attention_items == ()
    assert snapshot.rooms == ()
    assert snapshot.seven_day_rooms == ()
    await engine.dispose()  # type: ignore[attr-defined]


async def test_snapshot_orders_rooms_by_operational_risk_before_stable_rooms() -> None:
    """房间顺序必须按今日周转、逾期任务和运营准备排列，稳定房间排在最后。"""
    engine, factory = await _factory()
    today = date(2026, 8, 29)
    async with factory() as session:
        session.add_all(
            [
                PropertyProfile(id=1, room_number="0101", title="A 稳定房", is_active=True),
                PropertyProfile(id=2, room_number="0201", title="B 周转房", is_active=True),
                PropertyProfile(id=3, room_number="0301", title="C 逾期房", is_active=True),
                PropertyProfile(id=4, room_number="0401", title="D 维修房", is_active=True),
                RoomOperationalState(property_id=1, status=RoomOperationalStatus.READY),
                RoomOperationalState(property_id=4, status=RoomOperationalStatus.MAINTENANCE),
                StayOrder(
                    hostex_reservation_code="turnover-out",
                    stay_code="turnover-out",
                    property_id=2,
                    check_in_date=today - timedelta(days=2),
                    check_out_date=today,
                    status="confirmed",
                ),
                StayOrder(
                    hostex_reservation_code="turnover-in",
                    stay_code="turnover-in",
                    property_id=2,
                    check_in_date=today,
                    check_out_date=today + timedelta(days=2),
                    status="confirmed",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.ASSIGNED,
                    property_id=3,
                    service_date=today - timedelta(days=2),
                    description="逾期保洁",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.PENDING_ASSIGNMENT,
                    property_id=3,
                    service_date=today - timedelta(days=1),
                    description="逾期检查",
                ),
            ]
        )
        await session.commit()

        snapshot = await AdminOperationsService(session).snapshot(
            datetime(2026, 8, 28, 16, 30, tzinfo=UTC),
            horizon_days=3,
            source_synced_at=datetime(2026, 8, 28, 16, tzinfo=UTC),
        )

    assert [room.room_title for room in snapshot.rooms] == [
        "B 周转房",
        "C 逾期房",
        "D 维修房",
        "A 稳定房",
    ]
    assert [room.room_title for room in snapshot.attention_rooms] == [
        "B 周转房",
        "C 逾期房",
        "D 维修房",
    ]
    assert [room.room_title for room in snapshot.stable_rooms] == ["A 稳定房"]
    assert snapshot.attention_room_count == 3
    for room in snapshot.rooms:
        timeline = snapshot.timeline_for(room.property_id)
        assert timeline is not None
        assert timeline.room_title == room.room_title
    await engine.dispose()  # type: ignore[attr-defined]


async def test_snapshot_exposes_timeline_span_including_past_days() -> None:
    """时间轴同时包含已过去的两天，快照必须给出可直接展示的真实起止日期。"""
    engine, factory = await _factory()
    today = date(2026, 8, 29)
    async with factory() as session:
        session.add(PropertyProfile(id=1, title="一号房", is_active=True))
        await session.commit()

        snapshot = await AdminOperationsService(session).snapshot(
            datetime(2026, 8, 28, 16, 30, tzinfo=UTC),
            horizon_days=7,
            source_synced_at=datetime(2026, 8, 28, 16, tzinfo=UTC),
        )

    assert snapshot.timeline_start_date == today - timedelta(days=2)
    assert snapshot.timeline_end_date == today + timedelta(days=7)
    assert len(snapshot.seven_day_rooms[0].days) == 10
    assert snapshot.seven_day_rooms[0].days[0].local_date == snapshot.timeline_start_date
    assert snapshot.seven_day_rooms[0].days[-1].local_date == snapshot.timeline_end_date
    await engine.dispose()  # type: ignore[attr-defined]


async def test_stale_source_keeps_every_room_in_the_attention_group() -> None:
    """房态不可信时不得把任何房间降级为稳定房间。"""
    engine, factory = await _factory()
    observed_at = datetime(2026, 8, 29, 3, tzinfo=UTC)
    async with factory() as session:
        session.add_all(
            [
                PropertyProfile(id=1, title="一号房", is_active=True),
                RoomOperationalState(property_id=1, status=RoomOperationalStatus.READY),
            ]
        )
        await session.commit()

        snapshot = await AdminOperationsService(session).snapshot(
            observed_at,
            source_synced_at=observed_at - timedelta(hours=7),
        )

    assert snapshot.source_stale is True
    assert snapshot.stable_rooms == ()
    assert [room.room_title for room in snapshot.attention_rooms] == ["一号房"]
    await engine.dispose()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_dashboard_count_and_attention_total_come_from_one_source() -> None:
    """总览的「需人工关注」必须等于关注页列出的总数。

    这两个数字曾由两套独立查询产生，谓词有三处分歧：总览不计待确认的业务任务、
    不排除已移交给任务的提醒、漏掉客诉的退回状态。于是同一时刻两个页面给出两个
    数字，处理掉一条任务关注页减一而总览纹丝不动。这条测试把未来再次分叉变成
    CI 失败，而不是又一次静默不一致。
    """
    engine, factory = await _factory()
    today = date(2026, 8, 29)

    async with factory() as session:
        room = PropertyProfile(id=101, title="长江中心", is_active=True)
        customer = Customer(display_name="客人")
        conversation = Conversation(open_kfid="kf-1", external_userid="guest-1")
        session.add_all([room, customer, conversation])
        await session.flush()
        order = StayOrder(
            hostex_reservation_code="r-1",
            stay_code="s-1",
            property_id=room.id,
            check_in_date=today,
            check_out_date=today + timedelta(days=1),
            status="confirmed",
        )
        session.add(order)
        await session.flush()
        handed_over = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.ARRIVAL_DAY,
            scheduled_local_date=today,
            scheduled_at=datetime(2026, 8, 29, 1, tzinfo=UTC),
            status=ReminderStatus.MANUAL_FOLLOWUP,
        )
        still_open = LifecycleReminder(
            order_id=order.id,
            reminder_type=ReminderType.PRE_ARRIVAL,
            scheduled_local_date=today,
            scheduled_at=datetime(2026, 8, 29, 2, tzinfo=UTC),
            status=ReminderStatus.MANUAL_FOLLOWUP,
        )
        session.add_all([handed_over, still_open])
        await session.flush()
        session.add_all(
            [
                # 派生任务刻意不是「待确认」：管理员已经处置过它（这里是取消），
                # 提醒不该因此复活——那正是「待我关注」只增不减的成因。
                BusinessTask(
                    task_type=BusinessTaskType.MANUAL_CONTACT,
                    status=BusinessTaskStatus.CANCELLED,
                    dedupe_key=f"lifecycle-manual:{handed_over.id}",
                    description="人工联系",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.PENDING_CONFIRMATION,
                    description="待确认保洁",
                ),
                # 客诉的退回状态：总览此前漏掉这一档。
                ComplaintReview(
                    conversation_id=conversation.id,
                    source_message_id="m-1",
                    reason="service_issue",
                    risk_level="high",
                    status=ComplaintReviewStatus.RETURNED,
                ),
            ]
        )
        await session.commit()

        open_reminder_id = still_open.id

    # 两个服务在生产里各用独立短会话，一致读要求它是新事务的第一条语句。
    observed_at = datetime(2026, 8, 28, 16, 30, tzinfo=UTC)
    async with factory() as session:
        attention = await AdminOperationsService(session).snapshot(observed_at)
    async with factory() as session:
        dashboard = await AdminDashboardService(session).snapshot(observed_at)

    reminder_ids = {
        item.record_id
        for item in attention.attention_items
        if item.kind == "reminder"
    }
    assert reminder_ids == {open_reminder_id}
    assert dashboard.manual_attention_count == attention.attention_count

    await engine.dispose()


def test_every_next_action_carries_a_destination_or_none_at_all() -> None:
    """「下一步」的文字与去向必须出自同一组分支，不能各说各话。

    原先只产出文字，管家读完还得回列表重新筛选才能动手。分开计算就会漂移：
    文字说「优先处理 2 项逾期任务」，链接却只带房源、点进去是该房间全部任务。
    确实没有可靠入口时返回 None，页面不渲染看起来能点的空按钮。
    """
    from homestay_bot.repositories.admin_operations import RoomTaskCountRecord
    from homestay_bot.services.admin_operations_service import AdminOperationsService

    def step(**overrides):
        fields = {
            "source_stale": False,
            "operational_status": RoomOperationalStatus.READY,
            "arrivals": 0,
            "departures": 0,
            "occupied": False,
            "task_count": RoomTaskCountRecord(101, 0, 0),
            "next_arrival": None,
            "property_id": 101,
        }
        fields.update(overrides)
        return AdminOperationsService._next_step(**fields)

    # 同步不可信：没有能真正解决它的入口，不给按钮。
    reason, url, _ = step(source_stale=True)
    assert "同步恢复前" in reason and url is None

    # 旧订单的到店/离店不参与推断，本地事实仍有可靠去向。
    for state, counts, expected in (
        (RoomOperationalStatus.READY,
         RoomTaskCountRecord(101, 3, 2),
         "/employee/tasks?property_id=101&overdue=true"),
        (RoomOperationalStatus.MAINTENANCE,
         RoomTaskCountRecord(101, 0, 0),
         "/employee/properties/101"),
        (RoomOperationalStatus.READY,
         RoomTaskCountRecord(101, 3, 0),
         "/employee/tasks?property_id=101"),
        (RoomOperationalStatus.CLEANING,
         RoomTaskCountRecord(101, 0, 0),
         "/employee/properties/101"),
        (RoomOperationalStatus.PENDING_INSPECTION,
         RoomTaskCountRecord(101, 0, 0),
         "/employee/properties/101"),
    ):
        reason, url, _ = step(source_stale=True, operational_status=state,
                              task_count=counts, arrivals=1, departures=1, occupied=True)
        assert url == expected
        assert "入住" not in reason and "退房" not in reason

    # 逾期是首要原因，去向就带上房间与逾期条件，而不是该房间全部任务。
    reason, url, _ = step(task_count=RoomTaskCountRecord(101, 3, 2))
    assert "2 项逾期" in reason
    assert url == "/employee/tasks?property_id=101&overdue=true"

    # 维修是房间本身的问题，去房源页而不是任务列表。
    reason, url, _ = step(operational_status=RoomOperationalStatus.MAINTENANCE)
    assert "维修" in reason
    assert url == "/employee/properties/101"

    # 有开放任务但不逾期：进该房间的任务列表。
    reason, url, _ = step(task_count=RoomTaskCountRecord(101, 3, 0))
    assert "3 项开放任务" in reason
    assert url == "/employee/tasks?property_id=101"

    # 无事可做时同样不渲染空按钮。
    reason, url, _ = step()
    assert reason == "暂无近期运营动作" and url is None


def test_next_step_does_not_send_you_to_an_empty_task_list() -> None:
    """今日到店/离店但一项开放任务都没有时，不能把人送进空列表。

    生产上出现过：房间显示「优先完成房间准备并接待入住」，开放任务 0 项，点
    「去处理」进入按该房间筛选的任务页，只看到「当前没有符合筛选条件的任务」。
    文案要求立即行动，目标页却没有可操作对象。

    零任务时改去房间运营详情，并把按钮文案换成与去向相符的说法；不因点击自动
    补造生产任务——若业务上本应有任务，那是任务生成链的问题，另查。
    """
    from homestay_bot.repositories.admin_operations import RoomTaskCountRecord
    from homestay_bot.services.admin_operations_service import AdminOperationsService

    def step(**overrides):
        fields = {
            "source_stale": False,
            "operational_status": RoomOperationalStatus.READY,
            "arrivals": 0,
            "departures": 0,
            "occupied": False,
            "task_count": RoomTaskCountRecord(101, 0, 0),
            "next_arrival": None,
            "property_id": 101,
        }
        fields.update(overrides)
        return AdminOperationsService._next_step(**fields)

    tasks_url = "/employee/tasks?property_id=101"
    room_url = "/employee/properties/101"

    for scenario in ({"arrivals": 1}, {"departures": 1}, {"arrivals": 1, "departures": 1}):
        # 有任务：照旧进任务列表，按钮仍是「去处理」。
        reason, url, label = step(task_count=RoomTaskCountRecord(101, 2, 0), **scenario)
        assert url == tasks_url, scenario
        assert label == "去处理", scenario

        # 零任务：进房间详情，按钮改为查看准备情况；不再说「尚未生成」催重复处理。
        reason, url, label = step(**scenario)
        assert url == room_url, scenario
        assert label == "查看房间准备情况", scenario
        assert "尚未生成" not in reason, scenario


async def test_anonymous_turnover_and_dashboard_room_projection(sqlite_factory) -> None:
    """匿名跨客换房仍显示交接，房间投影不需要关注列表。"""
    from unittest.mock import AsyncMock

    today = date(2026, 8, 2)
    repo = AsyncMock()
    repo.list_active_rooms.return_value = [
        ActiveRoomRecord(101, "101", "测试房", RoomOperationalStatus.NOT_STARTED)
    ]
    repo.list_open_task_counts.return_value = ()
    repo.list_room_stays.return_value = [
        StayRecord(101, today - timedelta(days=1), today, 1, "百居易客户", order_id=1),
        StayRecord(101, today, today + timedelta(days=1), 2, "百居易客户", order_id=2),
    ]
    async with sqlite_factory() as session:
        now = datetime(2026, 8, 2, 2, tzinfo=UTC)
        result = await AdminOperationsService(session, repository=repo).snapshot(
            now, source_synced_at=now, include_attention=False,
        )
    assert result.rooms[0].today_arrival_count == result.rooms[0].today_departure_count == 1
    repo.list_attention.assert_not_awaited()
