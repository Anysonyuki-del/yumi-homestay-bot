import logging
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any, Protocol, runtime_checkable

from homestay_bot.domain.models import BusinessTask, HostexWebhookEvent, StayOrder
from homestay_bot.domain.stay_status import StayIdentityConflict, is_excluded_stay_status
from homestay_bot.integrations.hostex_client import (
    Reservation,
    ReservationQuery,
)

logger = logging.getLogger(__name__)


class HostexSyncConflict(RuntimeError):
    """表示 Webhook 不能精确对应一笔百居易订单。"""

    def __init__(self, event_key: str, reservation_count: int) -> None:
        """保留事件键和结果数量供人工复核。"""
        super().__init__(
            f"Hostex event {event_key} matched {reservation_count} reservations"
        )
        self.event_key = event_key
        self.reservation_count = reservation_count


class HostexReservationPort(Protocol):
    """定义订单同步需要的百居易只读接口。"""

    async def list_reservations(
        self, query: ReservationQuery
    ) -> list[Reservation]:
        """按条件查询订单。"""


class OperationsSyncPort(Protocol):
    """定义百居易同步所需的运营仓储操作。"""

    async def require_pending_event(
        self, event_key: str
    ) -> HostexWebhookEvent:
        """读取一条待处理事件。"""

    async def upsert_reservation(self, reservation: Reservation) -> StayOrder:
        """幂等写入订单。"""

    async def pause_conflicting_reminders(self, reservation_code: str) -> None:
        """在当前事务暂停身份冲突订单的待发提醒。"""

    async def mark_event_completed(self, event: HostexWebhookEvent) -> bool:
        """仅在事件状态未变化时标记处理完成。"""

    async def create_turnover(
        self,
        *,
        property_id: int,
        service_date: date,
        order_id: int,
    ) -> BusinessTask | None:
        """幂等创建订单退房日的周转保洁任务。"""

    async def reconcile_reservations(
        self, reservations: list[Reservation]
    ) -> int:
        """批量 upsert 对账窗口订单。"""


@runtime_checkable
class PropertyTitleSourcePort(Protocol):
    """可选：能读取百居易房源列表的客户端（用于同步房名）。"""

    async def list_properties(self) -> list[Any]:
        """返回百居易房源（编号与标题）。"""


@runtime_checkable
class PropertyTitleSinkPort(Protocol):
    """可选：能按百居易房源更新本地房名的仓储。"""

    async def sync_property_titles(self, properties: list[Any]) -> int:
        """按百居易覆盖本地房名，返回变更条数。"""


class LifecycleSchedulePort(Protocol):
    """定义订单同步后登记生命周期提醒的边界。"""

    async def schedule_for_order(self, order_id: int) -> list[object]:
        """为一笔有效订单幂等登记提醒。"""


class TaskLifecyclePort(Protocol):
    """定义订单变化后立即复核关联业务任务的边界。"""

    async def sweep(self, *, order_id: int, limit: int) -> object:
        """只扫描指定订单的有限任务候选。"""


class HostexSyncService:
    """把百居易事件和定时查询统一转换为本地订单。"""

    def __init__(
        self,
        hostex: HostexReservationPort,
        operations: OperationsSyncPort,
        *,
        lifecycle: LifecycleSchedulePort | None = None,
        task_lifecycle: TaskLifecyclePort | None = None,
        before_external: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """注入百居易客户端、运营仓储、事务边界和生命周期调度器。"""
        self._hostex = hostex
        self._operations = operations
        self._lifecycle = lifecycle
        self._task_lifecycle = task_lifecycle
        self._before_external = before_external

    async def handle_event(self, event_key: str) -> None:
        """精确查询事件订单并完成幂等 upsert。"""
        event = await self._operations.require_pending_event(event_key)
        # 已入队的旧事件也必须核验，空编号会令客户端省略过滤条件。
        code = (event.reservation_code or "").strip()
        if not code:
            raise HostexSyncConflict(event.event_key, 0)
        if self._before_external is not None:
            # 事件读取可能持有行锁；提交快照后再访问百居易，缩短锁和连接占用。
            await self._before_external()
        matches = await self._hostex.list_reservations(
            ReservationQuery(reservation_code=code)
        )
        if len(matches) != 1 or matches[0].reservation_code != code:
            # 只处理当前事件订单号的明确住宿冲突，空响应或无关订单不能撤销本单。
            if len({item.stay_code for item in matches if item.reservation_code == code}) > 1:
                await self._operations.pause_conflicting_reminders(code)
            raise HostexSyncConflict(event.event_key, len(matches))
        order = await self._sync_reservation(matches[0])
        await self._ensure_turnover(matches[0], order.id)
        await self._operations.mark_event_completed(event)

    async def reconcile(self, start_date: date, end_date: date) -> int | None:
        """补回运营窗口遗漏订单。部分订单有身份冲突时返回 None，不刷新全店心跳。

        只按入住日过滤会漏掉仍在住的长住单：三天前入住、两天后离店的订单既不在
        入住日窗口内，也就补不回来，而心跳照常成功，运营页把这间房显示成空闲。

        这里发两次查询而不是一次组合查询：入住日区间捕获窗口内开始的订单，退房日
        区间捕获窗口内结束的订单（包含更早入住的在住单），两者按订单编号合并。
        单独使用任一过滤条件的语义是明确的，组合条件是 AND 还是 OR 尚未经过授权
        的契约验证——而只用退房日又会漏掉退房远在窗口之后的长住单。分页与传输
        失败都会从 list_reservations 抛出，调用方因此不会刷新可信心跳。
        """
        by_check_in = await self._hostex.list_reservations(
            ReservationQuery(
                start_check_in_date=start_date,
                end_check_in_date=end_date,
            )
        )
        by_check_out = await self._hostex.list_reservations(
            ReservationQuery(
                start_check_out_date=start_date,
                end_check_out_date=end_date,
            )
        )
        # 现库每个订单号只能存一笔住宿。先检查整个批次，不能先写第一间再丢掉第二间。
        merged: dict[str, Reservation] = {}
        conflicts: set[str] = set()
        for reservation in (*by_check_in, *by_check_out):
            code = reservation.reservation_code
            if code in merged and merged[code].stay_code != reservation.stay_code:
                conflicts.add(code)
            merged[code] = reservation
        # 外调台账独立写库，必须在订单写事务开始前完成最后一次网络读取。
        await self._sync_property_titles()
        # 同房同日只有一个周转键。整批先让取消或改期的旧单释放任务，再接入新单，
        # 否则新单排在前面时会复用即将失效的旧任务，直到下轮对账才恢复。
        synced: list[tuple[Reservation, int]] = []
        for code, reservation in merged.items():
            if code in conflicts:
                await self._operations.pause_conflicting_reminders(code)
                continue
            try:
                order = await self._sync_reservation(reservation)
            except StayIdentityConflict:
                conflicts.add(code)
            else:
                synced.append((reservation, order.id))
        for reservation, order_id in synced:
            await self._ensure_turnover(reservation, order_id)
        if conflicts:
            logger.warning("百居易住宿编号冲突，保留原订单待核实：count=%d", len(conflicts))
            return None
        return len(merged)

    async def _sync_property_titles(self) -> None:
        """顺带把房名同步成百居易的标题（Spec F4）。

        用户决定（2026-09-28）：房名一律以百居易为准，员工在后台改过的也覆盖。
        房名只影响显示和房源卡片，同步失败只记日志，不能让订单对账整体失败。
        """
        if not isinstance(self._hostex, PropertyTitleSourcePort) or not isinstance(
            self._operations, PropertyTitleSinkPort
        ):
            return
        try:
            properties = await self._hostex.list_properties()
        except Exception as error:
            logger.warning("百居易房名同步失败，订单对账不受影响：error_type=%s",
                           type(error).__name__)
            return
        # 写库失败交给外层回滚，不在已失效的事务里继续同步订单。
        changed = await self._operations.sync_property_titles(properties)
        if changed:
            logger.info("百居易房名已同步：changed=%s", changed)

    async def _ensure_turnover(self, reservation: Reservation, order_id: int) -> None:
        """单笔事件和批量对账共用有效订单的周转创建与恢复规则。"""
        if not is_excluded_stay_status(reservation.status):
            await self._operations.create_turnover(
                property_id=reservation.property_id,
                service_date=reservation.check_out_date,
                order_id=order_id,
            )

    async def _sync_reservation(self, reservation: Reservation) -> StayOrder:
        """同步订单、提醒并复核旧任务，周转创建由调用方在复核完成后执行。"""
        try:
            order = await self._operations.upsert_reservation(reservation)
        except StayIdentityConflict:
            await self._operations.pause_conflicting_reminders(reservation.reservation_code)
            raise
        if self._lifecycle is not None:
            # 取消订单也必须进入同一入口，由生命周期服务撤销既有提醒。
            await self._lifecycle.schedule_for_order(order.id)
        if self._task_lifecycle is not None:
            # 订单取消或改期后立即复核，小时巡检仅作为漏网兜底。
            await self._task_lifecycle.sweep(order_id=order.id, limit=100)
        return order
