import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    ComplaintReviewStatus,
    ConversationMode,
    CustomerIdentityProvider,
    CustomerMemoryCategory,
    CustomerMemoryEvidenceType,
    CustomerMemoryStatus,
    CustomerMergeStatus,
    EmployeeRole,
    MessageOrigin,
)
from homestay_bot.domain.models import (
    AuditLog,
    BusinessTask,
    ComplaintReview,
    Conversation,
    CredentialDelivery,
    Customer,
    CustomerContextSummary,
    CustomerIdentity,
    CustomerMemoryEvent,
    CustomerMemoryItem,
    CustomerMergeSuggestion,
    CustomerTag,
    CustomerTagLink,
    Employee,
    Job,
    Message,
    PropertyProfile,
    StayOrder,
)
from homestay_bot.domain.stay_status import EXCLUDED_STAY_STATUSES
from homestay_bot.repositories.knowledge_referrals import SQLAlchemyKnowledgeReferralRepository
from homestay_bot.services.customer_errors import (
    CustomerConflictError,
    CustomerNotFoundError,
    CustomerPermissionError,
)
from homestay_bot.services.latest_stay_note import (
    LatestStayCandidate,
    select_latest_stay_note,
)

# 允许「清空测试数据」的客户标签名；只有带这个标签的客户能被清空。
TEST_ACCOUNT_TAG = "测试专用号"

logger = logging.getLogger(__name__)
WUHAN_TIMEZONE = ZoneInfo("Asia/Shanghai")
# 两种数据库的 trim 默认仅去掉半角空格；显式给出 Python str.strip() 识别的空白。
_STATUS_WHITESPACE = (
    " \t\n\v\f\r\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_VALID_STAY_STATUS = func.lower(func.trim(StayOrder.status, _STATUS_WHITESPACE)).not_in(
    EXCLUDED_STAY_STATUSES
)


def _wuhan_today() -> date:
    """返回武汉自然日，供员工通知选择当前入住备注。"""

    return datetime.now(WUHAN_TIMEZONE).date()


def _notification_label(value: object) -> str | None:
    """把通知定位文字收敛为单行短文本，避免破坏企业微信排版。"""

    cleaned = " ".join(str(value or "").split())[:200].strip()
    return cleaned or None


class SQLAlchemyCustomerRepository:
    """使用同一数据库事务维护客户身份、合并建议和关联记录。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        local_date_provider: Callable[[], date] | None = None,
    ) -> None:
        """绑定当前数据库会话和可测试的武汉日期提供器。"""
        self._session = session
        self._local_date_provider = local_date_provider or _wuhan_today

    async def ensure_identity(
        self,
        *,
        provider: CustomerIdentityProvider,
        external_id: str,
        display_name: str,
    ) -> Customer:
        """按可靠渠道身份返回客户，不存在时幂等创建正式主档。"""
        existing = await self._find_by_identity(provider, external_id)
        if existing is not None:
            return existing

        try:
            # 保存点把并发唯一键冲突限制在本次建档，不破坏整条消息事务。
            async with self._session.begin_nested():
                customer = Customer(display_name=display_name)
                identity = CustomerIdentity(
                    customer=customer,
                    provider=provider,
                    external_id=external_id,
                    is_verified=True,
                )
                self._session.add_all([customer, identity])
                await self._session.flush()
            return customer
        except IntegrityError:
            concurrent = await self._find_by_identity(provider, external_id)
            if concurrent is None:
                raise
            return concurrent

    async def suggest_unique_phone_match(
        self,
        source_customer_id: int,
        fingerprint: str,
    ) -> CustomerMergeSuggestion | None:
        """仅在手机号指纹唯一命中另一个有效客户时建立待确认建议。"""
        matches = list(
            (
                await self._session.scalars(
                    select(Customer).where(
                        Customer.id != source_customer_id,
                        Customer.phone_fingerprint == fingerprint,
                        Customer.merged_into_customer_id.is_(None),
                    )
                )
            ).all()
        )
        if len(matches) != 1:
            return None

        target = matches[0]
        existing = await self._session.scalar(
            select(CustomerMergeSuggestion).where(
                CustomerMergeSuggestion.source_customer_id == source_customer_id,
                CustomerMergeSuggestion.target_customer_id == target.id,
                CustomerMergeSuggestion.status == CustomerMergeStatus.PENDING,
            )
        )
        if existing is not None:
            return existing

        suggestion = CustomerMergeSuggestion(
            source_customer_id=source_customer_id,
            target_customer_id=target.id,
            reason="verified_phone",
        )
        self._session.add(suggestion)
        await self._session.flush()
        return suggestion

    async def create_manual_merge_suggestion(
        self,
        source_customer_id: int,
        target_customer_id: int,
        administrator_id: int,
    ) -> int:
        """锁定管理员和两侧客户，幂等创建待二次确认的手动合并建议。"""
        administrator = await self._require_admin(administrator_id)
        if source_customer_id == target_customer_id:
            raise CustomerConflictError("不能把客户合并到自身")

        # 按主键顺序同时锁定两侧客户，降低并发反向操作形成死锁的风险。
        customers = list(
            (
                await self._session.scalars(
                    select(Customer)
                    .where(
                        Customer.id.in_(
                            [source_customer_id, target_customer_id]
                        )
                    )
                    .order_by(Customer.id)
                    .with_for_update()
                )
            ).all()
        )
        customers_by_id = {customer.id: customer for customer in customers}
        source = customers_by_id.get(source_customer_id)
        target = customers_by_id.get(target_customer_id)
        if (
            source is None
            or target is None
            or source.merged_into_customer_id is not None
            or target.merged_into_customer_id is not None
        ):
            raise CustomerNotFoundError("来源或目标客户不存在或已经合并")

        existing = await self._session.scalar(
            select(CustomerMergeSuggestion)
            .where(
                CustomerMergeSuggestion.source_customer_id
                == source_customer_id,
                CustomerMergeSuggestion.target_customer_id
                == target_customer_id,
                CustomerMergeSuggestion.status
                == CustomerMergeStatus.PENDING,
            )
            .order_by(CustomerMergeSuggestion.id)
            .with_for_update()
        )
        if existing is not None:
            return existing.id

        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="administrator_manual",
            status=CustomerMergeStatus.PENDING,
        )
        self._session.add(suggestion)
        await self._session.flush()
        self._session.add(
            AuditLog(
                actor_employee_id=administrator.id,
                action="customer_manual_merge_suggested",
                target_type="customer_merge_suggestion",
                target_id=str(suggestion.id),
                details={
                    "source_customer_id": source.id,
                    "target_customer_id": target.id,
                    "suggestion_id": suggestion.id,
                },
            )
        )
        await self._session.flush()
        return suggestion.id

    async def list_customers(
        self,
        query: object | None,
        *,
        offset: int,
        limit: int,
        prioritized: bool = False,
    ) -> list[Customer]:
        """按姓名、住宿和待处理条件稳定分页搜索未合并客户。

        prioritized=True 只给客户管理主列表用：需要处理的客户在前，再按最近一条客人
        来信倒序。默认保持旧序（主档更新时间），因为客户详情的合并对象搜索也调用
        这里且只取前 50 个；改它的顺序会改变命中超过 50 人时能选到谁（Spec L1b）。
        """
        statement = select(Customer).where(
            Customer.merged_into_customer_id.is_(None)
        )
        query_text = getattr(query, "query", query)
        cleaned = str(query_text or "").strip()
        if cleaned:
            # 先转义转义符自身，再把 SQL 通配符按普通字符搜索。
            escaped = (
                cleaned[:100]
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            statement = statement.where(
                Customer.display_name.ilike(pattern, escape="\\")
                | Customer.note.ilike(pattern, escape="\\")
            )
        today = self._local_date_provider()
        stay_status = getattr(query, "stay_status", None)
        active_order = (
            select(StayOrder.id)
            .where(
                StayOrder.customer_id == Customer.id,
                _VALID_STAY_STATUS,
            )
            .correlate(Customer)
        )
        if stay_status == "upcoming":
            statement = statement.where(
                active_order.where(StayOrder.check_in_date > today).exists()
            )
        elif stay_status == "in_house":
            statement = statement.where(
                active_order.where(
                    StayOrder.check_in_date <= today,
                    StayOrder.check_out_date > today,
                    StayOrder.checkout_observed_on.is_(None),
                ).exists()
            )
        elif stay_status == "departed":
            statement = statement.where(
                active_order.where(
                    (StayOrder.check_out_date <= today)
                    | StayOrder.checkout_observed_on.is_not(None)
                ).exists()
            )
        elif stay_status == "none":
            statement = statement.where(~active_order.exists())

        open_task = (
            select(BusinessTask.id)
            .where(
                BusinessTask.customer_id == Customer.id,
                BusinessTask.status.not_in(
                    [
                        BusinessTaskStatus.COMPLETED,
                        BusinessTaskStatus.CANCELLED,
                        BusinessTaskStatus.EXPIRED,
                    ]
                ),
            )
            .correlate(Customer)
        )
        open_complaint = (
            select(ComplaintReview.id)
            .join(
                Conversation,
                Conversation.id == ComplaintReview.conversation_id,
            )
            .where(
                Conversation.customer_id == Customer.id,
                ComplaintReview.status.not_in(
                    [
                        ComplaintReviewStatus.SENT,
                        ComplaintReviewStatus.CANCELLED,
                    ]
                ),
            )
            .correlate(Customer)
        )
        if bool(getattr(query, "attention", False)):
            statement = statement.where(
                open_task.exists() | open_complaint.exists()
            )
        if bool(getattr(query, "memory_review", False)):
            statement = statement.where(
                select(CustomerMemoryItem.id)
                .where(
                    CustomerMemoryItem.customer_id == Customer.id,
                    CustomerMemoryItem.status.in_(
                        [
                            CustomerMemoryStatus.CANDIDATE,
                            CustomerMemoryStatus.DISPUTED,
                        ]
                    ),
                )
                .correlate(Customer)
                .exists()
            )
        if bool(getattr(query, "merge_review", False)):
            statement = statement.where(
                select(CustomerMergeSuggestion.id)
                .where(
                    (
                        CustomerMergeSuggestion.source_customer_id
                        == Customer.id
                    )
                    | (
                        CustomerMergeSuggestion.target_customer_id
                        == Customer.id
                    ),
                    CustomerMergeSuggestion.status
                    == CustomerMergeStatus.PENDING,
                )
                .correlate(Customer)
                .exists()
            )
        tag_id = getattr(query, "tag_id", None)
        if tag_id is not None:
            statement = statement.where(
                select(CustomerTagLink.customer_id)
                .where(
                    CustomerTagLink.customer_id == Customer.id,
                    CustomerTagLink.tag_id == tag_id,
                )
                .correlate(Customer)
                .exists()
            )
        if prioritized:
            # 提升组与「仅看待处理」筛选同口径（用户裁决 D1）：有开放任务或未结客诉。
            needs_work = case(
                (open_task.exists() | open_complaint.exists(), 0), else_=1
            )
            # 最近活动只算客人来信：员工和机器人发出的消息会因群发、自动回复把客户
            # 顶上来；cleared_by 是测试数据重置留下的空行，不算真实来信。
            # ponytail: 关联子查询逐客户聚合消息，messages 没有覆盖 origin/sent_at 的
            # 索引；客户或消息量上来后以 PostgreSQL 执行计划为准，再决定改写查询或
            # 加索引（需迁移），实测记录见发布记录。
            latest_guest_message = (
                select(func.max(Message.sent_at))
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Conversation.customer_id == Customer.id,
                    Message.origin == MessageOrigin.GUEST,
                    Message.message_metadata["cleared_by"].as_string().is_(None),
                )
                .correlate(Customer)
                .scalar_subquery()
            )
            ordering: tuple[Any, ...] = (
                needs_work,
                latest_guest_message.desc().nullslast(),
                Customer.id.desc(),
            )
        else:
            ordering = (Customer.updated_at.desc(), Customer.id)
        return list(
            (
                await self._session.scalars(
                    statement.order_by(*ordering)
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        )

    async def customer_list_facts(
        self,
        customer_ids: list[int],
        *,
        today: date,
    ) -> dict[int, dict[str, object]]:
        """使用固定数量批量查询组装客户列表的安全运营事实。"""
        unique_ids = list(dict.fromkeys(customer_ids))
        if not unique_ids:
            return {}
        facts: dict[int, dict[str, object]] = {
            customer_id: {
                "stay_status": "none",
                "stay_status_label": "暂无有效订单",
                "property_title": None,
                "stay_date_label": None,
                "open_task_count": 0,
                "has_attention": False,
                "has_memory_review": False,
                "has_merge_review": False,
                "tag_names": [],
            }
            for customer_id in unique_ids
        }
        order_rows = (
            await self._session.execute(
                select(
                    StayOrder.customer_id,
                    StayOrder.check_in_date,
                    StayOrder.check_out_date,
                    StayOrder.checkout_observed_on,
                    PropertyProfile.title.label("property_title"),
                )
                .join(
                    PropertyProfile,
                    PropertyProfile.id == StayOrder.property_id,
                )
                .where(
                    StayOrder.customer_id.in_(unique_ids),
                    _VALID_STAY_STATUS,
                )
                .order_by(StayOrder.check_in_date.desc(), StayOrder.id.desc())
            )
        ).mappings().all()
        for row in order_rows:
            customer_id = int(row["customer_id"])
            current = facts[customer_id]
            candidate_status = "departed"
            candidate_label = "已离店"
            priority = 1
            if (
                row["check_in_date"] <= today < row["check_out_date"]
                and row["checkout_observed_on"] is None
            ):
                candidate_status = "in_house"
                candidate_label = "在住"
                priority = 3
            elif row["check_in_date"] > today:
                candidate_status = "upcoming"
                candidate_label = "即将入住"
                priority = 2
            current_priority = current.get("_stay_priority", 0)
            if priority <= (
                current_priority if isinstance(current_priority, int) else 0
            ):
                continue
            current.update(
                {
                    "_stay_priority": priority,
                    "stay_status": candidate_status,
                    "stay_status_label": candidate_label,
                    "property_title": row["property_title"],
                    "stay_date_label": (
                        f"{row['check_in_date'].year}年"
                        f"{row['check_in_date'].month}月"
                        f"{row['check_in_date'].day}日入住，"
                        f"{row['check_out_date'].month}月"
                        f"{row['check_out_date'].day}日退房"
                    ),
                }
            )
        task_rows = (
            await self._session.execute(
                select(
                    BusinessTask.customer_id,
                    func.count(BusinessTask.id).label("open_count"),
                )
                .where(
                    BusinessTask.customer_id.in_(unique_ids),
                    BusinessTask.status.not_in(
                        [
                            BusinessTaskStatus.COMPLETED,
                            BusinessTaskStatus.CANCELLED,
                            BusinessTaskStatus.EXPIRED,
                        ]
                    ),
                )
                .group_by(BusinessTask.customer_id)
            )
        ).all()
        for customer_id, open_count in task_rows:
            facts[int(customer_id)]["open_task_count"] = int(open_count)
            facts[int(customer_id)]["has_attention"] = True
        memory_ids = set(
            (
                await self._session.scalars(
                    select(CustomerMemoryItem.customer_id)
                    .where(
                        CustomerMemoryItem.customer_id.in_(unique_ids),
                        CustomerMemoryItem.status.in_(
                            [
                                CustomerMemoryStatus.CANDIDATE,
                                CustomerMemoryStatus.DISPUTED,
                            ]
                        ),
                    )
                    .distinct()
                )
            ).all()
        )
        merge_rows = (
            await self._session.execute(
                select(
                    CustomerMergeSuggestion.source_customer_id,
                    CustomerMergeSuggestion.target_customer_id,
                ).where(
                    CustomerMergeSuggestion.status
                    == CustomerMergeStatus.PENDING,
                    (
                        CustomerMergeSuggestion.source_customer_id.in_(
                            unique_ids
                        )
                    )
                    | (
                        CustomerMergeSuggestion.target_customer_id.in_(
                            unique_ids
                        )
                    ),
                )
            )
        ).all()
        merge_ids = {
            customer_id
            for row in merge_rows
            for customer_id in row
            if customer_id in facts
        }
        tag_rows = (
            await self._session.execute(
                select(CustomerTagLink.customer_id, CustomerTag.name)
                .join(CustomerTag, CustomerTag.id == CustomerTagLink.tag_id)
                .where(
                    CustomerTagLink.customer_id.in_(unique_ids),
                    CustomerTag.is_active.is_(True),
                )
                .order_by(CustomerTag.name, CustomerTag.id)
            )
        ).all()
        for customer_id, tag_name in tag_rows:
            tags = facts[int(customer_id)]["tag_names"]
            if isinstance(tags, list):
                tags.append(str(tag_name))
        for customer_id in unique_ids:
            facts[customer_id].pop("_stay_priority", None)
            facts[customer_id]["has_memory_review"] = customer_id in memory_ids
            facts[customer_id]["has_merge_review"] = customer_id in merge_ids
        return facts

    async def latest_stay_notes(
        self,
        customer_ids: list[int],
        *,
        today: date,
    ) -> dict[int, str | None]:
        """一次查询并计算多个客户的只读最新入住备注。"""

        # 保留调用方编号全集，让没有订单的客户也得到明确的 None。
        unique_customer_ids = list(dict.fromkeys(customer_ids))
        if not unique_customer_ids:
            return {}

        statement = (
            select(
                StayOrder.id.label("order_id"),
                StayOrder.customer_id,
                StayOrder.property_id,
                PropertyProfile.title.label("property_title"),
                StayOrder.check_in_date,
                StayOrder.check_out_date,
                StayOrder.status,
                StayOrder.checkout_observed_on,
            )
            .select_from(StayOrder)
            .outerjoin(
                PropertyProfile,
                PropertyProfile.id == StayOrder.property_id,
            )
            .where(StayOrder.customer_id.in_(unique_customer_ids))
        )
        rows = (await self._session.execute(statement)).mappings().all()
        candidates_by_customer: dict[int, list[LatestStayCandidate]] = {
            customer_id: [] for customer_id in unique_customer_ids
        }
        for row in rows:
            customer_id = int(row["customer_id"])
            candidates_by_customer[customer_id].append(
                LatestStayCandidate(
                    order_id=int(row["order_id"]),
                    customer_id=customer_id,
                    property_id=int(row["property_id"]),
                    property_title=row["property_title"],
                    check_in_date=row["check_in_date"],
                    check_out_date=row["check_out_date"],
                    status=row["status"],
                    checkout_observed_on=row["checkout_observed_on"],
                )
            )

        notes: dict[int, str | None] = {}
        for customer_id, candidates in candidates_by_customer.items():
            result = select_latest_stay_note(candidates, today=today)
            notes[customer_id] = result.note
            if result.invalid_candidate_count:
                # 只记录稳定错误码和计数，不泄露订单、客户或房源信息。
                logger.warning(
                    "latest_stay_note_invalid_candidate",
                    extra={
                        "error_codes": result.error_codes,
                        "invalid_candidate_count": (
                            result.invalid_candidate_count
                        ),
                    },
                )
        return notes

    async def get_customer_notification_note(
        self,
        customer_id: int,
    ) -> str | None:
        """优先返回自动入住备注，没有入住记录时回退员工备注。"""

        latest = await self.latest_stay_notes(
            [customer_id],
            today=self._local_date_provider(),
        )
        stay_note = _notification_label(latest.get(customer_id))
        if stay_note:
            return stay_note
        employee_note = await self._session.scalar(
            select(Customer.note).where(
                Customer.id == customer_id,
                Customer.merged_into_customer_id.is_(None),
            )
        )
        return _notification_label(employee_note)

    async def customer_messages(
        self,
        customer_id: int,
        *,
        before_message_id: int | None = None,
        limit: int = 100,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        """按消息编号倒序取这位客户全部会话的一页消息。

        返回（按时间正序的消息，是否还有更早，隐藏的已清空消息条数）。员工接手转人工
        时要快速看完上下文（2026-09-29 用户要求在后台看客户对话）。多个客服账号的
        会话按消息编号合并成一条时间线；消息编号按入库顺序递增，作分页游标不会漏页
        或重复。「清空测试数据」留下的消息行只为入站去重保留编号（1.49.1），没有正文，
        不显示，只报条数。
        """
        cleared = Message.message_metadata["cleared_by"].as_string().is_not(None)
        hidden = int(
            await self._session.scalar(
                select(func.count(Message.id))
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Conversation.customer_id == customer_id, cleared)
            )
            or 0
        )
        statement = (
            select(
                Message.id,
                Message.conversation_id,
                Message.origin,
                Message.message_type,
                Message.content,
                Message.sent_at,
                Message.message_metadata,
            )
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(Conversation.customer_id == customer_id, ~cleared)
        )
        if before_message_id is not None:
            statement = statement.where(Message.id < before_message_id)
        rows = [
            dict(row)
            for row in (
                await self._session.execute(
                    statement.order_by(Message.id.desc()).limit(limit + 1)
                )
            ).mappings().all()
        ]
        has_older = len(rows) > limit
        page = rows[:limit]
        page.reverse()
        return page, has_older, hidden

    async def customer_detail(
        self,
        customer_id: int,
        *,
        tab: str | None = None,
    ) -> dict[str, object]:
        """按页签返回客户安全投影；空页签兼容旧版完整详情。"""
        customer = await self._session.get(Customer, customer_id)
        if customer is None or customer.merged_into_customer_id is not None:
            raise CustomerNotFoundError("客户不存在或已经合并")
        detail: dict[str, object] = {"customer": customer}
        if tab == "stays":
            rows = (
                await self._session.execute(
                    select(
                        StayOrder.id,
                        PropertyProfile.title.label("property_title"),
                        StayOrder.check_in_date,
                        StayOrder.check_out_date,
                        StayOrder.status,
                    )
                    .join(
                        PropertyProfile,
                        PropertyProfile.id == StayOrder.property_id,
                    )
                    .where(StayOrder.customer_id == customer_id)
                    .order_by(
                        StayOrder.check_in_date.desc(),
                        StayOrder.id.desc(),
                    )
                    .limit(50)
                )
            ).mappings().all()
            detail["orders"] = [dict(row) for row in rows]
            return detail
        if tab == "service":
            task_rows = (
                await self._session.execute(
                    select(
                        BusinessTask.id,
                        BusinessTask.task_type,
                        BusinessTask.status,
                        BusinessTask.property_id,
                        BusinessTask.service_date,
                        BusinessTask.archived_at,
                        BusinessTask.assigned_employee_id,
                        PropertyProfile.title.label("property_title"),
                    )
                    .outerjoin(
                        PropertyProfile,
                        PropertyProfile.id == BusinessTask.property_id,
                    )
                    .where(BusinessTask.customer_id == customer_id)
                    # 开放任务在前，再按服务日倒序；无日期写死放最后，两库一致（Spec L12）。
                    .order_by(
                        case(
                            (
                                BusinessTask.status.in_(
                                    [
                                        BusinessTaskStatus.COMPLETED,
                                        BusinessTaskStatus.CANCELLED,
                                        BusinessTaskStatus.EXPIRED,
                                    ]
                                ),
                                1,
                            ),
                            else_=0,
                        ),
                        BusinessTask.service_date.desc().nullslast(),
                        BusinessTask.id.desc(),
                    )
                    .limit(50)
                )
            ).mappings().all()
            complaint_rows = (
                await self._session.execute(
                    select(
                        ComplaintReview.id,
                        ComplaintReview.reason,
                        ComplaintReview.risk_level,
                        ComplaintReview.status,
                        ComplaintReview.updated_at,
                    )
                    .join(
                        Conversation,
                        Conversation.id == ComplaintReview.conversation_id,
                    )
                    .where(Conversation.customer_id == customer_id)
                    # 未结客诉在前，已发送、已关闭沉底（Spec L13）。
                    .order_by(
                        case(
                            (
                                ComplaintReview.status.in_(
                                    [
                                        ComplaintReviewStatus.SENT,
                                        ComplaintReviewStatus.CANCELLED,
                                    ]
                                ),
                                1,
                            ),
                            else_=0,
                        ),
                        ComplaintReview.updated_at.desc(),
                        ComplaintReview.id.desc(),
                    )
                    .limit(50)
                )
            ).mappings().all()
            conversation_rows = (
                await self._session.execute(
                    select(
                        Conversation.id,
                        Conversation.mode,
                        Conversation.assigned_employee_id,
                        Conversation.updated_at,
                    )
                    .where(Conversation.customer_id == customer_id)
                    .order_by(
                        Conversation.updated_at.desc(),
                        Conversation.id.desc(),
                    )
                    .limit(20)
                )
            ).mappings().all()
            detail.update(
                {
                    "tasks": [dict(row) for row in task_rows],
                    "complaints": [dict(row) for row in complaint_rows],
                    # 会话只返回处理模式、负责人和时间，禁止选择消息表正文。
                    "conversations": [dict(row) for row in conversation_rows],
                    # 只有带「测试专用号」标签的客户才显示「清空测试数据」按钮。
                    "is_test_account": await self._is_test_account(customer_id),
                }
            )
            return detail

        if tab == "chat":
            # 对话记录页签：会话处理状态放在消息上方，转人工时可以就地交还机器人；
            # 消息正文由 customer_messages 按游标分页读取。
            detail["conversations"] = [
                dict(row)
                for row in (
                    await self._session.execute(
                        select(Conversation.id, Conversation.mode, Conversation.updated_at)
                        .where(Conversation.customer_id == customer_id)
                        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
                        .limit(20)
                    )
                ).mappings().all()
            ]
            return detail

        load_overview = tab in {None, "overview"}
        load_memory = tab in {None, "memory"}
        load_governance = tab in {None, "governance"}
        if load_overview:
            detail["tags"] = list(
                (
                    await self._session.scalars(
                        select(CustomerTag)
                        .where(CustomerTag.is_active.is_(True))
                        .order_by(CustomerTag.name, CustomerTag.id)
                    )
                ).all()
            )
            detail["selected_tag_ids"] = list(
                (
                    await self._session.scalars(
                        select(CustomerTagLink.tag_id).where(
                            CustomerTagLink.customer_id == customer_id
                        )
                    )
                ).all()
            )
        if load_memory:
            summary = await self._session.scalar(
                select(CustomerContextSummary).where(
                    CustomerContextSummary.customer_id == customer_id
                )
            )
            memories = list(
                (
                    await self._session.scalars(
                        select(CustomerMemoryItem)
                        .where(CustomerMemoryItem.customer_id == customer_id)
                        # 状态列存枚举成员名，直接排会按字母把已生效排在待复核前；
                        # 改用业务次序：待复核 → 已生效 → 其余（Spec L14）。
                        .order_by(
                            case(
                                (
                                    CustomerMemoryItem.status.in_(
                                        [
                                            CustomerMemoryStatus.CANDIDATE,
                                            CustomerMemoryStatus.DISPUTED,
                                        ]
                                    ),
                                    0,
                                ),
                                (
                                    CustomerMemoryItem.status
                                    == CustomerMemoryStatus.ACTIVE,
                                    1,
                                ),
                                else_=2,
                            ),
                            CustomerMemoryItem.updated_at.desc(),
                            CustomerMemoryItem.id.desc(),
                        )
                        .limit(100)
                    )
                ).all()
            )
            detail.update(
                {
                    "summary": summary,
                    "memories": memories,
                    "current_memories": {
                        memory.subject_key: memory
                        for memory in memories
                        if memory.status is CustomerMemoryStatus.ACTIVE
                    },
                }
            )
        if load_governance:
            detail["merge_suggestions"] = list(
                (
                    await self._session.scalars(
                        select(CustomerMergeSuggestion)
                        .where(
                            (
                                CustomerMergeSuggestion.source_customer_id
                                == customer_id
                            )
                            | (
                                CustomerMergeSuggestion.target_customer_id
                                == customer_id
                            ),
                            CustomerMergeSuggestion.status
                            == CustomerMergeStatus.PENDING,
                        )
                        .order_by(
                            CustomerMergeSuggestion.created_at.desc(),
                            CustomerMergeSuggestion.id.desc(),
                        )
                    )
                ).all()
            )
        return detail

    async def merge_detail(self, suggestion_id: int) -> dict[str, object]:
        """返回待审核建议和两个客户，供管理员合并前人工对比。"""
        suggestion = await self._session.get(
            CustomerMergeSuggestion,
            suggestion_id,
        )
        if (
            suggestion is None
            or suggestion.status is not CustomerMergeStatus.PENDING
        ):
            raise CustomerNotFoundError("客户合并建议不存在或已经结束")
        source = await self._safe_merge_customer(
            suggestion.source_customer_id
        )
        target = await self._safe_merge_customer(
            suggestion.target_customer_id
        )
        if source is None or target is None:
            raise CustomerNotFoundError("合并建议关联的客户不存在")
        return {
            "suggestion": suggestion,
            "source": source,
            "target": target,
            "source_counts": await self._association_counts(
                suggestion.source_customer_id
            ),
            "target_counts": await self._association_counts(
                suggestion.target_customer_id
            ),
        }

    async def _safe_merge_customer(
        self,
        customer_id: int,
    ) -> dict[str, object] | None:
        """只选择复核页允许展示的客户编号、名称和电话列。

        电话是 2026-10-01 用户确认的 D5：完整号码自 1.41.0 起已在客户列表、详情
        和合并目标搜索里向同一批管理员展示，放进复核页不扩大受众，却能帮人判断
        两份档案是不是同一个人。这里只取明文列和存量密文列，由服务层沿用
        _display_phone 同一套解密逻辑生成展示值；不加载备注、正文或整条客户记录。
        """
        result = await self._session.execute(
            select(
                Customer.id,
                Customer.display_name,
                Customer.phone,
                Customer.phone_ciphertext,
            ).where(Customer.id == customer_id)
        )
        row = result.mappings().one_or_none()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "display_name": str(row["display_name"]),
            "phone": row["phone"],
            "phone_ciphertext": row["phone_ciphertext"],
        }

    async def _association_counts(self, customer_id: int) -> dict[str, int]:
        """只用聚合查询统计合并会迁移的关联记录，不加载敏感正文。"""
        statement = select(
            select(func.count(CustomerIdentity.id))
            .where(CustomerIdentity.customer_id == customer_id)
            .scalar_subquery()
            .label("identities"),
            select(func.count(Conversation.id))
            .where(Conversation.customer_id == customer_id)
            .scalar_subquery()
            .label("conversations"),
            select(func.count(StayOrder.id))
            .where(StayOrder.customer_id == customer_id)
            .scalar_subquery()
            .label("orders"),
            select(func.count(BusinessTask.id))
            .where(BusinessTask.customer_id == customer_id)
            .scalar_subquery()
            .label("tasks"),
        )
        row = (await self._session.execute(statement)).one()
        return {
            "identities": int(row.identities),
            "conversations": int(row.conversations),
            "orders": int(row.orders),
            "tasks": int(row.tasks),
        }

    async def latest_context_refresh_at(self, customer_id: int) -> datetime | None:
        """锁定客户后读取最近重算时间；调用方须在同一事务内检查冷却并入队。"""
        locked_id = await self._session.scalar(
            select(Customer.id)
            .where(Customer.id == customer_id, Customer.merged_into_customer_id.is_(None))
            .with_for_update()
        )
        if locked_id is None:
            raise CustomerNotFoundError("客户不存在或已经合并")
        last = await self._session.scalar(
            select(Job.created_at)
            .where(
                Job.job_type == "customer_context_refresh",
                Job.dedupe_key.startswith(f"customer-context-refresh:{customer_id}:"),
            )
            .order_by(Job.created_at.desc(), Job.id.desc())
            .limit(1)
        )
        # SQLite 返回无时区时间；数据库创建时间统一按 UTC 解读。
        return last.replace(tzinfo=UTC) if last is not None and last.tzinfo is None else last

    async def latest_context_refresh_job(self, customer_id: int) -> dict[str, Any] | None:
        """只读返回最近一次手动重新整理任务的状态与时间（F14，用户确认的 D7 加强）。

        只选状态和两列时间，不取 payload 与 last_error：页面要回答的是「这次整理
        排上了没有、做完了没有」，错误原文可能带内部细节。手动作业靠 dedupe_key 前缀
        识别（refresh_context 入队时写入），每小时的自动维护不在其中。任务行按保留期
        清理后查不到，返回 None，页面显示「暂无本次作业状态」。
        """
        row = (
            await self._session.execute(
                select(Job.status, Job.created_at, Job.updated_at)
                .where(
                    Job.job_type == "customer_context_refresh",
                    Job.dedupe_key.startswith(f"customer-context-refresh:{customer_id}:"),
                )
                .order_by(Job.created_at.desc(), Job.id.desc())
                .limit(1)
            )
        ).one_or_none()
        if row is None:
            return None

        def as_utc(value: datetime | None) -> datetime | None:
            """SQLite 读回的时间不带时区，按入库时的 UTC 解读。"""
            if value is not None and value.tzinfo is None:
                return value.replace(tzinfo=UTC)
            return value

        return {
            "status": row.status,
            "created_at": as_utc(row.created_at),
            "updated_at": as_utc(row.updated_at),
        }

    async def replace_tags(
        self,
        customer_id: int,
        tag_ids: list[int],
        administrator_id: int,
    ) -> tuple[list[int], list[int], int]:
        """锁定客户后替换标签，并返回可同步的内部标签差异。"""
        await self._require_admin(administrator_id)
        customer = await self._session.scalar(
            select(Customer)
            .where(Customer.id == customer_id)
            .with_for_update()
        )
        if customer is None or customer.merged_into_customer_id is not None:
            raise CustomerNotFoundError("客户不存在或已经合并")
        requested = set(tag_ids)
        valid = set(
            (
                await self._session.scalars(
                    select(CustomerTag.id).where(
                        CustomerTag.id.in_(requested),
                        CustomerTag.is_active.is_(True),
                    )
                )
            ).all()
        ) if requested else set()
        if valid != requested:
            raise CustomerConflictError("包含不存在或停用的客户标签")
        links = list(
            (
                await self._session.scalars(
                    select(CustomerTagLink)
                    .where(CustomerTagLink.customer_id == customer_id)
                    .with_for_update()
                )
            ).all()
        )
        current = {item.tag_id for item in links}
        added = sorted(requested - current)
        removed = sorted(current - requested)
        for link in links:
            if link.tag_id in removed:
                await self._session.delete(link)
            elif link.tag_id in requested:
                link.sync_pending = True
                link.last_sync_error_code = None
        for tag_id in added:
            self._session.add(
                CustomerTagLink(
                    customer_id=customer_id,
                    tag_id=tag_id,
                    sync_pending=True,
                )
            )
        audit = AuditLog(
            actor_employee_id=administrator_id,
            action="customer_tags_replaced",
            target_type="customer",
            target_id=str(customer_id),
            details={
                "customer_id": customer_id,
                "added_count": len(added),
                "removed_count": len(removed),
            },
        )
        self._session.add(audit)
        await self._session.flush()
        return added, removed, audit.id

    async def update_note(
        self,
        customer_id: int,
        note: str,
        administrator_id: int,
    ) -> None:
        """更新客户备注并写入不含备注正文的审计。"""
        await self._require_admin(administrator_id)
        customer = await self._session.get(Customer, customer_id)
        if customer is None or customer.merged_into_customer_id is not None:
            raise CustomerNotFoundError("客户不存在或已经合并")
        customer.note = note or None
        self._add_customer_audit(
            administrator_id,
            "customer_note_updated",
            customer_id,
        )
        await self._session.flush()

    async def update_summary(
        self,
        *,
        customer_id: int,
        administrator_id: int,
        short_summary: str,
        long_summary: str,
        expected_version: int,
    ) -> None:
        """按页面读取版本更正摘要，拒绝覆盖并发自动维护结果。"""
        await self._require_admin(administrator_id)
        summary = await self._session.scalar(
            select(CustomerContextSummary)
            .where(CustomerContextSummary.customer_id == customer_id)
            .with_for_update()
        )
        if summary is None:
            if await self._session.get(Customer, customer_id) is None:
                raise CustomerNotFoundError("客户不存在")
            if expected_version != 0:
                raise CustomerConflictError("客户摘要已发生变化，请刷新后重试")
            summary = CustomerContextSummary(customer_id=customer_id)
            self._session.add(summary)
        elif summary.version != expected_version:
            raise CustomerConflictError("客户摘要已发生变化，请刷新后重试")
        summary.short_summary = short_summary
        summary.long_summary = long_summary
        # 历史待确认项仅供查看；自动摘要和人工编辑均不再向该旧字段追加内容。
        # 新建 ORM 对象在 flush 前尚未应用数据库默认值。
        summary.version = (summary.version or 0) + 1
        self._add_customer_audit(
            administrator_id,
            "customer_summary_updated",
            customer_id,
            {"version": summary.version},
        )
        await self._session.flush()

    async def delete_summary(
        self,
        customer_id: int,
        administrator_id: int,
    ) -> None:
        """物理删除客户摘要和结构化记忆并写最小审计。"""
        await self._require_admin(administrator_id)
        summary = await self._session.scalar(
            select(CustomerContextSummary)
            .where(CustomerContextSummary.customer_id == customer_id)
            .with_for_update()
        )
        if summary is not None:
            await self._session.delete(summary)
        await self._session.execute(
            delete(CustomerMemoryEvent)
            .where(CustomerMemoryEvent.customer_id == customer_id)
            .execution_options(synchronize_session=False)
        )
        memories = list(
            (
                await self._session.scalars(
                    select(CustomerMemoryItem)
                    .where(CustomerMemoryItem.customer_id == customer_id)
                    .with_for_update()
                )
            ).all()
        )
        for memory in memories:
            await self._session.delete(memory)
        self._add_customer_audit(
            administrator_id,
            "customer_summary_deleted",
            customer_id,
        )
        await self._session.flush()

    async def review_memory(
        self,
        customer_id: int,
        memory_id: int,
        administrator_id: int,
        decision: str,
        expected_version: int,
    ) -> None:
        """按记忆版本执行合法状态转换，并记录管理员审核时间线。"""
        await self._require_admin(administrator_id)
        memory = await self._session.scalar(
            select(CustomerMemoryItem)
            .where(
                CustomerMemoryItem.id == memory_id,
                CustomerMemoryItem.customer_id == customer_id,
            )
            .with_for_update()
        )
        if memory is None:
            raise CustomerNotFoundError("客户记忆不存在")
        if memory.version != expected_version:
            raise CustomerConflictError("客户记忆已发生变化，请刷新后重试")
        now = datetime.now(UTC)
        if decision == "approve":
            if memory.status not in {
                CustomerMemoryStatus.CANDIDATE,
                CustomerMemoryStatus.DISPUTED,
                CustomerMemoryStatus.STALE,
            }:
                raise CustomerConflictError("当前客户记忆状态不能批准")
            conflicts = list(
                (
                    await self._session.scalars(
                        select(CustomerMemoryItem)
                        .where(
                            CustomerMemoryItem.customer_id == customer_id,
                            CustomerMemoryItem.subject_key == memory.subject_key,
                            CustomerMemoryItem.id != memory.id,
                            CustomerMemoryItem.status.in_(
                                [
                                    CustomerMemoryStatus.ACTIVE,
                                    CustomerMemoryStatus.DISPUTED,
                                ]
                            ),
                        )
                        .with_for_update()
                    )
                ).all()
            )
            for conflict in conflicts:
                previous_status = conflict.status
                conflict.status = CustomerMemoryStatus.SUPERSEDED
                conflict.status_reason = "管理员批准同主题记忆"
                conflict.version += 1
                self._add_memory_review_event(
                    conflict,
                    event_type="superseded",
                    previous_status=previous_status,
                    administrator_id=administrator_id,
                    reason=conflict.status_reason,
                    occurred_at=now,
                )
            previous_status = memory.status
            memory.status = CustomerMemoryStatus.ACTIVE
            memory.evidence_type = CustomerMemoryEvidenceType.EMPLOYEE_CONFIRMED
            memory.confirmed_at = now
            memory.verified_at = now
            review_days, expiry_days = self._memory_review_days(memory.category)
            memory.review_at = now + timedelta(days=review_days)
            memory.expires_at = now + timedelta(days=expiry_days)
            memory.status_reason = None
            event_type = "approved"
        elif decision == "reject":
            if memory.status not in {
                CustomerMemoryStatus.CANDIDATE,
                CustomerMemoryStatus.DISPUTED,
            }:
                raise CustomerConflictError("当前客户记忆状态不能拒绝")
            previous_status = memory.status
            memory.status = CustomerMemoryStatus.REJECTED
            memory.status_reason = "管理员拒绝"
            event_type = "rejected"
        elif decision == "stale":
            if memory.status is not CustomerMemoryStatus.ACTIVE:
                raise CustomerConflictError("只有当前有效记忆可以标记失效")
            previous_status = memory.status
            memory.status = CustomerMemoryStatus.STALE
            memory.status_reason = "管理员标记失效"
            event_type = "staled"
        else:
            raise CustomerConflictError("不支持的客户记忆复核操作")
        memory.version += 1
        self._add_memory_review_event(
            memory,
            event_type=event_type,
            previous_status=previous_status,
            administrator_id=administrator_id,
            reason=memory.status_reason,
            occurred_at=now,
        )
        self._add_customer_audit(
            administrator_id,
            "customer_memory_reviewed",
            customer_id,
            {"memory_id": memory_id, "decision": decision},
        )
        await self._session.flush()

    def _add_memory_review_event(
        self,
        memory: CustomerMemoryItem,
        *,
        event_type: str,
        previous_status: CustomerMemoryStatus,
        administrator_id: int,
        reason: str | None,
        occurred_at: datetime,
    ) -> None:
        """记录不含额外敏感字段的管理员记忆状态变化。"""
        self._session.add(
            CustomerMemoryEvent(
                customer_id=memory.customer_id,
                memory_item_id=memory.id,
                subject_key=memory.subject_key,
                event_type=event_type,
                previous_status=previous_status.name,
                new_status=memory.status.name,
                statement_snapshot=memory.statement,
                source_message_id=memory.source_message_id,
                actor_employee_id=administrator_id,
                reason=reason,
                occurred_at=occurred_at,
            )
        )

    @staticmethod
    def _memory_review_days(
        category: CustomerMemoryCategory,
    ) -> tuple[int, int]:
        """返回管理员批准后各类记忆的复核天数和最长有效天数。"""
        return {
            CustomerMemoryCategory.PREFERENCE: (365, 730),
            CustomerMemoryCategory.CONFIRMED_FACT: (180, 365),
            CustomerMemoryCategory.UNRESOLVED: (30, 60),
            CustomerMemoryCategory.SERVICE_HISTORY: (180, 365),
        }[category]

    async def review_merge(
        self,
        suggestion_id: int,
        administrator_id: int,
        accepted: bool,
    ) -> None:
        """确认时复用完整合并事务，拒绝时只结束建议。"""
        if accepted:
            await self.merge_locked(suggestion_id, administrator_id)
            return
        administrator = await self._require_admin(administrator_id)
        suggestion = await self._session.scalar(
            select(CustomerMergeSuggestion)
            .where(CustomerMergeSuggestion.id == suggestion_id)
            .with_for_update()
        )
        if suggestion is None:
            raise CustomerNotFoundError("客户合并建议不存在")
        if suggestion.status is not CustomerMergeStatus.PENDING:
            raise CustomerConflictError("客户合并建议已经结束")
        suggestion.status = CustomerMergeStatus.REJECTED
        suggestion.reviewed_by = administrator.id
        suggestion.reviewed_at = datetime.now(UTC)
        self._session.add(
            AuditLog(
                actor_employee_id=administrator.id,
                action="customer_merge_rejected",
                target_type="customer_merge_suggestion",
                target_id=str(suggestion.id),
                details={"suggestion_id": suggestion.id},
            )
        )
        await self._session.flush()

    async def has_verified_contact_identity(self, customer_id: int) -> bool:
        """判断客户是否有已验证 WECOM_CONTACT 身份。"""
        identity_id = await self._session.scalar(
            select(CustomerIdentity.id)
            .where(
                CustomerIdentity.customer_id == customer_id,
                CustomerIdentity.provider
                == CustomerIdentityProvider.WECOM_CONTACT,
                CustomerIdentity.is_verified.is_(True),
            )
            .limit(1)
        )
        return identity_id is not None

    async def verified_contact_id(self, customer_id: int) -> str | None:
        """返回已验证 WECOM_CONTACT 外部联系人编号。"""
        external_id = await self._session.scalar(
            select(CustomerIdentity.external_id)
            .where(
                CustomerIdentity.customer_id == customer_id,
                CustomerIdentity.provider
                == CustomerIdentityProvider.WECOM_CONTACT,
                CustomerIdentity.is_verified.is_(True),
            )
            .limit(1)
        )
        return str(external_id) if external_id is not None else None

    async def resolve_wecom_tag_ids(self, tag_ids: list[int]) -> list[str]:
        """把内部标签主键解析为非空企业微信标签编号。"""
        if not tag_ids:
            return []
        mapped_ids = (
            await self._session.scalars(
                select(CustomerTag.wecom_tag_id).where(
                    CustomerTag.id.in_(tag_ids),
                    CustomerTag.wecom_tag_id.is_not(None),
                )
            )
        ).all()
        return [
            str(mapped_id)
            for mapped_id in mapped_ids
            if mapped_id is not None
        ]

    async def mark_sync_completed(self, customer_id: int) -> None:
        """清除客户当前标签的待同步标记。"""
        links = list(
            (
                await self._session.scalars(
                    select(CustomerTagLink).where(
                        CustomerTagLink.customer_id == customer_id
                    )
                )
            ).all()
        )
        for link in links:
            link.sync_pending = False
            link.last_sync_error_code = None
        await self._session.flush()

    async def mark_sync_failed(
        self,
        customer_id: int,
        error_code: str,
    ) -> None:
        """保留客户当前标签待同步并只记录错误类型。"""
        links = list(
            (
                await self._session.scalars(
                    select(CustomerTagLink).where(
                        CustomerTagLink.customer_id == customer_id
                    )
                )
            ).all()
        )
        for link in links:
            link.sync_pending = True
            link.last_sync_error_code = error_code[:64]
        await self._session.flush()

    async def _is_test_account(self, customer_id: int) -> bool:
        """客户是否带启用中的「测试专用号」标签；清空测试数据只对这类客户开放。"""
        return await self._session.scalar(
            select(CustomerTagLink.tag_id)
            .join(CustomerTag, CustomerTag.id == CustomerTagLink.tag_id)
            .where(
                CustomerTagLink.customer_id == customer_id,
                CustomerTag.name == TEST_ACCOUNT_TAG,
                CustomerTag.is_active.is_(True),
            )
            .limit(1)
        ) is not None

    async def clear_test_customer_data(
        self, customer_id: int, administrator_id: int
    ) -> dict[str, int]:
        """清空测试号的聊天与订单，恢复会话初始状态；只允许带「测试专用号」标签的客户。

        用户要求（2026-09-29）：「把测试号的消息和订单清空，而且应该有个清空按钮」。
        清空：各会话消息的正文（行与编号保留作去重，见下）、客诉复核；从聊天提炼的记忆、
        记忆来源与长期摘要；名下订单；
        会话的住宿确认与人工模式复位。保留：客户档案与标签、任务（在任务页单独处理）
        和审计日志。锁住客户行后再核对标签，与合并客户等操作串行；由调用方事务提交。
        """
        customer = await self._session.scalar(
            select(Customer).where(Customer.id == customer_id).with_for_update()
        )
        if customer is None:
            raise CustomerNotFoundError("客户不存在")
        if not await self._is_test_account(customer_id):
            raise CustomerPermissionError("只能清空带「测试专用号」标签的客户")
        # 锁顺序（修复 Spec 2026-10-08 fix2 §2.6(6)，V9-R1）：客户行之后、改任何消息与转交
        # 之前，按会话编号升序取与 lock_activity 同款的会话行锁。处理一侧持会话锁期间不再锁
        # 客户行，因此不会死锁：处理先提交，清空随后清掉它新写的转交与派生内容；清空先提交，
        # 处理在等待后的来源复核处看到清空标记直接结束。
        conversation_ids = list(
            (
                await self._session.scalars(
                    select(Conversation.id)
                    .where(Conversation.customer_id == customer_id)
                    .order_by(Conversation.id)
                    .with_for_update()
                )
            ).all()
        )
        counts: dict[str, int] = {}

        async def remove(label: str, statement: Any) -> None:
            """执行一次批量删除并记下条数。"""
            result = await self._session.execute(
                statement.execution_options(synchronize_session=False)
            )
            counts[label] = int(getattr(result, "rowcount", 0) or 0)

        await remove("memory_events", delete(CustomerMemoryEvent).where(
            CustomerMemoryEvent.customer_id == customer_id))
        await remove("memory_items", delete(CustomerMemoryItem).where(
            CustomerMemoryItem.customer_id == customer_id))
        await remove("context_summaries", delete(CustomerContextSummary).where(
            CustomerContextSummary.customer_id == customer_id))
        if conversation_ids:
            await remove("complaint_reviews", delete(ComplaintReview).where(
                ComplaintReview.conversation_id.in_(conversation_ids)))
            # 消息行不能删：企业微信拉取按「消息编号是否已存在」去重，删了行，最近几天的
            # 历史消息会被当成新消息重新处理并回复（2026-09-29 清空测试号时实际发生：
            # 15 条旧消息重放，旧的「燃气味好重」触发紧急升级）。只抹正文并标记已清空，
            # 编号保留作去重；正文为空的消息本来就不进入模型上下文与追问话题。
            await remove("messages", update(Message).where(
                Message.conversation_id.in_(conversation_ids),
                Message.content.is_not(None),
            ).values(content=None, message_metadata={"cleared_by": "test_data_reset"}))
            # 转交记录清掉正文与草稿、改为已清空并换代；来源完成收据不含正文，保留，旧来源
            # 重放仍直接结束（Spec §2.6(6)）。
            counts["knowledge_referrals"] = await SQLAlchemyKnowledgeReferralRepository(
                self._session
            ).clear_for_conversations(conversation_ids)
            for conversation in (
                await self._session.scalars(
                    select(Conversation).where(Conversation.id.in_(conversation_ids))
                )
            ).all():
                conversation.stay_confirmation = None
                conversation.mode = ConversationMode.BOT_ACTIVE
                conversation.assigned_employee_id = None
        # 订单上挂着任务或门锁凭证发放时不删，避免破坏这些记录；测试号正常不会有。
        order_ids = list(
            (
                await self._session.scalars(
                    select(StayOrder.id).where(StayOrder.customer_id == customer_id)
                )
            ).all()
        )
        blocked = set(
            (
                await self._session.scalars(
                    select(BusinessTask.order_id).where(BusinessTask.order_id.in_(order_ids))
                )
            ).all()
        ) | set(
            (
                await self._session.scalars(
                    select(CredentialDelivery.order_id).where(
                        CredentialDelivery.order_id.in_(order_ids)
                    )
                )
            ).all()
        ) if order_ids else set()
        removable = [order_id for order_id in order_ids if order_id not in blocked]
        counts["stay_orders"] = 0
        if removable:
            await remove("stay_orders", delete(StayOrder).where(StayOrder.id.in_(removable)))
        counts["stay_orders_kept"] = len(order_ids) - len(removable)
        self._session.add(
            AuditLog(
                actor_employee_id=administrator_id,
                action="customer.test_data_cleared",
                target_type="customer",
                target_id=str(customer_id),
                details=counts,
            )
        )
        await self._session.flush()
        return counts

    async def merge_locked(
        self,
        suggestion_id: int,
        administrator_id: int,
    ) -> Customer:
        """按统一层级锁定管理员、客户和建议，并由外层事务处理提交或回滚。"""
        # 无锁权限复核避免未授权调用者通过异常差异探测建议状态。
        await self._require_admin_readonly(administrator_id)
        # 先无锁读取建议快照，避免为了取得客户编号而提前锁住建议行。
        snapshot = await self._session.scalar(
            select(CustomerMergeSuggestion).where(
                CustomerMergeSuggestion.id == suggestion_id
            )
        )
        if snapshot is None:
            raise CustomerNotFoundError("客户合并建议不存在")

        # 已接受建议只做权限复核和只读链解析，不再参与写路径的行锁竞争。
        if snapshot.status is CustomerMergeStatus.ACCEPTED:
            return await self._resolve_final_customer(
                snapshot.target_customer_id
            )
        if snapshot.status is not CustomerMergeStatus.PENDING:
            raise CustomerConflictError("客户合并建议已经结束")
        snapshot_id = snapshot.id
        snapshot_source_id = snapshot.source_customer_id
        snapshot_target_id = snapshot.target_customer_id

        administrator = await self._require_admin(administrator_id)
        locked_customers = list(
            (
                await self._session.scalars(
                    select(Customer)
                    .where(
                        Customer.id.in_(
                            [
                                snapshot_source_id,
                                snapshot_target_id,
                            ]
                        )
                    )
                    .order_by(Customer.id)
                    .with_for_update()
                )
            ).all()
        )
        customers_by_id = {
            customer.id: customer for customer in locked_customers
        }

        # 当前建议和所有涉及来源的待处理建议按主键升序一次锁齐。
        locked_suggestions = list(
            (
                await self._session.scalars(
                    select(CustomerMergeSuggestion)
                    .where(
                        (
                            CustomerMergeSuggestion.id
                            == snapshot_id
                        )
                        | (
                            (
                                (
                                    CustomerMergeSuggestion.source_customer_id
                                    == snapshot_source_id
                                )
                                | (
                                    CustomerMergeSuggestion.target_customer_id
                                    == snapshot_source_id
                                )
                            )
                            & (
                                CustomerMergeSuggestion.status
                                == CustomerMergeStatus.PENDING
                            )
                        )
                    )
                    .order_by(CustomerMergeSuggestion.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        suggestion = next(
            (
                item
                for item in locked_suggestions
                if item.id == snapshot_id
            ),
            None,
        )
        if suggestion is None:
            raise CustomerNotFoundError("客户合并建议不存在")
        if (
            suggestion.source_customer_id != snapshot_source_id
            or suggestion.target_customer_id != snapshot_target_id
        ):
            raise CustomerConflictError("客户合并建议已发生变化")
        if suggestion.status is CustomerMergeStatus.ACCEPTED:
            return await self._resolve_final_customer(
                suggestion.target_customer_id
            )
        if suggestion.status is not CustomerMergeStatus.PENDING:
            raise CustomerConflictError("客户合并建议已经结束")

        source = customers_by_id.get(suggestion.source_customer_id)
        target = customers_by_id.get(suggestion.target_customer_id)
        if target is None or target.merged_into_customer_id is not None:
            raise CustomerNotFoundError("目标客户不存在或已经合并")
        if source is None or source.merged_into_customer_id is not None:
            raise CustomerConflictError("来源客户已失效或已经合并")

        await self._session.execute(
            update(CustomerIdentity)
            .where(CustomerIdentity.customer_id == source.id)
            .values(customer_id=target.id)
        )
        await self._session.execute(
            update(Conversation)
            .where(Conversation.customer_id == source.id)
            .values(customer_id=target.id)
        )
        await self._session.execute(
            update(StayOrder)
            .where(StayOrder.customer_id == source.id)
            .values(customer_id=target.id)
        )
        await self._session.execute(
            update(BusinessTask)
            .where(BusinessTask.customer_id == source.id)
            .values(customer_id=target.id)
        )
        await self._merge_tag_links(source.id, target.id)
        await self._merge_customer_summaries(source.id, target.id)
        await self._merge_customer_memories(source.id, target.id)

        # 目标客户没有联系方式时才继承来源手机号（明文与密文），避免覆盖管理员已确认资料。
        if target.phone_ciphertext is None and source.phone_ciphertext is not None:
            target.phone_ciphertext = source.phone_ciphertext
            target.phone = source.phone
            target.phone_fingerprint = source.phone_fingerprint
        # 目标显示名始终保留；备注仅追加一次，重复确认会在上方直接返回。
        target.note = self._append_merged_text(
            target.note,
            source.note,
            limit=2000,
        )
        source.merged_into_customer_id = target.id
        suggestion.status = CustomerMergeStatus.ACCEPTED
        suggestion.reviewed_by = administrator.id
        suggestion.reviewed_at = datetime.now(UTC)
        self._close_source_pending_suggestions(
            locked_suggestions,
            suggestion.id,
            administrator.id,
            suggestion.reviewed_at,
        )
        self._session.add(
            AuditLog(
                actor_employee_id=administrator.id,
                action="customer_merge",
                target_type="customer",
                target_id=str(target.id),
                details={
                    "source_customer_id": source.id,
                    "target_customer_id": target.id,
                    "suggestion_id": suggestion.id,
                },
            )
        )
        await self._session.flush()
        return target

    async def _find_by_identity(
        self,
        provider: CustomerIdentityProvider,
        external_id: str,
    ) -> Customer | None:
        """按数据库唯一身份读取尚未被合并的正式客户。"""
        result = await self._session.scalars(
            select(Customer)
            .join(CustomerIdentity)
            .where(
                CustomerIdentity.provider == provider,
                CustomerIdentity.external_id == external_id,
                Customer.merged_into_customer_id.is_(None),
            )
        )
        return result.first()

    async def _merge_tag_links(
        self,
        source_customer_id: int,
        target_customer_id: int,
    ) -> None:
        """迁移来源标签，并删除目标客户已存在的重复标签关联。"""
        target_tag_ids = set(
            (
                await self._session.scalars(
                    select(CustomerTagLink.tag_id).where(
                        CustomerTagLink.customer_id == target_customer_id
                    )
                )
            ).all()
        )
        source_links = list(
            (
                await self._session.scalars(
                    select(CustomerTagLink).where(
                        CustomerTagLink.customer_id == source_customer_id
                    )
                )
            ).all()
        )
        for link in source_links:
            if link.tag_id in target_tag_ids:
                await self._session.delete(link)
                continue
            link.customer_id = target_customer_id
            target_tag_ids.add(link.tag_id)

    async def _merge_customer_summaries(
        self,
        source_customer_id: int,
        target_customer_id: int,
    ) -> None:
        """迁移或合并客户摘要，不触碰摘要所依据的原始消息。"""
        summaries = list(
            (
                await self._session.scalars(
                    select(CustomerContextSummary)
                    .where(
                        CustomerContextSummary.customer_id.in_(
                            [source_customer_id, target_customer_id]
                        )
                    )
                    .with_for_update()
                )
            ).all()
        )
        summaries_by_customer = {
            summary.customer_id: summary for summary in summaries
        }
        source = summaries_by_customer.get(source_customer_id)
        target = summaries_by_customer.get(target_customer_id)
        if source is None:
            return
        if target is None:
            # 即使没有目标摘要，也在迁移前统一执行长度和数量边界。
            source.short_summary = source.short_summary[:4000]
            source.long_summary = source.long_summary[:8000]
            source.unresolved_items = list(
                dict.fromkeys(source.unresolved_items)
            )[:20]
            source.customer_id = target_customer_id
            return

        target.short_summary = (
            self._append_merged_text(
                target.short_summary,
                source.short_summary,
                limit=4000,
            )
            or ""
        )
        target.long_summary = (
            self._append_merged_text(
                target.long_summary,
                source.long_summary,
                limit=8000,
            )
            or ""
        )
        # 目标待确认项优先，随后补充来源且稳定去重，最多保留二十项。
        target.unresolved_items = list(
            dict.fromkeys(
                [
                    *target.unresolved_items,
                    *source.unresolved_items,
                ]
            )
        )[:20]
        target.version = (target.version or 0) + 1
        await self._session.delete(source)

    async def _merge_customer_memories(
        self,
        source_customer_id: int,
        target_customer_id: int,
    ) -> None:
        """迁移来源记忆，并把同主题的不同有效陈述置为争议状态。"""
        memories = list(
            (
                await self._session.scalars(
                    select(CustomerMemoryItem)
                    .where(
                        CustomerMemoryItem.customer_id.in_(
                            [source_customer_id, target_customer_id]
                        )
                    )
                    .order_by(CustomerMemoryItem.id)
                    .with_for_update()
                )
            ).all()
        )
        for memory in memories:
            if memory.customer_id == source_customer_id:
                memory.customer_id = target_customer_id
        active_by_subject: dict[str, list[CustomerMemoryItem]] = {}
        for memory in memories:
            if memory.status is CustomerMemoryStatus.ACTIVE:
                active_by_subject.setdefault(memory.subject_key, []).append(memory)
        for same_subject in active_by_subject.values():
            statements = {"".join(item.statement.split()) for item in same_subject}
            if len(statements) <= 1:
                continue
            for memory in same_subject:
                memory.status = CustomerMemoryStatus.DISPUTED
                memory.status_reason = "客户合并后同主题存在冲突"

    @staticmethod
    def _close_source_pending_suggestions(
        locked_suggestions: list[CustomerMergeSuggestion],
        accepted_suggestion_id: int,
        administrator_id: int,
        reviewed_at: datetime,
    ) -> None:
        """只修改已经按主键升序锁定的其他未决建议。"""
        for suggestion in locked_suggestions:
            if (
                suggestion.id == accepted_suggestion_id
                or suggestion.status is not CustomerMergeStatus.PENDING
            ):
                continue
            suggestion.status = CustomerMergeStatus.REJECTED
            suggestion.reason = "source_customer_merged"
            suggestion.reviewed_by = administrator_id
            suggestion.reviewed_at = reviewed_at

    @staticmethod
    def _append_merged_text(
        target_text: str | None,
        source_text: str | None,
        *,
        limit: int,
    ) -> str | None:
        """在保留目标内容优先级的前提下追加来源档案文字并截断。"""
        if not source_text:
            return target_text[:limit] if target_text else None
        if not target_text:
            return source_text[:limit]
        merged = f"{target_text}\n\n来自合并档案：\n{source_text}"
        return merged[:limit]

    async def _resolve_final_customer(self, customer_id: int) -> Customer:
        """只读沿合并链解析当前最终客户，检测异常循环或断链。"""
        visited: set[int] = set()
        current_id = customer_id
        while current_id not in visited:
            visited.add(current_id)
            customer = await self._session.scalar(
                select(Customer)
                .where(Customer.id == current_id)
            )
            if customer is None:
                raise CustomerNotFoundError("客户合并链指向不存在的客户")
            if customer.merged_into_customer_id is None:
                return customer
            current_id = customer.merged_into_customer_id
        raise CustomerConflictError("客户合并链存在循环")

    async def _require_admin_readonly(
        self,
        administrator_id: int,
    ) -> Employee:
        """只读复核活动管理员，供已完成建议的幂等重放使用。"""
        administrator = await self._session.scalar(
            select(Employee)
            .where(Employee.id == administrator_id)
            .execution_options(populate_existing=True)
        )
        if (
            administrator is None
            or not administrator.is_active
            or administrator.role is not EmployeeRole.ADMIN
        ):
            raise CustomerPermissionError("只有管理员可以确认客户合并")
        return administrator

    async def _require_admin(self, administrator_id: int) -> Employee:
        """锁定并复核活动管理员，避免只依赖页面层权限。"""
        administrator = await self._session.scalar(
            select(Employee)
            .where(Employee.id == administrator_id)
            .with_for_update()
        )
        if (
            administrator is None
            or not administrator.is_active
            or administrator.role is not EmployeeRole.ADMIN
        ):
            raise CustomerPermissionError("只有管理员可以管理客户")
        return administrator

    def _add_customer_audit(
        self,
        administrator_id: int,
        action: str,
        customer_id: int,
        details: dict[str, object] | None = None,
    ) -> None:
        """登记只含内部编号和计数的客户审计，不复制客户正文。"""
        self._session.add(
            AuditLog(
                actor_employee_id=administrator_id,
                action=action,
                target_type="customer",
                target_id=str(customer_id),
                details={
                    "customer_id": customer_id,
                    **(details or {}),
                },
            )
        )
