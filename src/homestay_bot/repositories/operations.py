from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import (
    String,
    and_,
    case,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from homestay_bot.display import refusal_message, task_refusal_label
from homestay_bot.domain.enums import (
    ARCHIVABLE_TASK_STATUSES,
    BusinessTaskOrigin,
    BusinessTaskStatus,
    BusinessTaskType,
    ConversationMode,
    CustomerIdentityProvider,
    JobStatus,
    MessageOrigin,
    RoomOperationalStatus,
    TaskClosureReason,
    TaskClosureSource,
)
from homestay_bot.domain.errors import OperationRefused
from homestay_bot.domain.models import (
    AuditLog,
    BusinessTask,
    Conversation,
    Customer,
    CustomerIdentity,
    Employee,
    HostexWebhookEvent,
    Job,
    KnowledgeEntry,
    KnowledgeImage,
    LifecycleReminder,
    Message,
    PropertyProfile,
    PurgedTaskMark,
    RoomOperationalState,
    StayOrder,
    TaskAttachment,
)
from homestay_bot.domain.stay_status import (
    HOSTEX_GUEST_PLACEHOLDER,
    StayIdentityConflict,
    is_checked_out_stay_status,
    is_excluded_stay_status,
)
from homestay_bot.domain.task_lifecycle import (
    IDLE_RELEASE_MINUTES,
    TaskLifecycleCandidate,
    local_service_window_expires_at,
    manual_contact_expires_at,
)
from homestay_bot.integrations.hostex_client import Reservation
from homestay_bot.repositories.lifecycle_reminders import SQLAlchemyLifecycleReminderRepository
from homestay_bot.services.knowledge_service import PropertyCard

WUHAN_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _wuhan_today() -> date:
    """返回武汉本地日期，避免 UTC 跨日导致退房观察日偏移。"""
    return datetime.now(WUHAN_TIMEZONE).date()


# 删除墓碑的保留期：与归档任务保留期一致。墓碑只防止「刚删完又被同步造回来」，
# 过期后允许重建，避免永久封禁某个房间的某一天。
PURGED_MARK_RETENTION_DAYS = 180




# 结束企业微信原生人工会话的任务类型；处理器在 application 里装配。
KF_SESSION_END_JOB_TYPE = "wecom_kf_session_end"


_TERMINAL_TASK_STATUSES = (
    BusinessTaskStatus.COMPLETED,
    BusinessTaskStatus.CANCELLED,
    BusinessTaskStatus.EXPIRED,
)
# 同一服务日内的状态次序（Spec L3，用户裁决 D7）。管理员先看轮到自己调度的；
# 执行人优先收尾：做了一半的、待检查（执行人仍可补清单、传照片、标记完成）在前，
# 尚未开工的已分派在后。
_ADMIN_SAME_DAY_ORDER = (
    BusinessTaskStatus.PENDING_CONFIRMATION,
    BusinessTaskStatus.PENDING_ASSIGNMENT,
    BusinessTaskStatus.PENDING_INSPECTION,
    BusinessTaskStatus.IN_PROGRESS,
    BusinessTaskStatus.ASSIGNED,
)
_ASSIGNEE_SAME_DAY_ORDER = (
    BusinessTaskStatus.IN_PROGRESS,
    BusinessTaskStatus.PENDING_INSPECTION,
    BusinessTaskStatus.ASSIGNED,
    BusinessTaskStatus.PENDING_CONFIRMATION,
    BusinessTaskStatus.PENDING_ASSIGNMENT,
)


def _task_list_order(
    *,
    archived: bool,
    status: BusinessTaskStatus | None,
    same_day_status_order: tuple[BusinessTaskStatus, ...],
) -> tuple[Any, ...]:
    """按视图选择任务列表排序（Spec L3–L5）。

    - 归档视图（含同时筛了终态）：最近归档的在前；
    - 未选归档、只筛终态：最近关闭的在前，再看更新时间；
    - 其余（开放任务）：服务日升序、无日期最前（保持原有），同日按角色的状态次序。
    状态优先级用条件式 case，映射式 case(value=列) 会让枚举列全部落进默认档。
    """
    if archived:
        return (BusinessTask.archived_at.desc().nullslast(), BusinessTask.id.desc())
    if status in _TERMINAL_TASK_STATUSES:
        return (
            BusinessTask.closed_at.desc().nullslast(),
            BusinessTask.updated_at.desc(),
            BusinessTask.id.desc(),
        )
    return (
        BusinessTask.service_date.asc().nullsfirst(),
        case(
            *(
                (BusinessTask.status == member, rank)
                for rank, member in enumerate(same_day_status_order)
            ),
            else_=len(same_day_status_order),
        ),
        BusinessTask.id,
    )


def _accepted_by(details: object) -> str:
    """从接管审计里取接入的管家；没有接入时为空。"""
    return str(details.get("accepted_by") or "") if isinstance(details, dict) else ""


class SQLAlchemyOperationsRepository:
    """提供运营模型的最小幂等写入入口。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        local_date_provider: Callable[[], date] | None = None,
    ) -> None:
        """绑定当前运营事务。"""
        self._session = session
        self._local_date_provider = local_date_provider or _wuhan_today

    async def _add_business_task_once(
        self,
        task: BusinessTask,
        lookup: Select[tuple[BusinessTask]],
    ) -> tuple[BusinessTask, bool]:
        """在保存点内创建唯一任务；竞争时返回已存在任务和 False。"""
        # 先刷新外层 pending 状态，后续只捕获候选任务自身的唯一键竞争。
        await self._session.flush()
        try:
            async with self._session.begin_nested():
                # 候选任务必须在保存点建立后才加入 session，避免冲突回滚外层写入。
                self._session.add(task)
                await self._session.flush()
        except IntegrityError:
            existing = await self._session.scalar(lookup)
            if existing is None:
                raise
            return existing, False
        return task, True

    async def create_turnover(
        self,
        *,
        property_id: int,
        service_date: date,
        order_id: int | None = None,
    ) -> BusinessTask | None:
        """按房间和服务日幂等创建周转保洁任务。

        返回 None 表示这条来源已被管理员永久删除且仍在保留期内，因此刻意不重建。
        这不是错误：同步照常继续，只是不把已经处理完并清理掉的历史工作造回来。
        """
        dedupe_key = f"turnover:{property_id}:{service_date.isoformat()}"
        lookup = (
            select(BusinessTask).where(BusinessTask.dedupe_key == dedupe_key)
            .execution_options(populate_existing=True)
        )
        existing = await self._session.scalar(lookup)
        if existing is not None:
            # 日程往返、订单恢复或同房同日换单时复用唯一键。普通对账不锁全部任务，
            # 只在确实需要恢复时锁内重读，保留人工终态、归档和所有执行证据。
            if order_id is not None and existing.status is BusinessTaskStatus.EXPIRED:
                existing = await self._session.scalar(lookup.with_for_update())
                if existing is not None and (
                    existing.status is BusinessTaskStatus.EXPIRED
                    and existing.origin_kind is BusinessTaskOrigin.TURNOVER
                    and existing.task_type is BusinessTaskType.CLEANING
                    and existing.closure_source is TaskClosureSource.SYSTEM
                    and existing.closure_reason_code in (
                        TaskClosureReason.ORDER_CANCELLED, TaskClosureReason.SUPERSEDED
                    )
                    and existing.archived_at is None
                    and existing.assigned_employee_id is None
                    and existing.property_id == property_id
                    and existing.service_date == service_date
                    and not existing.checklist
                    and not await self._session.scalar(
                        select(exists().where(TaskAttachment.task_id == existing.id))
                    )
                ):
                    self._session.add(AuditLog(
                        action="business_task_reactivated", target_type="business_task",
                        target_id=str(existing.id),
                        details={"previous_order_id": existing.order_id, "order_id": order_id},
                    ))
                    existing.order_id = order_id
                    existing.status = BusinessTaskStatus.PENDING_ASSIGNMENT
                    existing.closed_at = None
                    existing.closure_reason_code = None
                    existing.closure_source = None
                    existing.closed_by_employee_id = None
                    await self._session.flush()
            if existing is not None:
                return existing
        # 永久删除会把去重依据一并删掉，只查现存任务的话，下一次同步就会把已经
        # 处理完并被清理的历史工作重新造成待分派任务。墓碑在保留期内挡住重建。
        if await self._purged_mark(dedupe_key) is not None:
            return None
        task = BusinessTask(
            dedupe_key=dedupe_key,
            task_type=BusinessTaskType.CLEANING,
            status=BusinessTaskStatus.PENDING_ASSIGNMENT,
            origin_kind=BusinessTaskOrigin.TURNOVER,
            order_id=order_id,
            property_id=property_id,
            service_date=service_date,
            description="退房后周转保洁",
        )
        saved, _ = await self._add_business_task_once(task, lookup)
        return saved

    # 允许管理员手动创建的运营事项；manual_contact 由生命周期派生，排除在外。
    _MANUAL_TASK_TYPES = frozenset(
        {
            BusinessTaskType.CLEANING,
            BusinessTaskType.MAINTENANCE,
            BusinessTaskType.SUPPLIES,
            BusinessTaskType.SPECIAL_SERVICE,
            BusinessTaskType.EARLY_CHECK_IN,
            BusinessTaskType.LATE_CHECK_OUT,
        }
    )

    async def create_manual_task(
        self,
        *,
        task_type: BusinessTaskType,
        property_id: int,
        service_date: date,
        description: str,
        actor_employee_id: int,
        assigned_employee_id: int | None = None,
    ) -> BusinessTask:
        """管理员手动创建可执行任务；不参与去重，来源标记为手动。

        校验放在插入之前，让被拒时得到具体文案（OperationRefused），而不是撞上
        数据库 CHECK 约束抛出无法向用户解释的 IntegrityError。待分派及之后的状态
        都要求 property 与 service_date，故两者在此为必填。
        """
        if task_type not in self._MANUAL_TASK_TYPES:
            raise OperationRefused("该任务类型不支持手动创建")
        cleaned_description = description.strip()
        if not cleaned_description:
            raise OperationRefused("请填写任务说明")
        prop = await self._session.get(PropertyProfile, property_id)
        if prop is None or not prop.is_active:
            raise OperationRefused("房间不存在或已停用")
        status = BusinessTaskStatus.PENDING_ASSIGNMENT
        assignee_id: int | None = None
        if assigned_employee_id is not None:
            assignee = await self._session.get(Employee, assigned_employee_id)
            if assignee is None or not assignee.is_active:
                raise OperationRefused("执行员工不存在或已停用")
            assignee_id = assigned_employee_id
            status = BusinessTaskStatus.ASSIGNED
        task = BusinessTask(
            dedupe_key=None,
            task_type=task_type,
            status=status,
            origin_kind=BusinessTaskOrigin.MANUAL,
            property_id=property_id,
            service_date=service_date,
            assigned_employee_id=assignee_id,
            description=cleaned_description,
        )
        self._session.add(task)
        await self._session.flush()
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_manual_created",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "task_type": task_type.value,
                    "property_id": property_id,
                    "service_date": service_date.isoformat(),
                    "assigned": assignee_id is not None,
                },
            )
        )
        await self._session.flush()
        return task

    async def create_manual_contact_for_reminder(
        self,
        reminder: LifecycleReminder,
        reason: str,
    ) -> BusinessTask:
        """按提醒编号幂等创建不含客户正文的人工联系任务。"""
        dedupe_key = f"lifecycle-manual:{reminder.id}"
        lookup = select(BusinessTask).where(BusinessTask.dedupe_key == dedupe_key)
        existing = await self._session.scalar(lookup)
        if existing is not None:
            return existing
        order = await self._session.get(StayOrder, reminder.order_id)
        if order is None:
            raise LookupError("提醒关联订单不存在")
        reason_labels = {
            "send_window_expired": "已超过 48 小时发送窗口",
            "send_count_limit": "已达到主动发送条数限制",
            "send_result_uncertain": "平台发送结果不明确",
            "verified_wecom_conversation_missing": "缺少可靠微信会话",
            "order_customer_missing": "订单尚未关联客户",
            "property_missing": "订单关联房间缺失",
            "wecom_fail_4": "已超过 48 小时发送窗口",
            "wecom_fail_5": "客服会话已关闭",
            "wecom_fail_6": "已超过 5 条主动消息限制",
            "wecom_fail_10": "客户拒收",
        }
        reason_label = reason_labels.get(reason, "企业微信发送失败")
        task = BusinessTask(
            dedupe_key=dedupe_key,
            task_type=BusinessTaskType.MANUAL_CONTACT,
            status=BusinessTaskStatus.PENDING_CONFIRMATION,
            origin_kind=BusinessTaskOrigin.LIFECYCLE_REMINDER,
            customer_id=order.customer_id,
            order_id=order.id,
            property_id=order.property_id,
            service_date=reminder.scheduled_local_date,
            description=(
                f"主动入住提醒未能自动发送（{reason_label}），"
                "请人工联系客户。"
            ),
            expires_at=manual_contact_expires_at(
                reminder.reminder_type,
                reminder.scheduled_at,
            ),
        )
        task, created = await self._add_business_task_once(task, lookup)
        if not created:
            return task
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="lifecycle_manual_contact_created",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "reminder_id": reminder.id,
                    "reason": reason[:64],
                },
            )
        )
        await self._session.flush()
        return task

    async def list_all_open(
        self,
        *,
        offset: int,
        limit: int,
        status: BusinessTaskStatus | None = None,
        task_type: BusinessTaskType | None = None,
        service_date: date | None = None,
        property_id: int | None = None,
        assigned_employee_id: int | None = None,
        overdue_before: date | None = None,
        archived: bool = False,
    ) -> list[BusinessTask]:
        """按稳定顺序分页返回未关闭任务；默认排除已归档。"""
        conditions: list[Any] = [
            BusinessTask.archived_at.is_not(None)
            if archived
            else BusinessTask.archived_at.is_(None)
        ]
        if status is None and not archived:
            # 归档只收终态任务，归档视图再叠加「仅开放态」会恒为空。
            conditions.append(
                BusinessTask.status.not_in(
                    [
                        BusinessTaskStatus.COMPLETED,
                        BusinessTaskStatus.CANCELLED,
                        BusinessTaskStatus.EXPIRED,
                    ]
                )
            )
        for value, column in (
            (task_type, BusinessTask.task_type),
            (service_date, BusinessTask.service_date),
            (property_id, BusinessTask.property_id),
            (assigned_employee_id, BusinessTask.assigned_employee_id),
        ):
            if value is not None:
                conditions.append(column == value)
        if overdue_before is not None:
            conditions.append(BusinessTask.service_date < overdue_before)
        if status is not None:
            # 显式筛选终态时允许管理员查看历史；默认列表仍只展示开放任务。
            conditions.append(BusinessTask.status == status)
        return list(
            (
                await self._session.scalars(
                    select(BusinessTask).where(*conditions)
                    .order_by(
                        *_task_list_order(
                            archived=archived,
                            status=status,
                            same_day_status_order=_ADMIN_SAME_DAY_ORDER,
                        )
                    )
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        )

    async def list_assigned_open(
        self,
        employee_id: int,
        *,
        offset: int,
        limit: int,
        status: BusinessTaskStatus | None = None,
        task_type: BusinessTaskType | None = None,
        service_date: date | None = None,
        property_id: int | None = None,
        overdue_before: date | None = None,
    ) -> list[BusinessTask]:
        """分页返回分派给指定员工的未关闭任务。"""
        conditions: list[Any] = [BusinessTask.assigned_employee_id == employee_id]
        if status is None:
            conditions.append(
                BusinessTask.status.not_in(
                    [
                        BusinessTaskStatus.COMPLETED,
                        BusinessTaskStatus.CANCELLED,
                        BusinessTaskStatus.EXPIRED,
                    ]
                )
            )
        for value, column in (
            (task_type, BusinessTask.task_type),
            (service_date, BusinessTask.service_date),
            (property_id, BusinessTask.property_id),
        ):
            if value is not None:
                conditions.append(column == value)
        if overdue_before is not None:
            conditions.append(BusinessTask.service_date < overdue_before)
        if status is not None:
            # 普通员工只能看到曾经分派给自己的终态任务。
            conditions.append(BusinessTask.status == status)
        return list(
            (
                await self._session.scalars(
                    select(BusinessTask).where(*conditions)
                    .order_by(
                        *_task_list_order(
                            archived=False,
                            status=status,
                            same_day_status_order=_ASSIGNEE_SAME_DAY_ORDER,
                        )
                    )
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        )

    async def get_task(self, task_id: int) -> BusinessTask | None:
        """按主键读取任务，不加载客户或凭证关系。"""
        return await self._session.get(BusinessTask, task_id)

    async def prepare_assignment(
        self,
        *,
        task_id: int,
        assigned_employee_id: int,
        property_id: int,
        service_date: date,
        actor_employee_id: int,
    ) -> BusinessTask:
        """锁定任务，校验执行员工并补齐分派字段。"""
        task = await self.require_for_update(task_id)
        assignee = await self._session.get(Employee, assigned_employee_id)
        if assignee is None or not assignee.is_active:
            raise ValueError("执行员工不存在或已停用")
        if task.status not in {
            BusinessTaskStatus.PENDING_CONFIRMATION,
            BusinessTaskStatus.PENDING_ASSIGNMENT,
        }:
            raise ValueError("当前任务状态不能分派")
        task.property_id = property_id
        task.service_date = service_date
        task.assigned_employee_id = assigned_employee_id
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_assignment_prepared",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "assigned_employee_id": assigned_employee_id,
                    "property_id": property_id,
                    "service_date": service_date.isoformat(),
                },
            )
        )
        await self._session.flush()
        return task

    async def assignment_options(self) -> dict[str, list[object]]:
        """返回启用员工和启用房间，不包含联系方式或凭证。"""
        employees: list[object] = list(
            (
                await self._session.scalars(
                    select(Employee)
                    .where(Employee.is_active.is_(True))
                    .order_by(Employee.name, Employee.id)
                )
            ).all()
        )
        properties: list[object] = list(
            (
                await self._session.scalars(
                    select(PropertyProfile)
                    .where(PropertyProfile.is_active.is_(True))
                    .order_by(PropertyProfile.title, PropertyProfile.id)
                )
            ).all()
        )
        return {
            "employees": employees,
            "properties": properties,
        }

    async def update_task_checklist(
        self,
        *,
        task_id: int,
        employee_id: int,
        checklist: dict[str, bool],
    ) -> BusinessTask:
        """锁定任务并保存白名单检查项，审计不记录任务正文。"""
        task = await self.require_for_update(task_id)
        if task.assigned_employee_id != employee_id:
            raise PermissionError("只有任务执行员工可以更新检查清单")
        self._require_evidence_status(task)
        allowed_keys = {"clean", "supplies", "damage"}
        if set(checklist) != allowed_keys or not all(
            isinstance(value, bool) for value in checklist.values()
        ):
            raise ValueError("检查清单字段无效")
        task.checklist = dict(checklist)
        self._session.add(
            AuditLog(
                actor_employee_id=employee_id,
                action="business_task_checklist_updated",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "completed_count": sum(checklist.values()),
                    "required_count": len(allowed_keys),
                },
            )
        )
        await self._session.flush()
        return task

    async def add_task_attachment(
        self,
        *,
        task_id: int,
        file_id: str,
        uploaded_by: int,
        kind: str = "photo",
    ) -> TaskAttachment:
        """锁定任务并登记私有附件引用，不在审计中保存文件编号。"""
        task = await self.require_for_update(task_id)
        if task.assigned_employee_id != uploaded_by:
            raise PermissionError("只有任务执行员工可以上传现场照片")
        self._require_evidence_status(task)
        attachment = TaskAttachment(
            task_id=task.id,
            private_file_id=file_id,
            kind=kind,
            uploaded_by=uploaded_by,
        )
        self._session.add(attachment)
        await self._session.flush()
        self._session.add(
            AuditLog(
                actor_employee_id=uploaded_by,
                action="business_task_attachment_added",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "attachment_id": attachment.id,
                    "kind": kind,
                },
            )
        )
        await self._session.flush()
        return attachment

    async def list_task_attachments(self, task_id: int) -> list[TaskAttachment]:
        """返回任务附件元数据，不读取私有文件内容。"""
        return list(
            (
                await self._session.scalars(
                    select(TaskAttachment)
                    .where(TaskAttachment.task_id == task_id)
                    .order_by(TaskAttachment.id)
                )
            ).all()
        )

    async def get_attachment_by_file_id(
        self,
        file_id: str,
    ) -> TaskAttachment | None:
        """按随机私有文件编号查找任务附件。"""
        return cast(
            TaskAttachment | None,
            await self._session.scalar(
                select(TaskAttachment).where(
                    TaskAttachment.private_file_id == file_id
                )
            ),
        )

    async def has_photo_attachment(self, task_id: int) -> bool:
        """判断任务是否至少登记一张现场照片。"""
        attachment_id = await self._session.scalar(
            select(TaskAttachment.id)
            .where(
                TaskAttachment.task_id == task_id,
                TaskAttachment.kind == "photo",
            )
            .limit(1)
        )
        return attachment_id is not None

    async def archive_task(
        self,
        task_id: int,
        actor_employee_id: int,
    ) -> BusinessTask:
        """把单条终态任务移入归档，开放中的任务拒绝归档。"""
        task = await self._session.scalar(
            select(BusinessTask)
            .where(BusinessTask.id == task_id)
            .with_for_update()
        )
        if task is None:
            raise LookupError("任务不存在")
        if task.status not in ARCHIVABLE_TASK_STATUSES:
            raise OperationRefused("只有已完成、已取消或已失效的任务可以归档")
        if task.archived_at is not None:
            return task
        task.archived_at = datetime.now(UTC)
        task.archived_by_employee_id = actor_employee_id
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_archived",
                target_type="business_task",
                target_id=str(task_id),
                details={"status": task.status.value, "count": 1},
            )
        )
        await self._session.flush()
        return task

    async def restore_task(
        self,
        task_id: int,
        actor_employee_id: int,
    ) -> BusinessTask:
        """把任务移出归档，状态本身不变。"""
        task = await self._session.scalar(
            select(BusinessTask)
            .where(BusinessTask.id == task_id)
            .with_for_update()
        )
        if task is None:
            raise LookupError("任务不存在")
        if task.archived_at is None:
            return task
        task.archived_at = None
        task.archived_by_employee_id = None
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_restored",
                target_type="business_task",
                target_id=str(task_id),
                details={"status": task.status.value},
            )
        )
        await self._session.flush()
        return task

    async def attachment_file_ids(self, task_id: int) -> list[str]:
        """返回任务全部附件的私有文件编号，供调用方先行删除磁盘文件。"""
        return list(
            await self._session.scalars(
                select(TaskAttachment.private_file_id).where(
                    TaskAttachment.task_id == task_id
                )
            )
        )

    async def describe_refused_tasks(
        self,
        tasks: Iterable[BusinessTask],
        *,
        reason: str,
        next_step: str,
    ) -> str:
        """使用已加载的拒绝任务，一次读取房间安全名称并生成有界提示。"""
        items = sorted(tasks, key=lambda task: task.id)
        property_ids = {task.property_id for task in items if task.property_id is not None}
        # 停用房源也参与定位；失败路径仅查询这三个字段，不带说明、地址或客户资料。
        room_names: dict[int, str] = {}
        if property_ids:
            rooms = (
                await self._session.execute(
                    select(PropertyProfile.id, PropertyProfile.room_number, PropertyProfile.title)
                    .where(PropertyProfile.id.in_(property_ids))
                )
            ).all()
            room_names = {room.id: room.room_number or room.title for room in rooms}

        def labels(room_limit: int) -> list[str]:
            """按当前房间名预算生成标签，给纯格式助手选择可放下的条数。"""
            return [
                task_refusal_label(
                    task.id,
                    task.task_type,
                    room_names.get(task.property_id) if task.property_id is not None else None,
                    task.service_date,
                    task.status,
                    room_limit,
                )
                for task in items
            ]

        return refusal_message(reason, labels, len(items), next_step)

    async def require_assignable(
        self,
        task_ids: list[int],
    ) -> list[tuple[int, int, date]]:
        """校验任务可批量分派，返回各自的编号、房间与服务日期。

        沿用每条任务自身的房间与日期，只补执行人：这些任务分属不同房间和
        日期，批量覆盖这两项才是危险操作。缺房间或日期的任务本就需要人工
        补齐，混入批量没有意义，这里连同状态不符的一起整批拒绝。
        """
        if not task_ids:
            raise OperationRefused("请先勾选要分派的任务")
        unique_ids = sorted(set(task_ids))
        tasks = list(
            await self._session.scalars(
                select(BusinessTask).where(BusinessTask.id.in_(unique_ids))
            )
        )
        if missing := sorted(set(unique_ids) - {task.id for task in tasks}):
            raise LookupError(f"任务不存在：{missing}")
        assignable_statuses = (
            BusinessTaskStatus.PENDING_CONFIRMATION,
            BusinessTaskStatus.PENDING_ASSIGNMENT,
        )
        if blocked := [task for task in tasks if task.status not in assignable_statuses]:
            raise OperationRefused(
                await self.describe_refused_tasks(
                    blocked,
                    reason="只有待确认或待分派的任务可以分派",
                    next_step="请取消勾选这些任务后重试",
                )
            )
        if incomplete := [
            task
            for task in tasks
            if task.property_id is None or task.service_date is None
        ]:
            raise OperationRefused(
                await self.describe_refused_tasks(
                    incomplete,
                    reason="这些任务缺少房间或服务日期",
                    next_step="请先在任务详情补齐后再分派",
                )
            )
        return [
            (task.id, cast(int, task.property_id), cast(date, task.service_date))
            for task in sorted(tasks, key=lambda item: item.id)
        ]

    async def require_purgeable(self, task_ids: list[int]) -> list[str]:
        """锁住并复核整批任务均存在且已归档，返回其附件的私有文件编号。

        行锁按编号升序取得并持有到外层事务结束，与恢复归档的单行锁互斥：恢复先
        提交则这里读到未归档而整批拒绝；这里先锁住则恢复等到删除提交后只会看到
        任务不存在。刻意不用 SKIP LOCKED——那会把用户明确勾选的一整批静默删成
        一部分。populate_existing 让锁后读到的新行版本覆盖会话里可能早已加载的
        旧 archived_at，否则锁住了新版本却仍按旧值判断。

        混入缺失或未归档任务时拒绝整批，不静默跳过。附件编号只在锁定并校验通过
        后读取；磁盘照片由提交后的 worker 删除，这里不碰文件。
        """
        if not task_ids:
            raise OperationRefused("请先勾选要删除的任务")
        unique_ids = sorted(set(task_ids))
        tasks = list(
            await self._session.scalars(
                select(BusinessTask)
                .where(BusinessTask.id.in_(unique_ids))
                .order_by(BusinessTask.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        if missing := sorted(set(unique_ids) - {task.id for task in tasks}):
            raise LookupError(f"任务不存在：{missing}")
        if blocked := [task for task in tasks if task.archived_at is None]:
            raise OperationRefused(
                await self.describe_refused_tasks(
                    blocked,
                    reason="只有已归档的任务可以永久删除",
                    next_step="请先完成或取消这些任务后归档，再永久删除",
                )
            )
        return list(
            await self._session.scalars(
                select(TaskAttachment.private_file_id).where(
                    TaskAttachment.task_id.in_(unique_ids)
                )
            )
        )

    async def purge_selected(
        self,
        task_ids: list[int],
        actor_employee_id: int,
    ) -> int:
        """在当前事务内整批永久删除勾选的已归档任务，返回删除数量。

        仓储自己再做一次锁定复核，不依赖调用方或路由已经预检过：同一事务内重复
        加锁不会阻塞。DELETE 仍带归档条件并用 RETURNING 取实际删除的集合，与
        所选集合不一致就抛错，由外层回滚整批，绝不把删了一部分当作成功。墓碑与
        审计只按最终删除集合记录，和删除、照片清理登记同事务提交。
        """
        await self.require_purgeable(task_ids)
        unique_ids = sorted(set(task_ids))
        rows = (
            await self._session.execute(
                delete(BusinessTask)
                .where(
                    BusinessTask.id.in_(unique_ids),
                    BusinessTask.archived_at.is_not(None),
                )
                .returning(BusinessTask.id, BusinessTask.dedupe_key)
                .execution_options(synchronize_session="fetch")
            )
        ).all()
        deleted_ids = sorted(row.id for row in rows)
        if deleted_ids != unique_ids:
            raise OperationRefused("所选任务状态已变化，本批未删除，请刷新后重试")
        await self.mark_purged_many(
            [row.dedupe_key for row in rows],
            now=datetime.now(UTC),
        )
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_purged",
                target_type="business_task",
                target_id="selection",
                details={"count": len(deleted_ids), "task_ids": deleted_ids},
            )
        )
        await self._session.flush()
        return len(deleted_ids)

    async def purge_task(self, task_id: int, actor_employee_id: int) -> None:
        """永久删除一条已归档任务；附件行由外键级联删除。

        只接受已归档任务：归档是删除的前置门槛，不提供从列表直接删除的路径。
        状态在这里重新读取校验，不信任调用方传入的判断。
        审计记录不删——审计本就应当比它描述的实体活得久。
        """
        task = await self._session.scalar(
            select(BusinessTask)
            .where(BusinessTask.id == task_id)
            .with_for_update()
        )
        if task is None:
            raise LookupError("任务不存在")
        if task.archived_at is None:
            raise OperationRefused("只有已归档的任务可以彻底删除，请先移入归档")
        attachment_count = len(await self.attachment_file_ids(task_id))
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_purged",
                target_type="business_task",
                target_id=str(task_id),
                details={
                    "status": task.status.value,
                    "archived_at": task.archived_at.isoformat(),
                    "attachments": attachment_count,
                },
            )
        )
        await self.mark_purged_many([task.dedupe_key], now=datetime.now(UTC))
        await self._session.delete(task)
        await self._session.flush()

    async def find_check_in_orders(
        self,
        property_id: int,
        local_date: date,
    ) -> list[int]:
        """返回该房间当日入住且未取消的订单编号。

        周转保洁任务绑定的是退房订单；房间就绪后要发凭证的是当天入住的那位客人，
        必须另行选订单，不能沿用任务自带的来源。
        """
        rows = await self._session.scalars(
            select(StayOrder.id).where(
                StayOrder.property_id == property_id,
                StayOrder.check_in_date == local_date,
                func.lower(func.trim(StayOrder.status)).not_in(
                    ("cancelled", "canceled", "declined", "expired", "deleted")
                ),
            )
        )
        return list(rows)

    async def create_credential_failure_review(
        self,
        *,
        delivery_id: int,
        reason: str,
    ) -> BusinessTask:
        """凭证投递失败或结果未知时，幂等创建一条人工处理任务。

        自动流程已经停下，必须留下有人能接手的待办；只记投递编号与原因码，
        不含密码、二维码或客户身份。
        """
        dedupe_key = f"credential-failure:{delivery_id}"
        existing = await self._session.scalar(
            select(BusinessTask).where(BusinessTask.dedupe_key == dedupe_key)
        )
        if existing is not None:
            return existing
        task = BusinessTask(
            dedupe_key=dedupe_key,
            task_type=BusinessTaskType.MANUAL_CONTACT,
            status=BusinessTaskStatus.PENDING_CONFIRMATION,
            origin_kind=BusinessTaskOrigin.UNKNOWN,
            description=f"入住凭证投递 #{delivery_id} 需要人工处理：{reason[:64]}",
        )
        self._session.add(task)
        await self._session.flush()
        return task

    async def create_credential_review(
        self,
        *,
        property_id: int,
        local_date: date,
        order_ids: list[int],
    ) -> BusinessTask:
        """当日入住订单不唯一时，幂等创建一条凭证人工复核任务。

        不猜选订单：把门锁密码发错人的代价远高于晚一点发。任务只记房间、日期和
        候选编号，不含客户身份或凭证内容。
        """
        dedupe_key = f"credential-review:{property_id}:{local_date.isoformat()}"
        existing = await self._session.scalar(
            select(BusinessTask).where(BusinessTask.dedupe_key == dedupe_key)
        )
        if existing is not None:
            return existing
        candidates = "、".join(str(value) for value in sorted(order_ids))
        task = BusinessTask(
            dedupe_key=dedupe_key,
            task_type=BusinessTaskType.MANUAL_CONTACT,
            status=BusinessTaskStatus.PENDING_CONFIRMATION,
            origin_kind=BusinessTaskOrigin.UNKNOWN,
            property_id=property_id,
            service_date=local_date,
            description=f"当日入住订单不唯一，需人工确认凭证发给哪一笔：{candidates}",
        )
        self._session.add(task)
        await self._session.flush()
        return task

    async def _purged_mark(self, dedupe_key: str) -> PurgedTaskMark | None:
        """返回仍在保留期内的删除墓碑；过期墓碑视为不存在并顺手清掉。

        清理过期墓碑用带到期条件的 DELETE，而不是先读对象再无条件删除：另一
        事务可能刚把同一键刷新为新的删除时间，旧读数会把这块有效墓碑误删，导致
        刚删除的任务被同步造回来。删完再以最新行版本读取仍存在的墓碑。
        """
        cutoff = datetime.now(UTC) - timedelta(days=PURGED_MARK_RETENTION_DAYS)
        # 过期即失效：墓碑只防止「刚删完又被同步造回来」，不永久封禁某个房间的
        # 某一天。严格小于 cutoff 才算过期，与原有边界一致。
        await self._session.execute(
            delete(PurgedTaskMark)
            .where(
                PurgedTaskMark.dedupe_key == dedupe_key,
                PurgedTaskMark.purged_at < cutoff,
            )
            .execution_options(synchronize_session="fetch")
        )
        return cast(
            PurgedTaskMark | None,
            await self._session.scalar(
                select(PurgedTaskMark)
                .where(PurgedTaskMark.dedupe_key == dedupe_key)
                .execution_options(populate_existing=True)
            ),
        )

    async def mark_purged_many(
        self,
        dedupe_keys: Iterable[str | None],
        *,
        now: datetime,
    ) -> None:
        """为一批已删除的系统任务写入或刷新删除墓碑，与删除同事务提交。

        单条删除、人工批量删除和自动归档清理三处共用这一个入口。墓碑记的是
        BusinessTask 原有的业务去重键，不是照片清理 job 的摘要键；人工任务没有
        去重键，不留墓碑。`now` 必须是实际删除发生的时间：自动清理若误用
        180 天前的 archived_at，墓碑一写入就已过期。

        同键已存在时用数据库原生 upsert 刷新，且只前移不后退；唯一键冲突不靠
        外层 rollback 兜底，写入失败就让整个删除事务失败，不会删了却漏记。
        """
        keys = sorted({key for key in dedupe_keys if key})
        if not keys:
            return
        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            insert_factory: Any = postgresql_insert
        elif dialect == "sqlite":
            insert_factory = sqlite_insert
        else:
            raise RuntimeError(f"删除墓碑不支持的数据库方言：{dialect}")
        statement = insert_factory(PurgedTaskMark).values(
            [{"dedupe_key": key, "purged_at": now} for key in keys]
        )
        statement = statement.on_conflict_do_update(
            index_elements=[PurgedTaskMark.dedupe_key],
            set_={
                "purged_at": case(
                    (
                        statement.excluded.purged_at > PurgedTaskMark.purged_at,
                        statement.excluded.purged_at,
                    ),
                    else_=PurgedTaskMark.purged_at,
                )
            },
        )
        await self._session.execute(statement)

    async def archive_selected(
        self,
        task_ids: list[int],
        actor_employee_id: int,
    ) -> int:
        """按显式勾选的编号归档，返回归档数量。

        勾选里混入开放态任务时拒绝整批而不是静默跳过：用户以为都归档了、
        实际漏了几条，比直接报错更难发现。
        """
        if not task_ids:
            raise OperationRefused("请先勾选要归档的任务")
        unique_ids = sorted(set(task_ids))
        tasks = list(
            await self._session.scalars(
                select(BusinessTask)
                .where(BusinessTask.id.in_(unique_ids))
                .with_for_update()
            )
        )
        found = {task.id for task in tasks}
        if missing := sorted(set(unique_ids) - found):
            raise LookupError(f"任务不存在：{missing}")
        if blocked := [
            task
            for task in tasks
            if task.status not in ARCHIVABLE_TASK_STATUSES
        ]:
            raise OperationRefused(
                await self.describe_refused_tasks(
                    blocked,
                    reason="只有已完成、已取消或已失效的任务可以归档",
                    next_step="请取消勾选仍在处理中的任务后重试",
                )
            )
        now = datetime.now(UTC)
        archived = 0
        for task in tasks:
            if task.archived_at is not None:
                continue
            task.archived_at = now
            task.archived_by_employee_id = actor_employee_id
            archived += 1
        if archived:
            self._session.add(
                AuditLog(
                    actor_employee_id=actor_employee_id,
                    action="business_task_archived",
                    target_type="business_task",
                    target_id="selection",
                    details={"count": archived, "task_ids": unique_ids},
                )
            )
        await self._session.flush()
        return archived

    async def archive_matching(
        self,
        actor_employee_id: int,
        *,
        status: BusinessTaskStatus | None = None,
        task_type: BusinessTaskType | None = None,
        service_date: date | None = None,
        property_id: int | None = None,
        assigned_employee_id: int | None = None,
    ) -> int:
        """按当前筛选条件批量归档终态任务，返回归档数量。

        筛选条件即选择范围：394 条失效任务逐条点击不现实，而为此新建一套
        多选提交系统又过重，列表页既有的筛选器本身就是最自然的选择方式。
        """
        conditions: list[Any] = [
            BusinessTask.archived_at.is_(None),
            BusinessTask.status.in_(ARCHIVABLE_TASK_STATUSES),
        ]
        if status is not None:
            conditions.append(BusinessTask.status == status)
        for value, column in (
            (task_type, BusinessTask.task_type),
            (service_date, BusinessTask.service_date),
            (property_id, BusinessTask.property_id),
            (assigned_employee_id, BusinessTask.assigned_employee_id),
        ):
            if value is not None:
                conditions.append(column == value)
        now = datetime.now(UTC)
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                update(BusinessTask)
                .where(*conditions)
                .values(archived_at=now, archived_by_employee_id=actor_employee_id)
            ),
        )
        archived = int(result.rowcount or 0)
        if archived:
            # 批量只记一条含数量与条件的汇总，不为每条任务各写一条审计。
            self._session.add(
                AuditLog(
                    actor_employee_id=actor_employee_id,
                    action="business_task_archived",
                    target_type="business_task",
                    target_id="bulk",
                    details={
                        "count": archived,
                        "status": status.value if status else None,
                        "task_type": task_type.value if task_type else None,
                        "property_id": property_id,
                    },
                )
            )
        await self._session.flush()
        return archived

    async def set_room_status(
        self,
        property_id: int,
        status: RoomOperationalStatus,
        actor_employee_id: int,
    ) -> RoomOperationalState:
        """锁定房源与房态后更新状态和版本，并写入安全审计。"""
        property_profile = await self._session.scalar(
            select(PropertyProfile)
            .where(PropertyProfile.id == property_id)
            .with_for_update()
        )
        if property_profile is None:
            raise LookupError("房间不存在")
        state = await self._session.scalar(
            select(RoomOperationalState)
            .where(RoomOperationalState.property_id == property_id)
            .with_for_update()
        )
        previous = (
            state.status
            if state is not None
            else RoomOperationalStatus.NOT_STARTED
        )
        if (
            status is RoomOperationalStatus.READY
            and previous
            in {
                RoomOperationalStatus.OCCUPIED,
                RoomOperationalStatus.MAINTENANCE,
            }
        ):
            label = (
                "已入住"
                if previous is RoomOperationalStatus.OCCUPIED
                else "维修中"
            )
            raise ValueError(f"{label}房间不能直接标记为可入住")
        if state is not None and previous is status:
            return state
        if state is None:
            state = RoomOperationalState(
                property_id=property_id,
                status=status,
                changed_by=actor_employee_id,
                version=1,
            )
            self._session.add(state)
        else:
            state.status = status
            state.changed_by = actor_employee_id
            state.version += 1
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="room_operational_status_changed",
                target_type="room_operational_state",
                target_id=str(property_id),
                details={
                    "from_status": previous.value,
                    "to_status": status.value,
                    "version": state.version,
                },
            )
        )
        await self._session.flush()
        return state

    async def record_manual_override(
        self,
        *,
        property_id: int,
        actor_employee_id: int,
        status: RoomOperationalStatus,
    ) -> None:
        """记录一次未经清单与照片证据的人工房态覆盖。

        set_room_status 自带的审计只说明房态从什么变成什么，不区分来源。
        向客人发放门锁密码要求房态为 READY，因此必须能分辨这个 READY 是
        走完证据流程得到的，还是管理员直接设定的。
        """
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="room_status_manual_override",
                target_type="room_operational_state",
                target_id=str(property_id),
                details={
                    "to_status": status.value,
                    "evidence_required": False,
                },
            )
        )
        await self._session.flush()

    async def require_room_state_for_update(
        self,
        property_id: int,
    ) -> RoomOperationalState:
        """锁定并返回已有房态，供受控状态转换复核。"""
        state = await self._session.scalar(
            select(RoomOperationalState)
            .where(RoomOperationalState.property_id == property_id)
            .with_for_update()
        )
        if state is None:
            raise LookupError("房间运营状态不存在")
        return state

    async def get_room_state(
        self,
        property_id: int,
    ) -> RoomOperationalState | None:
        """读取房间当前运营状态，不加载其他房源资料。"""
        return await self._session.get(RoomOperationalState, property_id)

    @staticmethod
    def _require_evidence_status(task: BusinessTask) -> None:
        """拒绝尚未分派或已经关闭的任务继续写入现场证据。"""
        if task.status not in {
            BusinessTaskStatus.ASSIGNED,
            BusinessTaskStatus.IN_PROGRESS,
            BusinessTaskStatus.PENDING_INSPECTION,
        }:
            raise ValueError("当前任务状态不能提交现场证据")

    async def create_pending_confirmation(
        self,
        *,
        customer_id: int,
        source_message_id: str,
        task_type: BusinessTaskType,
        description: str,
        property_id: int | None = None,
        service_date: date | None = None,
    ) -> BusinessTask:
        """按来源消息幂等保存一条 AI 待确认建议。"""
        lookup = select(BusinessTask).where(
            BusinessTask.source_message_id == source_message_id
        )
        existing = await self._session.scalar(lookup)
        if existing is not None:
            return existing
        task = BusinessTask(
            source_message_id=source_message_id,
            task_type=task_type,
            status=BusinessTaskStatus.PENDING_CONFIRMATION,
            origin_kind=BusinessTaskOrigin.AI_SUGGESTION,
            customer_id=customer_id,
            property_id=property_id,
            service_date=service_date,
            description=description,
            expires_at=(
                local_service_window_expires_at(service_date)
                if service_date is not None
                and task_type
                in {
                    BusinessTaskType.EARLY_CHECK_IN,
                    BusinessTaskType.LATE_CHECK_OUT,
                }
                else None
            ),
        )
        task, created = await self._add_business_task_once(task, lookup)
        if not created:
            return task
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="ai_task_suggested",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "customer_id": customer_id,
                    "task_type": task_type.value,
                },
            )
        )
        await self._session.flush()
        return task

    async def require_for_update(self, task_id: int) -> BusinessTask:
        """锁定并返回一条业务任务。"""
        task = await self._session.scalar(
            select(BusinessTask)
            .where(BusinessTask.id == task_id)
            .with_for_update()
        )
        if task is None:
            raise LookupError("业务任务不存在")
        return task

    async def save_status(
        self,
        task: BusinessTask,
        target: BusinessTaskStatus,
        actor_employee_id: int | None,
    ) -> BusinessTask:
        """保存任务状态并写入不含描述正文的安全审计。"""
        previous = task.status
        task.status = target
        if target in {
            BusinessTaskStatus.COMPLETED,
            BusinessTaskStatus.CANCELLED,
        }:
            # 人工完成或取消也写入统一关闭元数据，便于审计区分系统失效。
            task.closed_at = datetime.now(UTC)
            task.closure_source = TaskClosureSource.EMPLOYEE
            task.closed_by_employee_id = actor_employee_id
        self._session.add(
            AuditLog(
                actor_employee_id=actor_employee_id,
                action="business_task_status_changed",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "from_status": previous.value,
                    "to_status": target.value,
                    "task_type": task.task_type.value,
                },
            )
        )
        await self._session.flush()
        return task

    async def list_lifecycle_candidates(
        self,
        *,
        now: datetime,
        limit: int,
        order_id: int | None = None,
    ) -> tuple[TaskLifecycleCandidate, ...]:
        """批量读取任务治理需要的最小投影，不读取任务描述。"""
        reminder_key = literal("lifecycle-manual:") + sa_cast(
            LifecycleReminder.id,
            String(),
        )
        attachment_exists = exists(
            select(TaskAttachment.id).where(TaskAttachment.task_id == BusinessTask.id)
        )
        local_today = now.astimezone(WUHAN_TIMEZONE).date()
        cancelled_order = and_(
            func.lower(func.trim(StayOrder.status)).in_(
                ("cancelled", "canceled", "declined", "expired", "deleted")
            ),
            BusinessTask.task_type.in_(
                (
                    BusinessTaskType.CLEANING,
                    BusinessTaskType.MANUAL_CONTACT,
                    BusinessTaskType.EARLY_CHECK_IN,
                    BusinessTaskType.LATE_CHECK_OUT,
                )
            ),
        )
        expired_window = or_(
            BusinessTask.expires_at <= now,
            and_(
                BusinessTask.task_type == BusinessTaskType.MANUAL_CONTACT,
                LifecycleReminder.scheduled_at <= now,
            ),
            and_(
                BusinessTask.task_type.in_(
                    (
                        BusinessTaskType.EARLY_CHECK_IN,
                        BusinessTaskType.LATE_CHECK_OUT,
                    )
                ),
                BusinessTask.service_date < local_today,
            ),
        )
        # 订单改期或换房后，为旧退房日建的周转任务已经没有对应的现实，但它既没被
        # 取消也没过窗口期，因此原先根本进不了候选。这里按「任务的房间或服务日期
        # 与来源订单当前值不一致」把它收进来，是否真的作废仍由 _reason 判断。
        superseded_turnover = and_(
            BusinessTask.origin_kind == BusinessTaskOrigin.TURNOVER,
            StayOrder.id.is_not(None),
            or_(
                BusinessTask.service_date != StayOrder.check_out_date,
                BusinessTask.property_id != StayOrder.property_id,
            ),
        )
        statement = (
            select(
                BusinessTask.id,
                BusinessTask.order_id,
                BusinessTask.task_type,
                BusinessTask.status,
                BusinessTask.origin_kind,
                StayOrder.status,
                BusinessTask.service_date,
                BusinessTask.assigned_employee_id,
                BusinessTask.checklist,
                attachment_exists.label("has_attachments"),
                LifecycleReminder.reminder_type,
                LifecycleReminder.scheduled_at,
                BusinessTask.expires_at,
                BusinessTask.property_id,
                StayOrder.property_id,
                StayOrder.check_out_date,
            )
            .outerjoin(StayOrder, StayOrder.id == BusinessTask.order_id)
            .outerjoin(
                LifecycleReminder,
                BusinessTask.dedupe_key == reminder_key,
            )
            .where(
                BusinessTask.status.in_(
                    (
                        BusinessTaskStatus.PENDING_CONFIRMATION,
                        BusinessTaskStatus.PENDING_ASSIGNMENT,
                    )
                ),
                or_(cancelled_order, expired_window, superseded_turnover),
            )
            .order_by(BusinessTask.updated_at, BusinessTask.id)
            .limit(limit)
        )
        if order_id is not None:
            statement = statement.where(BusinessTask.order_id == order_id)
        rows = await self._session.execute(statement)
        return tuple(
            TaskLifecycleCandidate(
                task_id=task_id,
                order_id=selected_order_id,
                task_type=task_type,
                status=status,
                origin_kind=origin_kind,
                order_status=order_status,
                service_date=service_date,
                assigned_employee_id=assigned_employee_id,
                has_checklist=bool(checklist),
                has_attachments=bool(has_attachments),
                reminder_type=reminder_type,
                reminder_scheduled_at=reminder_scheduled_at,
                expires_at=expires_at,
                property_id=property_id,
                order_property_id=order_property_id,
                order_check_out_date=order_check_out_date,
            )
            for (
                task_id,
                selected_order_id,
                task_type,
                status,
                origin_kind,
                order_status,
                service_date,
                assigned_employee_id,
                checklist,
                has_attachments,
                reminder_type,
                reminder_scheduled_at,
                expires_at,
                property_id,
                order_property_id,
                order_check_out_date,
            ) in rows
        )

    async def expire_if_safe(
        self,
        task_id: int,
        *,
        reason: TaskClosureReason,
        now: datetime,
    ) -> bool:
        """锁定后再次校验执行证据，再把任务写入失效终态。"""
        task = await self._session.scalar(
            select(BusinessTask)
            .where(BusinessTask.id == task_id)
            .with_for_update()
        )
        if task is None or task.status not in {
            BusinessTaskStatus.PENDING_CONFIRMATION,
            BusinessTaskStatus.PENDING_ASSIGNMENT,
        }:
            return False
        if task.assigned_employee_id is not None or bool(task.checklist):
            return False
        if await self._session.scalar(
            select(exists().where(TaskAttachment.task_id == task.id))
        ):
            return False
        if reason is TaskClosureReason.ORDER_CANCELLED:
            order_status = await self._session.scalar(
                select(StayOrder.status).where(StayOrder.id == task.order_id)
            )
            if not is_excluded_stay_status(order_status):
                return False
        if reason is TaskClosureReason.SUPERSEDED:
            # 扫描后订单可能已经改回原计划，此时旧扫描结果不得再关闭恢复的任务。
            order = await self._session.get(StayOrder, task.order_id, populate_existing=True)
            if order is None or (
                order.property_id == task.property_id and order.check_out_date == task.service_date
            ):
                return False
        if reason is TaskClosureReason.WINDOW_EXPIRED:
            deadline = task.expires_at
            if deadline is None and task.task_type is BusinessTaskType.MANUAL_CONTACT:
                reminder = await self._session.scalar(
                    select(LifecycleReminder).where(
                        literal("lifecycle-manual:")
                        + sa_cast(LifecycleReminder.id, String())
                        == task.dedupe_key
                    )
                )
                if reminder is not None:
                    deadline = manual_contact_expires_at(
                        reminder.reminder_type,
                        reminder.scheduled_at,
                    )
            if (
                deadline is None
                and task.task_type
                in {
                    BusinessTaskType.EARLY_CHECK_IN,
                    BusinessTaskType.LATE_CHECK_OUT,
                }
                and task.service_date is not None
            ):
                deadline = local_service_window_expires_at(task.service_date)
            if deadline is None:
                return False
            aware_deadline = (
                deadline.replace(tzinfo=UTC)
                if deadline.tzinfo is None
                else deadline
            )
            if now < aware_deadline:
                return False
        previous = task.status
        task.status = BusinessTaskStatus.EXPIRED
        task.closed_at = now
        task.closure_reason_code = reason
        task.closure_source = TaskClosureSource.SYSTEM
        task.closed_by_employee_id = None
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="business_task_expired",
                target_type="business_task",
                target_id=str(task.id),
                details={
                    "from_status": previous.value,
                    "reason": reason.value,
                    "task_type": task.task_type.value,
                },
            )
        )
        await self._session.flush()
        return True

    def _idle_human_query(self, now: datetime) -> Select[tuple[int]]:
        """先过滤最新接管风险与员工空闲时间，再限批，避免高风险会话占满批次。"""
        latest_handoff = (
            select(AuditLog.id).where(
                AuditLog.action == "conversation_handoff",
                AuditLog.target_type == "conversation",
                AuditLog.target_id == sa_cast(Conversation.id, String),
            ).order_by(AuditLog.id.desc()).limit(1).correlate(Conversation).scalar_subquery()
        )
        cutoff = now - timedelta(minutes=IDLE_RELEASE_MINUTES)
        reason = AuditLog.details["reason"].as_string()
        return select(Conversation.id).join(AuditLog, AuditLog.id == latest_handoff).where(
            Conversation.mode == ConversationMode.HUMAN_ACTIVE,
            AuditLog.created_at <= cutoff, reason.is_not(None),
            ~reason.in_(["refund", "complaint", "agitated"]),
            ~reason.startswith("emergency:"), ~reason.startswith("complaint:"),
            ~exists(select(Message.id).where(
                Message.conversation_id == Conversation.id,
                Message.origin == MessageOrigin.SERVICER, Message.sent_at > cutoff,
            )),
        )

    async def list_idle_human_conversations(
        self, *, now: datetime, limit: int
    ) -> tuple[int, ...]:
        """沿用巡检批量上限读取已经空闲满 IDLE_RELEASE_MINUTES 分钟的低风险会话。"""
        return tuple((await self._session.scalars(
            self._idle_human_query(now).order_by(Conversation.id).limit(limit)
        )).all())

    async def release_conversation(
        self, conversation_id: int, *, now: datetime,
        actor_employee_id: int | None = None, customer_id: int | None = None,
        automatic: bool = False, reason: str | None = None,
    ) -> bool:
        """与入站共用会话行锁，锁内复核最新接管和员工活动后交还并审计。

        管家已接入企业微信原生会话时，同事务登记一次「结束原生会话」任务：
        自动交还、后台按钮、卡片按钮都经过这里，客人都能收到结束语，机器人也
        才能重新发出消息（人工接待状态下 send_msg 会被拒）。`reason` 为空时
        按原口径写 auto_idle_Xm 或 employee。
        """
        conversation = await self._session.scalar(
            select(Conversation).where(Conversation.id == conversation_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if (conversation is None or conversation.mode != ConversationMode.HUMAN_ACTIVE
                or (customer_id is not None and conversation.customer_id != customer_id)):
            return False
        if automatic and await self._session.scalar(
            self._idle_human_query(now).where(Conversation.id == conversation_id)
        ) is None:
            return False
        handoff = await self._latest_handoff(conversation_id)
        handoff_id = handoff.id if handoff is not None else None
        conversation.mode = ConversationMode.BOT_ACTIVE
        default_reason = f"auto_idle_{IDLE_RELEASE_MINUTES}m" if automatic else "employee"
        self._session.add(AuditLog(
            actor_employee_id=actor_employee_id,
            action="conversation_release", target_type="conversation",
            target_id=str(conversation_id), created_at=now,
            details={"reason": reason or default_reason,
                     "handoff_id": handoff_id, "customer_id": conversation.customer_id},
        ))
        end_key = f"kf-end:{handoff.id}" if handoff is not None else ""
        if handoff is not None and _accepted_by(handoff.details) and await self._session.scalar(
            select(Job.id).where(Job.dedupe_key == end_key)
        ) is None:
            # 按接管编号去重：同一次接入只结束一次；任务里再按真实会话状态复核。
            self._session.add(Job(
                job_type=KF_SESSION_END_JOB_TYPE, dedupe_key=end_key,
                # 带上对应的接管编号：任务延迟或重试期间若有新的接入，执行时据此跳过。
                payload={"conversation_id": conversation_id, "handoff_id": handoff.id},
                status=JobStatus.PENDING, attempts=0, available_at=now,
            ))
        await self._session.flush()
        return True

    async def _latest_handoff(self, conversation_id: int) -> AuditLog | None:
        """本会话最近一次接管审计（含管家接入时补记的那条）。"""
        return cast(AuditLog | None, await self._session.scalar(
            select(AuditLog).where(
                AuditLog.action == "conversation_handoff",
                AuditLog.target_type == "conversation",
                AuditLog.target_id == str(conversation_id),
            ).order_by(AuditLog.id.desc()).limit(1)
        ))

    async def latest_handoff_id(self, conversation_id: int) -> int | None:
        """本会话最近一次接管审计的编号；没有接管时为空。"""
        handoff = await self._latest_handoff(conversation_id)
        return handoff.id if handoff is not None else None

    async def native_session_active(self, conversation_id: int) -> bool:
        """管家是否已点「接入人工」、会话正由企业微信原生人工接待。

        判据：会话处于人工模式，且最近一次接管审计带 accepted_by。此时平台拒绝
        机器人发消息，入站消息只记录、不回复，排队中的回复也要跳过。
        """
        mode = await self._session.scalar(
            select(Conversation.mode).where(Conversation.id == conversation_id)
        )
        return mode == ConversationMode.HUMAN_ACTIVE and await self.handoff_accepted(
            conversation_id
        )

    async def accepted_at(self, conversation_id: int) -> datetime | None:
        """最近一次接管若已由管家接入，返回接入时间；否则为空。"""
        handoff = await self._latest_handoff(conversation_id)
        if handoff is None or not _accepted_by(handoff.details):
            return None
        created = handoff.created_at
        return created.replace(tzinfo=UTC) if created.tzinfo is None else created

    async def handoff_accepted(self, conversation_id: int) -> bool:
        """最近一次接管是否已有管家点过「接入人工」（不看当前模式）。"""
        handoff = await self._latest_handoff(conversation_id)
        return handoff is not None and bool(_accepted_by(handoff.details))

    async def accept_handoff(
        self, conversation_id: int, *, servicer_userid: str, now: datetime,
        reason: str | None = None,
    ) -> None:
        """记录管家已接入原生会话：会话锁内切到人工模式，补记一条带 accepted_by 的接管。

        原因沿用上一次接管（没有时记 servicer_accept）：客诉、紧急情况接入后仍不参与
        自动交还；审计时间同时重置空闲计时，接入后 5 分钟内没人说话才会自动交还。
        `reason` 指定时覆盖沿用的原因（机器人模式下管家直接发言记 servicer_reply）。
        """
        conversation = await self._session.scalar(
            select(Conversation).where(Conversation.id == conversation_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if conversation is None:
            return
        previous = await self._latest_handoff(conversation_id)
        previous_reason = (
            previous.details.get("reason") if conversation.mode is ConversationMode.HUMAN_ACTIVE
            and previous is not None
            and isinstance(previous.details, dict) else None
        )
        conversation.mode = ConversationMode.HUMAN_ACTIVE
        self._session.add(AuditLog(
            actor_employee_id=None, action="conversation_handoff",
            target_type="conversation", target_id=str(conversation_id), created_at=now,
            details={"customer_id": conversation.customer_id,
                     "reason": str(reason or previous_reason or "servicer_accept")[:64],
                     "accepted_by": servicer_userid[:64]},
        ))
        await self._session.flush()

    async def latest_handoff_reason(self, conversation_id: int) -> str | None:
        """交还事件截断前一个人工周期的保护原因。"""
        event = await self._session.scalar(
            select(AuditLog)
            .where(
                AuditLog.action.in_(("conversation_handoff", "conversation_release")),
                AuditLog.target_type == "conversation",
                AuditLog.target_id == str(conversation_id),
            )
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
        if event is None or event.action == "conversation_release":
            return None
        reason = event.details.get("reason") if isinstance(event.details, dict) else None
        return str(reason) if reason else None

    async def last_handoff_reason(self, conversation_id: int) -> str | None:
        """读取最近一次接管记录的原因（不因交还截断），供自动交还后通知引用。"""
        handoff = await self._latest_handoff(conversation_id)
        reason = (
            handoff.details.get("reason")
            if handoff is not None and isinstance(handoff.details, dict)
            else None
        )
        return str(reason) if reason else None

    async def record_handoff(
        self,
        *,
        conversation_id: int,
        customer_id: int | None,
        reason: str,
    ) -> None:
        """记录不含聊天正文和外部身份的人工接管审计。"""
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="conversation_handoff",
                target_type="conversation",
                target_id=str(conversation_id),
                details={
                    "customer_id": customer_id,
                    "reason": reason[:64],
                },
            )
        )
        await self._session.flush()

    async def stay_welcome_sent(self, conversation_id: int, order_id: int) -> bool:
        """本会话是否已为这张订单发过欢迎入住消息（Spec F1/D2，每张订单只发一次）。"""
        return await self._session.scalar(
            select(AuditLog.id).where(
                AuditLog.action == "stay_welcome_sent",
                AuditLog.target_type == "conversation",
                AuditLog.target_id == str(conversation_id),
                AuditLog.details["order_id"].as_integer() == order_id,
            ).limit(1)
        ) is not None

    async def record_stay_welcome(
        self, *, conversation_id: int, customer_id: int | None, order_id: int
    ) -> None:
        """记录欢迎入住消息已随回复入队；只存内部编号，不存正文。"""
        self._session.add(
            AuditLog(
                actor_employee_id=None,
                action="stay_welcome_sent",
                target_type="conversation",
                target_id=str(conversation_id),
                details={"customer_id": customer_id, "order_id": order_id},
            )
        )
        await self._session.flush()

    async def get_property_card(self, property_id: int) -> PropertyCard | None:
        """读取欢迎消息要用的房源卡片（后台房源页的现有字段）。"""
        room = await self._session.get(PropertyProfile, property_id)
        if room is None:
            return None
        return PropertyCard(
            property_id=room.id,
            title=room.title,
            room_type=room.room_type,
            district=room.district,
            address_hint=room.address_hint,
            parking_instructions=room.parking_instructions,
        )

    async def knowledge_image_file_ids(self, entry_ids: Iterable[int]) -> list[str]:
        """按条目给定顺序、条目内配图顺序返回启用条目的配图文件名（Spec G2）。"""
        ordered = list(dict.fromkeys(entry_ids))
        if not ordered:
            return []
        rows = (
            await self._session.execute(
                select(KnowledgeImage.knowledge_entry_id, KnowledgeImage.file_id)
                .join(KnowledgeEntry, KnowledgeEntry.id == KnowledgeImage.knowledge_entry_id)
                .where(
                    KnowledgeImage.knowledge_entry_id.in_(ordered),
                    # 回复生成到出站之间条目可能被停用，停用后不再附图。
                    KnowledgeEntry.is_enabled.is_(True),
                )
                .order_by(KnowledgeImage.sort_order, KnowledgeImage.id)
            )
        ).all()
        by_entry: dict[int, list[str]] = {}
        for entry_id, file_id in rows:
            by_entry.setdefault(int(entry_id), []).append(str(file_id))
        return [file_id for entry_id in ordered for file_id in by_entry.get(entry_id, [])]

    async def welcome_image_file_id(self, property_id: int) -> str | None:
        """读取房源欢迎图片（Spec G3）；未设置时为空。"""
        return cast(
            str | None,
            await self._session.scalar(
                select(PropertyProfile.welcome_image_file_id).where(
                    PropertyProfile.id == property_id
                )
            ),
        )

    async def record_hostex_event(
        self,
        *,
        event_key: str,
        event_type: str,
        reservation_code: str | None,
        payload: dict[str, Any],
    ) -> bool:
        """同一事务保存首次事件和唯一后台任务。"""
        existing = await self._session.scalar(
            select(HostexWebhookEvent).where(
                HostexWebhookEvent.event_key == event_key
            )
        )
        if existing is not None:
            return False
        event = HostexWebhookEvent(
            event_key=event_key,
            event_type=event_type,
            reservation_code=reservation_code,
            payload=payload,
        )
        # 事件与 job 尚未加入 session，先让外层 pending 约束错误直接暴露。
        await self._session.flush()
        try:
            async with self._session.begin_nested():
                self._session.add(event)
                self._session.add(
                    Job(
                        job_type="hostex_event",
                        dedupe_key=f"hostex-event:{event_key}",
                        payload={"event_key": event_key},
                        available_at=datetime.now(UTC),
                    )
                )
                await self._session.flush()
        except IntegrityError:
            # 另一 worker 已写入同一事件时，保存点回滚并按幂等语义返回 False。
            return False
        return True

    async def require_pending_event(self, event_key: str) -> HostexWebhookEvent:
        """锁定并返回待处理事件。"""
        event = await self._session.scalar(
            select(HostexWebhookEvent)
            .where(
                HostexWebhookEvent.event_key == event_key,
                HostexWebhookEvent.status == "pending",
            )
            .with_for_update()
        )
        if event is None:
            raise LookupError("百居易事件不存在或已经处理")
        return event

    async def sync_property_titles(self, properties: list[Any]) -> int:
        """按百居易房源覆盖本地房名；本地缺的房源补建（Spec F4）。

        用户决定房名一律以百居易为准，员工在后台改过的也覆盖。标题为空的跳过，
        不会把已有房名清空。返回新建或改名的条数。
        """
        changed = 0
        for item in properties:
            title = str(getattr(item, "title", "") or "").strip()[:128]
            property_id = getattr(item, "id", None)
            if not title or not isinstance(property_id, int):
                continue
            room = await self._session.get(PropertyProfile, property_id)
            if room is None:
                self._session.add(PropertyProfile(id=property_id, title=title))
                changed += 1
            elif room.title != title:
                room.title = title
                changed += 1
        await self._session.flush()
        return changed

    async def pause_conflicting_reminders(self, reservation_code: str) -> None:
        """与订单更新采用相同的加锁顺序，仅撤销冲突订单的待发计划，保留住宿原值。"""
        order_id = await self._session.scalar(
            select(StayOrder.id).where(
                StayOrder.hostex_reservation_code == reservation_code
            ).with_for_update()
        )
        if order_id is not None:
            await SQLAlchemyLifecycleReminderRepository(self._session).cancel_obsolete_for_order(
                order_id, [], reason="stay_identity_conflict"
            )

    async def upsert_reservation(self, reservation: Reservation) -> StayOrder:
        """先核实住宿身份，再按订单编号更新房间、客户和住宿事实。"""
        # 不同批次或单笔事件也可能只返回另一间住宿。任何写入前先检验原记录，
        # 防止把已有任务和提醒悄悄移交给另一个住宿编号。
        order = await self._session.scalar(
            select(StayOrder).where(
                StayOrder.hostex_reservation_code == reservation.reservation_code
            ).with_for_update().execution_options(populate_existing=True)
        )
        if order is not None and order.stay_code != reservation.stay_code:
            raise StayIdentityConflict("订单的住宿编号与已有记录不一致")
        property_profile = await self._session.get(
            PropertyProfile,
            reservation.property_id,
        )
        if property_profile is None:
            property_profile = PropertyProfile(
                id=reservation.property_id,
                title=f"百居易房间 {reservation.property_id}",
            )
            self._session.add(property_profile)

        identity = await self._session.scalar(
            select(CustomerIdentity).where(
                CustomerIdentity.provider == CustomerIdentityProvider.HOSTEX,
                CustomerIdentity.external_id == reservation.reservation_code,
            )
        )
        if identity is None:
            customer = Customer(
                display_name=(reservation.guest_name or "").strip() or HOSTEX_GUEST_PLACEHOLDER
            )
            identity = CustomerIdentity(
                customer=customer,
                provider=CustomerIdentityProvider.HOSTEX,
                external_id=reservation.reservation_code,
                is_verified=True,
            )
            self._session.add_all([customer, identity])
            await self._session.flush()

        if order is None:
            checkout_observed_on = None
            if is_checked_out_stay_status(reservation.status):
                observed_on = self._local_date_provider()
                if reservation.check_in_date <= observed_on:
                    checkout_observed_on = observed_on
            order = StayOrder(
                hostex_reservation_code=reservation.reservation_code,
                stay_code=reservation.stay_code,
                customer_id=identity.customer_id,
                property_id=reservation.property_id,
                check_in_date=reservation.check_in_date,
                check_out_date=reservation.check_out_date,
                status=reservation.status,
                checkout_observed_on=checkout_observed_on,
            )
            self._session.add(order)
        else:
            order.customer_id = identity.customer_id
            order.property_id = reservation.property_id
            order.check_in_date = reservation.check_in_date
            order.check_out_date = reservation.check_out_date
            order.status = reservation.status
            # 仅在首次观察到退房终态时落日；恢复有效后清空，以便再次退房重记。
            if is_checked_out_stay_status(reservation.status):
                observed_on = self._local_date_provider()
                if reservation.check_in_date > observed_on:
                    order.checkout_observed_on = None
                elif order.checkout_observed_on is None:
                    order.checkout_observed_on = observed_on
            elif not is_excluded_stay_status(reservation.status):
                order.checkout_observed_on = None
        order.last_hostex_sync_at = datetime.now(UTC)
        await self._session.flush()
        return order

    async def mark_event_completed(self, event: HostexWebhookEvent) -> bool:
        """仅把仍待处理的事件标记完成，拒绝覆盖更新后的状态。"""
        result = cast(
            CursorResult[Any],
            await self._session.execute(
                update(HostexWebhookEvent)
                .where(
                    HostexWebhookEvent.id == event.id,
                    HostexWebhookEvent.status == "pending",
                )
                .values(status="completed", last_error_code=None)
                .execution_options(synchronize_session=False)
            ),
        )
        return result.rowcount == 1

    async def reconcile_reservations(
        self,
        reservations: list[Reservation],
    ) -> int:
        """逐笔复用订单 upsert，返回对账数量。"""
        for reservation in reservations:
            await self.upsert_reservation(reservation)
        return len(reservations)
