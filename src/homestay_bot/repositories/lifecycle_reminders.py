from datetime import UTC, date, datetime
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from homestay_bot.domain.enums import (
    CustomerIdentityProvider,
    JobStatus,
    MessageOrigin,
    ReminderStatus,
    ReminderType,
)
from homestay_bot.domain.errors import OperationRefused
from homestay_bot.domain.models import (
    AuditLog,
    Conversation,
    CustomerIdentity,
    Job,
    LifecycleReminder,
    Message,
    PropertyProfile,
    StayOrder,
)
from homestay_bot.services.lifecycle_reminders import (
    ReminderSendContext,
    ReminderSendUnavailable,
    reminder_schedule,
)


def _as_utc(value: datetime) -> datetime:
    """把 SQLite 返回的无时区时间按项目约定解释为 UTC。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class SQLAlchemyLifecycleReminderRepository:
    """持久化提醒计划，并只解析订单客户自己的可靠微信会话。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定当前事务。"""
        self._session = session

    async def require_order(self, order_id: int) -> StayOrder:
        """重新读取订单，避免按上一次事务缓存的日期或状态调度。"""
        order = await self._session.get(StayOrder, order_id, populate_existing=True)
        if order is None:
            raise LookupError("订单不存在")
        return order

    async def ensure_reminder(
        self,
        *,
        order_id: int,
        reminder_type: ReminderType,
        scheduled_local_date: date,
        scheduled_at: datetime,
    ) -> LifecycleReminder:
        """按订单、类型和武汉本地日期幂等登记提醒。"""
        statement = select(LifecycleReminder).execution_options(populate_existing=True).where(
            LifecycleReminder.order_id == order_id,
            LifecycleReminder.reminder_type == reminder_type,
            LifecycleReminder.scheduled_local_date
            == scheduled_local_date,
        )
        # 同日恢复要与迟到受理、超时和作业中断的结果串行，不能用取消前的缓存判断。
        existing = await self._session.scalar(statement.with_for_update())
        if existing is not None:
            if existing.status is ReminderStatus.CANCELLED:
                reason = existing.failure_reason or ""
                if existing.external_message_id and not reason.startswith("wecom_fail_"):
                    # 请求在撤销前已发出，迟到的受理凭据仍属于这条唯一计划。
                    existing.status = ReminderStatus.PLATFORM_ACCEPTED
                    existing.failure_reason = None
                    await self._session.flush()
                    return existing
                dedupe_key = (
                    f"lifecycle:{order_id}:{reminder_type.value}:"
                    f"{scheduled_local_date.isoformat()}"
                )
                job = await self._session.scalar(
                    select(Job).where(Job.dedupe_key == dedupe_key)
                    .execution_options(populate_existing=True)
                )
                # 中断恢复会清空作业载荷。不能复用空作业，也不能重构载荷盲目重发。
                if reason == "send_result_uncertain" or reason.startswith("wecom_fail_") or (
                    job is not None and job.status is JobStatus.FAILED
                ):
                    await self.take_over_locked(
                        existing,
                        reason if reason.startswith("wecom_fail_") else "send_result_uncertain"
                    )
                    return existing
                existing.status = ReminderStatus.SCHEDULED
                existing.scheduled_at = scheduled_at
                existing.failure_reason = None
                existing.manual_followup_at = None
                if job is not None and job.status is JobStatus.COMPLETED:
                    job.status = JobStatus.PENDING
                    job.attempts = 0
                    job.available_at = scheduled_at
                    job.locked_at = None
                    job.last_error_code = None
                await self._session.flush()
            return existing
        reminder = LifecycleReminder(
            order_id=order_id,
            reminder_type=reminder_type,
            scheduled_local_date=scheduled_local_date,
            scheduled_at=scheduled_at,
            status=ReminderStatus.SCHEDULED,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(reminder)
                await self._session.flush()
        except IntegrityError:
            # 同一订单的对账和生命周期调度可能并发到达，冲突时读取已存在提醒。
            existing = await self._session.scalar(statement)
            if existing is None:
                raise
            return cast(LifecycleReminder, existing)
        return reminder

    async def require_send_context(
        self,
        reminder_id: int,
        *,
        now: datetime,
    ) -> ReminderSendContext:
        """先复核计划，再检查客户会话，防止过期提醒误发或错误派给人工。"""
        reminder = await self.get_for_update(reminder_id)
        if reminder is None:
            raise LookupError("提醒不存在")
        if reminder.status is not ReminderStatus.SCHEDULED:
            raise ReminderSendUnavailable(
                reminder,
                "reminder_not_scheduled",
                requires_manual=False,
            )
        order = await self.require_order(reminder.order_id)
        planned = reminder_schedule(order, now).get(reminder.reminder_type)
        if (
            planned is None
            or planned.date() != reminder.scheduled_local_date
            or planned.date() != now.astimezone(planned.tzinfo).date()
        ):
            self._cancel(reminder, "reminder_obsolete")
            await self._session.flush()
            raise ReminderSendUnavailable(reminder, "reminder_obsolete", requires_manual=False)
        if order.customer_id is None:
            raise ReminderSendUnavailable(
                reminder,
                "order_customer_missing",
            )
        property_profile = await self._session.get(
            PropertyProfile,
            order.property_id,
            populate_existing=True,
        )
        if property_profile is None:
            raise ReminderSendUnavailable(
                reminder,
                "property_missing",
            )

        # 外部用户编号必须同时属于订单客户的会话和已验证身份，
        # 避免用其他客户的近期消息误判发送窗口或收件人。
        latest = (
            await self._session.execute(
                select(Conversation, Message)
                .execution_options(populate_existing=True)
                .join(
                    Message,
                    Message.conversation_id == Conversation.id,
                )
                .join(
                    CustomerIdentity,
                    (
                        CustomerIdentity.customer_id
                        == Conversation.customer_id
                    )
                    & (
                        CustomerIdentity.external_id
                        == Conversation.external_userid
                    ),
                )
                .where(
                    Conversation.customer_id == order.customer_id,
                    CustomerIdentity.provider
                    == CustomerIdentityProvider.WECOM_KF,
                    CustomerIdentity.is_verified.is_(True),
                    Message.origin == MessageOrigin.GUEST,
                )
                .order_by(Message.sent_at.desc(), Message.id.desc())
                .limit(1)
            )
        ).first()
        if latest is None:
            raise ReminderSendUnavailable(
                reminder,
                "verified_wecom_conversation_missing",
            )
        conversation, last_guest = latest
        sent_count = int(
            await self._session.scalar(
                select(func.count(Message.id)).where(
                    Message.conversation_id == conversation.id,
                    Message.origin.in_(
                        [MessageOrigin.BOT, MessageOrigin.SERVICER]
                    ),
                    Message.sent_at > last_guest.sent_at,
                )
            )
            or 0
        )
        return ReminderSendContext(
            reminder=reminder,
            order=order,
            property_title=property_profile.title,
            district=property_profile.district or "",
            address_hint=property_profile.address_hint or "",
            parking_instructions=(
                property_profile.parking_instructions or ""
            ),
            open_kfid=conversation.open_kfid,
            external_userid=conversation.external_userid,
            last_guest_at=_as_utc(last_guest.sent_at),
            sent_count=sent_count,
        )

    def _cancel(self, reminder: LifecycleReminder, reason: str) -> None:
        """仅由已锁定计划中提醒的调用方撤销并记审计。"""
        reminder.status = ReminderStatus.CANCELLED
        reminder.failure_reason = reason
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="lifecycle_reminder_cancelled",
                target_type="lifecycle_reminder",
                target_id=str(reminder.id),
                details={"reason": reason},
            )
        )

    async def cancel_for_order(self, order_id: int) -> int:
        """撤销订单全部计划中提醒，并保留已经受理的历史记录。"""
        return await self.cancel_obsolete_for_order(order_id, [], reason="order_cancelled")

    async def cancel_obsolete_for_order(
        self,
        order_id: int,
        active_keys: list[tuple[ReminderType, date]],
        *,
        reason: str = "order_rescheduled",
    ) -> int:
        """按当前计划撤销已过时的待发提醒，锁内保留其它事务先写入的终态。"""
        active = set(active_keys)
        scheduled = await self._session.scalars(
            select(LifecycleReminder)
            .where(
                LifecycleReminder.order_id == order_id,
                LifecycleReminder.status == ReminderStatus.SCHEDULED,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        count = 0
        for reminder in scheduled:
            if (reminder.reminder_type, reminder.scheduled_local_date) not in active:
                self._cancel(reminder, reason)
                count += 1
        await self._session.flush()
        return count

    async def mark_platform_accepted(
        self,
        reminder_id: int,
        message_id: str,
    ) -> None:
        """记录企业微信平台受理结果，不推断客户已收到。"""
        reminder = await self.get_for_update(reminder_id)
        if reminder is None or reminder.status not in {
            ReminderStatus.SCHEDULED, ReminderStatus.CANCELLED,
        } or reminder.external_message_id is not None:
            return
        # 只保留在途请求的真实受理证据，撤销仍然有效，恢复时据此避免第二次发送。
        reminder.external_message_id = message_id
        reminder.platform_accepted_at = datetime.now(UTC)
        if reminder.status is ReminderStatus.SCHEDULED:
            reminder.status = ReminderStatus.PLATFORM_ACCEPTED
            reminder.failure_reason = None
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="lifecycle_reminder_platform_accepted",
                target_type="lifecycle_reminder",
                target_id=str(reminder.id),
                details={"reminder_type": reminder.reminder_type.value},
            )
        )
        await self._session.flush()

    async def find_by_message_id(
        self,
        message_id: str,
    ) -> LifecycleReminder | None:
        """按企业微信平台消息编号查找已受理提醒。"""
        return cast(
            LifecycleReminder | None,
            await self._session.scalar(
                select(LifecycleReminder).where(
                    LifecycleReminder.external_message_id == message_id
                )
            ),
        )

    async def take_over_locked(self, reminder: LifecycleReminder, reason: str) -> None:
        """调用方已锁定并核实恢复或失败条件，同一事务幂等派单并标记转人工。"""
        # 作业仓储也调用本入口，延迟导入运营仓储避免装配时循环依赖。
        from homestay_bot.repositories.operations import SQLAlchemyOperationsRepository

        await SQLAlchemyOperationsRepository(self._session).create_manual_contact_for_reminder(
            reminder, reason
        )
        await self.mark_manual_followup(reminder, reason)

    async def mark_manual_followup(self, reminder: LifecycleReminder, reason: str) -> None:
        """由已锁定提醒并成功创建任务的调用方记录转人工状态与原因。"""
        reminder.status = ReminderStatus.MANUAL_FOLLOWUP
        reminder.failure_reason = reason[:64]
        reminder.manual_followup_at = datetime.now(UTC)
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="lifecycle_reminder_manual_followup",
                target_type="lifecycle_reminder",
                target_id=str(reminder.id),
                details={"reason": reason[:64]},
            )
        )
        await self._session.flush()

    async def resolve_many(
        self,
        reminder_ids: list[int],
        actor_employee_id: int,
    ) -> int:
        """把管理员确认过的人工跟进提醒批量了结，返回实际了结数量。

        只接受当前确实处于人工跟进的提醒；混入其它状态时整批拒绝并列出编号，
        与批量归档、批量删除保持同一种失败方式：宁可一条不动，也不做一半。
        """
        unique_ids = list(dict.fromkeys(reminder_ids))
        if not unique_ids:
            raise OperationRefused("请先选择要标记为已处理的提醒")
        rows = await self._session.scalars(
            select(LifecycleReminder)
            .where(LifecycleReminder.id.in_(unique_ids))
            .with_for_update()
        )
        reminders = list(rows)
        found = {reminder.id for reminder in reminders}
        missing = [str(value) for value in unique_ids if value not in found]
        if missing:
            raise OperationRefused(
                "以下提醒不存在：" + "、".join(missing)
            )
        wrong_state = [
            str(reminder.id)
            for reminder in reminders
            if reminder.status is not ReminderStatus.MANUAL_FOLLOWUP
        ]
        if wrong_state:
            raise OperationRefused(
                "以下提醒不在人工跟进状态，无法标记已处理："
                + "、".join(wrong_state)
            )
        now = datetime.now(UTC)
        for reminder in reminders:
            reminder.status = ReminderStatus.RESOLVED
            reminder.manual_followup_at = reminder.manual_followup_at or now
        # 批量只记一条含数量的汇总，与业务任务的批量归档保持一致。
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="lifecycle_reminder_resolved",
                target_type="lifecycle_reminder",
                target_id="bulk",
                details={"count": len(reminders), "reminder_ids": sorted(found)},
            )
        )
        await self._session.flush()
        return len(reminders)

    async def get_for_update(self, reminder_id: int) -> LifecycleReminder | None:
        """行锁只保护数据库，跨网络提交后还须覆盖会话里未过期的旧对象。"""
        return await self._session.get(
            LifecycleReminder, reminder_id, with_for_update=True, populate_existing=True
        )


async def fail_scheduled_reminder(session: AsyncSession, reminder_id: int, reason: str) -> None:
    """在作业终态事务中接管仍待发的提醒，已结束、已删除或已受理的提醒不再派单。"""
    repository = SQLAlchemyLifecycleReminderRepository(session)
    reminder = await repository.get_for_update(reminder_id)
    if reminder is not None and reminder.status is ReminderStatus.SCHEDULED:
        await repository.take_over_locked(reminder, reason)
