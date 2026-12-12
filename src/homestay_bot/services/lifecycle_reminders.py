import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

from homestay_bot.domain.enums import Language, ReminderStatus, ReminderType
from homestay_bot.domain.models import LifecycleReminder, StayOrder
from homestay_bot.domain.stay_status import is_checked_out_stay_status, is_excluded_stay_status
from homestay_bot.integrations.wecom.api_client import WeComApiError
from homestay_bot.services.guest_reply_policy import remove_ungrounded_property_claims
from homestay_bot.worker import RetrySafeJobError

WUHAN_TIMEZONE = ZoneInfo("Asia/Shanghai")
_URL_PATTERN = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


@dataclass(frozen=True)
class ReminderSendContext:
    """保存一次主动提醒所需的最小订单、房源和会话事实。"""

    reminder: Any
    order: Any
    property_title: str
    district: str
    address_hint: str
    parking_instructions: str
    open_kfid: str
    external_userid: str
    last_guest_at: datetime
    sent_count: int


class ReminderSendUnavailable(LookupError):
    """表示提醒存在，但缺少可靠且属于订单客户的发送上下文。"""

    def __init__(
        self,
        reminder: Any,
        reason: str,
        *,
        requires_manual: bool = True,
    ) -> None:
        """保留内部提醒对象和固定原因码，不携带客户正文。"""
        super().__init__(reason)
        self.reminder = reminder
        self.reason = reason
        self.requires_manual = requires_manual


class ReminderRepository(Protocol):
    """定义生命周期计划和发送状态仓储。"""

    async def require_order(self, order_id: int) -> Any:
        """返回订单。"""

    async def ensure_reminder(
        self,
        *,
        order_id: int,
        reminder_type: ReminderType,
        scheduled_local_date: date,
        scheduled_at: datetime,
    ) -> Any:
        """幂等创建一项提醒。"""

    async def require_send_context(
        self,
        reminder_id: int,
        *,
        now: datetime,
    ) -> ReminderSendContext:
        """锁定并复核当前计划，再返回客户隔离后的发送上下文。"""

    async def cancel_for_order(self, order_id: int) -> int:
        """撤销订单尚未发送的提醒。"""

    async def cancel_obsolete_for_order(
        self,
        order_id: int,
        active_keys: list[tuple[ReminderType, date]],
    ) -> int:
        """撤销订单改期前遗留的计划中提醒。"""

    async def mark_platform_accepted(
        self,
        reminder_id: int,
        message_id: str,
    ) -> None:
        """记录平台受理，不标记客户已收到。"""

    async def find_by_message_id(self, message_id: str) -> Any | None:
        """按企业微信消息编号查找提醒。"""

    async def get_for_update(self, reminder_id: int) -> LifecycleReminder | None:
        """锁内重读提醒，避免跨事务使用发送前的状态。"""

    async def mark_manual_followup(self, reminder: LifecycleReminder, reason: str) -> None:
        """在提醒锁内记录已经派单的人工跟进。"""


class ReminderJobQueue(Protocol):
    """定义定时提醒任务入队接口。"""

    async def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        available_at: datetime,
        dedupe_key: str,
    ) -> Any:
        """持久化一项定时任务。"""


class ReminderSender(Protocol):
    """定义微信客服文本发送接口。"""

    async def send_text(
        self,
        open_kfid: str,
        external_userid: str,
        content: str,
    ) -> str:
        """发送文本并返回平台消息编号。"""


class ManualContactTasks(Protocol):
    """定义系统创建人工联系任务的边界。"""

    async def create_manual_contact(
        self,
        reminder: Any,
        reason: str,
    ) -> Any:
        """为未能自动送达的提醒创建幂等任务。"""


class ReminderWeatherProvider(Protocol):
    """定义入住前天气摘要查询边界。"""

    async def forecast(
        self,
        district: str,
        target_date: date,
    ) -> str:
        """返回指定武汉区域和日期的精简天气建议。"""


class TourismSearchPort(Protocol):
    """定义可复用的武汉联网查询边界。"""

    async def search(
        self,
        *,
        question: str,
        language: Language,
        queried_on: date,
    ) -> str:
        """执行带明确当前日期的武汉联网查询。"""


class TourismReminderWeatherProvider:
    """把现有武汉联网搜索适配为入住天气摘要。"""

    def __init__(
        self,
        searcher: TourismSearchPort,
        *,
        today_provider: Callable[[], date] | None = None,
    ) -> None:
        """注入联网搜索器和武汉本地日期。"""
        self._searcher = searcher
        self._today_provider = today_provider or (
            lambda: datetime.now(WUHAN_TIMEZONE).date()
        )

    async def forecast(
        self,
        district: str,
        target_date: date,
    ) -> str:
        """查询指定入住日天气，并要求短句、无链接的实用建议。"""
        area = district.strip() or "房源所在区域"
        return await self._searcher.search(
            question=(
                f"查询武汉{area}在{target_date.isoformat()}的天气。"
                "只用三句概括天气、气温和带伞或防晒建议，"
                "不要输出链接，也不要推荐景点。"
            ),
            language=Language.ZH,
            queried_on=self._today_provider(),
        )


def reminder_schedule(order: StayOrder, now: datetime) -> dict[ReminderType, datetime]:
    """调度和投递共用武汉计划，避免补同步或队列积压时补发已过时的相对日期文案。"""
    if is_excluded_stay_status(order.status) or order.check_in_date >= order.check_out_date:
        return {}
    local_now = now.astimezone(WUHAN_TIMEZONE)
    schedule = {
        ReminderType.PRE_ARRIVAL: datetime.combine(
            order.check_in_date - timedelta(days=1), time(18), WUHAN_TIMEZONE
        ),
        ReminderType.ARRIVAL_DAY: datetime.combine(order.check_in_date, time(10), WUHAN_TIMEZONE),
        ReminderType.CHECKOUT: datetime.combine(order.check_out_date, time(9), WUHAN_TIMEZONE),
        ReminderType.THANK_YOU: datetime.combine(order.check_out_date, time(14), WUHAN_TIMEZONE),
    }
    # 已退房或已到感谢时间，只保留当天仍有意义的感谢，不能再催退房。
    if is_checked_out_stay_status(order.status) or local_now >= schedule[ReminderType.THANK_YOU]:
        schedule = {ReminderType.THANK_YOU: schedule[ReminderType.THANK_YOU]}
    return {kind: at for kind, at in schedule.items() if at.date() >= local_now.date()}


class LifecycleReminderService:
    """调度四个武汉时区提醒，并执行安全发送与异步失败回退。"""

    def __init__(
        self,
        reminders: ReminderRepository,
        jobs: ReminderJobQueue,
        sender: ReminderSender,
        tasks: ManualContactTasks,
        *,
        weather: ReminderWeatherProvider | None = None,
        now_provider: Callable[[], datetime] | None = None,
        before_external: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """注入持久化仓储、任务队列、发送器、事务边界和安全时钟。"""
        self._reminders = reminders
        self._jobs = jobs
        self._sender = sender
        self._tasks = tasks
        self._weather = weather
        self._now_provider = now_provider or (lambda: datetime.now(UTC))
        self._before_external = before_external

    async def schedule_for_order(self, order_id: int) -> list[Any]:
        """只登记当前订单仍适用的提醒，同时撤销补同步前遗留的旧计划。"""
        order = await self._reminders.require_order(order_id)
        if is_excluded_stay_status(order.status):
            await self._reminders.cancel_for_order(order.id)
            return []
        schedule = reminder_schedule(order, self._now_provider())
        await self._reminders.cancel_obsolete_for_order(
            order.id, [(kind, at.date()) for kind, at in schedule.items()]
        )
        created: list[Any] = []
        for reminder_type, local_at in schedule.items():
            local_date = local_at.date()
            scheduled_at = local_at.astimezone(UTC)
            reminder = await self._reminders.ensure_reminder(
                order_id=order.id,
                reminder_type=reminder_type,
                scheduled_local_date=local_date,
                scheduled_at=scheduled_at,
            )
            created.append(reminder)
            # 已受理或转人工的旧计划不再入队，即使旧作业已被保留期清理。
            if reminder.status is not ReminderStatus.SCHEDULED:
                continue
            dedupe_key = (
                f"lifecycle:{order.id}:{reminder_type.value}:"
                f"{local_date.isoformat()}"
            )
            await self._jobs.enqueue(
                "lifecycle_send",
                {"reminder_id": reminder.id},
                available_at=scheduled_at,
                dedupe_key=dedupe_key,
            )
        return created

    async def _delivery_context(self, reminder_id: int) -> ReminderSendContext | None:
        """每次取最新计划、会话和额度，失效计划静默结束，缺少发送条件才转人工。"""
        now = self._now_provider().astimezone(UTC)
        try:
            context = await self._reminders.require_send_context(reminder_id, now=now)
        except ReminderSendUnavailable as error:
            if error.requires_manual:
                await self._manual(reminder_id, error.reason)
            return None
        if now - context.last_guest_at.astimezone(UTC) > timedelta(hours=48):
            await self._manual(reminder_id, "send_window_expired")
            return None
        if context.sent_count >= 5:
            await self._manual(reminder_id, "send_count_limit")
            return None
        return context

    async def deliver(self, reminder_id: int) -> None:
        """外部查询不持锁，查询后重新确认订单与收件人，平台受理不等同客户收到。"""
        context = await self._delivery_context(reminder_id)
        if context is None:
            return
        weather = ""
        if context.reminder.reminder_type is ReminderType.PRE_ARRIVAL and self._weather is not None:
            district, target_date = context.district, context.order.check_in_date
            if self._before_external is not None:
                await self._before_external()
            try:
                summary = await self._weather.forecast(district, target_date)
            except Exception:
                # 天气是附加信息，查询失败仍须重新核对计划后才能用固定提示。
                pass
            else:
                weather = self._safe_weather_summary(summary)
            context = await self._delivery_context(reminder_id)
            if context is None:
                return
            if (district, target_date) != (context.district, context.order.check_in_date):
                weather = ""
        content = self._build_content(context, weather)
        if self._before_external is not None:
            await self._before_external()
        try:
            message_id = await self._sender.send_text(
                context.open_kfid,
                context.external_userid,
                content,
            )
        except httpx.ConnectError as error:
            raise RetrySafeJobError("企业微信连接尚未建立") from error
        except httpx.RequestError:
            # 超时等异常无法确认平台是否已受理，不能重发。
            await self._manual(reminder_id, "send_result_uncertain")
            return
        except WeComApiError as error:
            reason = (
                "send_count_limit"
                if error.error_code == 95001
                else f"wecom_error_{error.error_code}"
            )
            await self._manual(reminder_id, reason)
            return
        await self._reminders.mark_platform_accepted(
            reminder_id,
            message_id,
        )

    async def handle_send_failure(
        self,
        external_message_id: str,
        fail_type: int,
    ) -> bool:
        """消费企业微信异步失败事件并幂等转人工，返回是否找到所属提醒。

        重复回执也返回 True：人工待办按提醒编号去重，找到即算认领，调用方据此
        决定是否需要延后补匹配。
        """
        reminder = await self._reminders.find_by_message_id(
            external_message_id
        )
        if reminder is None:
            return False
        await self._manual(
            reminder.id, f"wecom_fail_{fail_type}", expected_status=ReminderStatus.PLATFORM_ACCEPTED
        )
        return True

    async def _manual(
        self,
        reminder_id: int,
        reason: str,
        *,
        expected_status: ReminderStatus = ReminderStatus.SCHEDULED,
    ) -> None:
        """先在行锁内确认仍可转人工，再在同一事务派单，避免撤销后误派任务。"""
        reminder = await self._reminders.get_for_update(reminder_id)
        if reminder is not None and reminder.status is ReminderStatus.CANCELLED:
            # 在途超时或已受理后的失败回执只留证据，订单真正恢复时再转人工。
            if reason == "send_result_uncertain" or reason.startswith("wecom_fail_"):
                reminder.failure_reason = reason
            return
        if reminder is not None and reminder.status is expected_status:
            # worker 会捕获处理器异常再登记失败，建单失败时还要允许终态回调接管。
            await self._tasks.create_manual_contact(reminder, reason)
            await self._reminders.mark_manual_followup(reminder, reason)

    @staticmethod
    def _build_content(context: ReminderSendContext, weather: str) -> str:
        """只按复核后的订单事实和适用的天气摘要构造不含网址和凭证的提醒。"""
        reminder_type = context.reminder.reminder_type
        if reminder_type is ReminderType.PRE_ARRIVAL:
            weather = weather or "武汉天气可能变化，出发前请留意降雨和气温。"
            content = (
                f"温馨提醒：您明天将入住{context.property_title}。"
                f"路线提示：{context.address_hint or '请提前告知出发位置，管家会协助确认路线。'}"
                f"停车提示：{context.parking_instructions or '如需停车，请提前联系管家确认。'}"
                f"天气提示：{weather}"
            )
        elif reminder_type is ReminderType.ARRIVAL_DAY:
            content = (
                f"今天是您入住{context.property_title}的日期，"
                "请告知预计到达时间。房间确认可入住后，"
                "系统会另行发送入住指南、二维码和门锁密码。"
            )
        elif reminder_type is ReminderType.CHECKOUT:
            content = (
                "退房提醒：请按订单约定时间退房，离开前请检查"
                "证件、充电器和其他随身物品。如需协助请告诉我们。"
            )
        else:
            content = (
                "感谢入住 YuMi 民宿，祝您一路顺风。"
                "欢迎下次来武汉时再次入住。"
            )
        return _URL_PATTERN.sub("", content)[:1500]

    @staticmethod
    def _safe_weather_summary(summary: str) -> str:
        """选取最多三句天气建议，去除链接并避免半句截断。"""
        # 摘要来自联网搜索，同样受「不得编造事实」约束，先删说不出来源的民宿信息。
        normalized = " ".join(
            remove_ungrounded_property_claims(_URL_PATTERN.sub("", summary)).split()
        ).strip()
        if not normalized:
            return ""
        sentences = re.split(r"(?<=[。！？!?])", normalized)
        selected: list[str] = []
        length = 0
        for sentence in sentences:
            candidate = sentence.strip()
            if not candidate:
                continue
            if len(selected) >= 3 or length + len(candidate) > 300:
                break
            selected.append(candidate)
            length += len(candidate)
        return "".join(selected)
