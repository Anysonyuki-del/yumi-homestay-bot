"""管理员运营台所需的本地只读批量查询。"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from sqlalchemy import String, case, exists, func, literal, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.ext.asyncio import AsyncSession

from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    ComplaintReviewStatus,
    CredentialDeliveryStatus,
    CustomerMergeStatus,
    ReminderStatus,
    RoomOperationalStatus,
)
from homestay_bot.domain.models import (
    BusinessTask,
    ComplaintReview,
    CredentialDelivery,
    Customer,
    CustomerMergeSuggestion,
    LifecycleReminder,
    PropertyProfile,
    RoomCredential,
    RoomOperationalState,
    StayOrder,
)
from homestay_bot.repositories.admin_dashboard import SQLAlchemyAdminDashboardRepository

TERMINAL_STAY_STATUSES = ("canceled", "cancelled", "declined", "expired", "deleted")
type AttentionKind = Literal[
    "complaint", "credential", "reminder", "customer_merge", "task"
]
type AttentionStatus = (
    ComplaintReviewStatus
    | CredentialDeliveryStatus
    | ReminderStatus
    | CustomerMergeStatus
    | BusinessTaskStatus
)


@dataclass(frozen=True, slots=True)
class AttentionRecord:
    """保存一种待处理领域对象的最小安全投影。"""

    kind: AttentionKind
    record_id: int
    status: AttentionStatus
    property_id: int | None
    room_title: str | None
    updated_at: datetime
    # 排序用投影（Spec L10）。waiting_since 是这件待办开始等人的时间：提醒取转人工
    # 时间（历史空值回退建单时间），其余取建单时间；缺省时服务层回退 updated_at。
    # risk_level 只有客诉有，用于与投诉处理页共用同一套客诉优先级。
    waiting_since: datetime | None = None
    risk_level: str | None = None


@dataclass(frozen=True, slots=True)
class ActiveRoomRecord:
    """保存启用房间及其当前运营状态。"""

    property_id: int
    room_number: str | None
    room_title: str
    status: RoomOperationalStatus


@dataclass(frozen=True, slots=True)
class StayRecord:
    """保存近期运营时间轴与下一笔行动所需的订单日期事实。

    customer_id 与 guest_name 用于把客人名标在日期旁，并按同一客人识别连住；
    checkout_observed_on 是百居易同步到的实际退房日期（可空），用于区分「按计划
    已退房」与「已核验退房」——只有它等于退房日才算核验事实。
    """

    property_id: int
    check_in_date: date
    check_out_date: date
    customer_id: int | None = None
    guest_name: str | None = None
    checkout_observed_on: date | None = None
    # 内部订单主键：住宿条与倒计时以订单为最小单位、共享同一投影的稳定标识；
    # 同名不同客是不同订单，绝不用姓名匹配。默认 0 仅为兼容既有无参构造。
    order_id: int = 0


@dataclass(frozen=True, slots=True)
class RoomTaskCountRecord:
    """保存单个启用房间的开放任务与逾期任务数。"""

    property_id: int
    count: int
    overdue_count: int = 0


class SQLAlchemyAdminOperationsRepository:
    """以固定次数查询聚合运营台数据，查询数不随房间数量增长。"""

    def __init__(self, session: AsyncSession) -> None:
        """保存请求期短会话并复用后台一致读准备器。"""
        self._session = session
        self._consistent_read = SQLAlchemyAdminDashboardRepository(session)

    async def prepare_consistent_read(self) -> None:
        """在首项业务查询前固定只读数据库快照。"""
        await self._consistent_read.prepare_consistent_read()

    async def list_attention(self) -> tuple[AttentionRecord, ...]:
        """分领域读取人工事项，保留原始枚举状态且不读取敏感正文。"""
        records: list[AttentionRecord] = []

        complaint_rows = await self._session.execute(
            select(
                ComplaintReview.id,
                ComplaintReview.status,
                ComplaintReview.updated_at,
                ComplaintReview.created_at,
                ComplaintReview.risk_level,
            )
            .where(
                ComplaintReview.status.in_(
                    (
                        ComplaintReviewStatus.READY_FOR_REVIEW,
                        ComplaintReviewStatus.EDITING,
                        ComplaintReviewStatus.DELIVERY_FAILED,
                        ComplaintReviewStatus.ANALYSIS_FAILED,
                        ComplaintReviewStatus.RETURNED,
                    )
                )
            )
            .order_by(ComplaintReview.updated_at, ComplaintReview.id)
        )
        records.extend(
            AttentionRecord(
                "complaint",
                record_id,
                status,
                None,
                None,
                updated_at,
                waiting_since=created_at,
                risk_level=risk_level,
            )
            for record_id, status, updated_at, created_at, risk_level in complaint_rows
        )

        credential_rows = await self._session.execute(
            select(
                CredentialDelivery.id,
                CredentialDelivery.status,
                PropertyProfile.id,
                PropertyProfile.title,
                CredentialDelivery.updated_at,
                # 凭证没有「转入人工」时间列，以建单时间近似（Spec 队列等待起点）。
                CredentialDelivery.created_at,
            )
            .join(RoomCredential, RoomCredential.id == CredentialDelivery.credential_id)
            .join(PropertyProfile, PropertyProfile.id == RoomCredential.property_id)
            .where(
                CredentialDelivery.status.in_(
                    (
                        CredentialDeliveryStatus.NEEDS_REVIEW,
                        CredentialDeliveryStatus.MANUAL_FOLLOWUP,
                    )
                )
            )
            .order_by(CredentialDelivery.updated_at, CredentialDelivery.id)
        )
        records.extend(
            AttentionRecord(
                "credential",
                record_id,
                status,
                property_id,
                room_title,
                updated_at,
                waiting_since=created_at,
            )
            for record_id, status, property_id, room_title, updated_at, created_at in (
                credential_rows
            )
        )

        # 这里刻意不再限定派生任务的状态。原先只认「仍处于待确认」的派生任务，
        # 于是管理员一旦推进或取消那条任务，提醒就重新冒回「待我关注」——而提醒
        # 自己没有出口状态，所以再也下不去。判据应当是「这条提醒是否已被移交」，
        # 而不是「移交出去的那条任务此刻停在哪一格」。
        derived_manual_task_exists = exists(
            select(BusinessTask.id).where(
                BusinessTask.dedupe_key
                == literal("lifecycle-manual:")
                + sa_cast(LifecycleReminder.id, String),
            )
        )
        reminder_rows = await self._session.execute(
            select(
                LifecycleReminder.id,
                LifecycleReminder.status,
                PropertyProfile.id,
                PropertyProfile.title,
                LifecycleReminder.updated_at,
                # 提醒先排程（SCHEDULED）、后转人工，建单时间不是开始等人的时间；
                # 历史记录可能没写转人工时间，回退建单时间（Spec S3）。
                func.coalesce(
                    LifecycleReminder.manual_followup_at, LifecycleReminder.created_at
                ),
            )
            .join(StayOrder, StayOrder.id == LifecycleReminder.order_id)
            .join(PropertyProfile, PropertyProfile.id == StayOrder.property_id)
            .where(
                LifecycleReminder.status == ReminderStatus.MANUAL_FOLLOWUP,
                ~derived_manual_task_exists,
            )
            .order_by(LifecycleReminder.updated_at, LifecycleReminder.id)
        )
        records.extend(
            AttentionRecord(
                "reminder",
                record_id,
                status,
                property_id,
                room_title,
                updated_at,
                waiting_since=waiting_since,
            )
            for record_id, status, property_id, room_title, updated_at, waiting_since in (
                reminder_rows
            )
        )

        merge_rows = await self._session.execute(
            select(
                CustomerMergeSuggestion.id,
                CustomerMergeSuggestion.status,
                CustomerMergeSuggestion.updated_at,
                CustomerMergeSuggestion.created_at,
            )
            .where(CustomerMergeSuggestion.status == CustomerMergeStatus.PENDING)
            .order_by(CustomerMergeSuggestion.updated_at, CustomerMergeSuggestion.id)
        )
        records.extend(
            AttentionRecord(
                "customer_merge",
                record_id,
                status,
                None,
                None,
                updated_at,
                waiting_since=created_at,
            )
            for record_id, status, updated_at, created_at in merge_rows
        )

        task_rows = await self._session.execute(
            select(
                BusinessTask.id,
                BusinessTask.status,
                PropertyProfile.id,
                PropertyProfile.title,
                BusinessTask.updated_at,
                BusinessTask.created_at,
            )
            .outerjoin(PropertyProfile, PropertyProfile.id == BusinessTask.property_id)
            .where(BusinessTask.status == BusinessTaskStatus.PENDING_CONFIRMATION)
            .order_by(BusinessTask.updated_at, BusinessTask.id)
        )
        records.extend(
            AttentionRecord(
                "task",
                record_id,
                status,
                property_id,
                room_title,
                updated_at,
                waiting_since=created_at,
            )
            for record_id, status, property_id, room_title, updated_at, created_at in task_rows
        )
        return tuple(records)

    async def count_attention(self) -> int:
        """返回人工事项总数，与关注页列表严格同源。

        总览此前自己写了一份 COUNT，与本方法的谓词有三处分歧（不计业务任务、
        不排除已移交的提醒、漏掉客诉的退回状态），于是两个页面对同一件事给出
        两个数字。数字要一致，唯一可靠的办法是共用同一段查询而不是各写一遍。
        """
        return len(await self.list_attention())

    async def list_active_rooms(self) -> tuple[ActiveRoomRecord, ...]:
        """批量读取全部启用房间，缺失房态统一投影为未开始。"""
        rows = await self._session.execute(
            select(
                PropertyProfile.id,
                PropertyProfile.room_number,
                PropertyProfile.title,
                RoomOperationalState.status,
            )
            .outerjoin(
                RoomOperationalState,
                RoomOperationalState.property_id == PropertyProfile.id,
            )
            .where(PropertyProfile.is_active.is_(True))
            .order_by(PropertyProfile.title, PropertyProfile.id)
        )
        return tuple(
            ActiveRoomRecord(
                property_id=property_id,
                room_number=room_number,
                room_title=room_title,
                status=status or RoomOperationalStatus.NOT_STARTED,
            )
            for property_id, room_number, room_title, status in rows
        )

    async def list_room_stays(
        self,
        start_date: date,
        end_date: date,
    ) -> tuple[StayRecord, ...]:
        """批量读取时间窗内与启用房间相交的有效订单。"""
        rows = await self._session.execute(
            select(
                StayOrder.property_id,
                StayOrder.check_in_date,
                StayOrder.check_out_date,
                StayOrder.customer_id,
                # 客人未关联时保持 None，页面回落到中性称呼，不编造姓名。
                Customer.display_name,
                StayOrder.checkout_observed_on,
                StayOrder.id,
            )
            .join(PropertyProfile, PropertyProfile.id == StayOrder.property_id)
            # 左连接：订单未关联客户时仍要出现在时间轴里。
            .outerjoin(Customer, Customer.id == StayOrder.customer_id)
            .where(
                PropertyProfile.is_active.is_(True),
                StayOrder.check_out_date > start_date,
                StayOrder.check_in_date < end_date,
                func.lower(func.trim(StayOrder.status)).not_in(TERMINAL_STAY_STATUSES),
            )
            .order_by(StayOrder.property_id, StayOrder.check_in_date, StayOrder.id)
        )
        return tuple(
            StayRecord(
                property_id=property_id,
                check_in_date=check_in_date,
                check_out_date=check_out_date,
                customer_id=customer_id,
                guest_name=guest_name,
                checkout_observed_on=checkout_observed_on,
                order_id=order_id,
            )
            for (
                property_id,
                check_in_date,
                check_out_date,
                customer_id,
                guest_name,
                checkout_observed_on,
                order_id,
            ) in rows
        )

    async def list_open_task_counts(
        self,
        local_date: date,
    ) -> tuple[RoomTaskCountRecord, ...]:
        """按启用房间批量统计开放任务及其中已经逾期的数量。"""
        rows = await self._session.execute(
            select(
                BusinessTask.property_id,
                func.count(BusinessTask.id),
                func.sum(
                    case(
                        (BusinessTask.service_date < local_date, 1),
                        else_=0,
                    )
                ),
            )
            .join(PropertyProfile, PropertyProfile.id == BusinessTask.property_id)
            .where(
                PropertyProfile.is_active.is_(True),
                BusinessTask.status.not_in(
                    (
                        BusinessTaskStatus.COMPLETED,
                        BusinessTaskStatus.CANCELLED,
                        BusinessTaskStatus.EXPIRED,
                    )
                ),
            )
            .group_by(BusinessTask.property_id)
        )
        return tuple(
            RoomTaskCountRecord(
                property_id=property_id,
                count=int(count),
                overdue_count=int(overdue_count or 0),
            )
            for property_id, count, overdue_count in rows
            if property_id is not None
        )
