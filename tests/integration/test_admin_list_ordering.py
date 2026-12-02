"""员工后台工作列表排序的判别性回归（Spec 2026-12-02 L1–L15，用户裁决 D1–D7 全取推荐）。

每个用例的主键顺序都故意与期望业务次序相反：排序表达式失效（例如枚举 CASE 写成
映射式、全部落进默认档）时只剩编号决胜，用例必然失败。时间列一律显式写入，
不依赖数据库默认值的先后。
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from homestay_bot.domain.enums import (
    ApprovalStatus,
    BusinessTaskStatus,
    BusinessTaskType,
    ComplaintReviewStatus,
    CredentialDeliveryStatus,
    CustomerMemoryCategory,
    CustomerMemoryEvidenceType,
    CustomerMemoryStatus,
    CustomerMergeStatus,
    EmployeeRole,
    KnowledgeCandidateStatus,
    KnowledgeReferralStatus,
    MessageOrigin,
    ReminderStatus,
    ReminderType,
)
from homestay_bot.domain.models import (
    BookingApproval,
    BusinessTask,
    ComplaintReview,
    Conversation,
    CredentialDelivery,
    Customer,
    CustomerMemoryItem,
    CustomerMergeSuggestion,
    Employee,
    KnowledgeCandidate,
    KnowledgeEntry,
    KnowledgeReferral,
    LifecycleReminder,
    Message,
    PropertyProfile,
    RoomCredential,
    StayOrder,
)
from homestay_bot.repositories.admin_operations import SQLAlchemyAdminOperationsRepository
from homestay_bot.repositories.complaints import SQLAlchemyComplaintRepository
from homestay_bot.repositories.customers import SQLAlchemyCustomerRepository
from homestay_bot.repositories.knowledge_referrals import SQLAlchemyKnowledgeReferralRepository
from homestay_bot.repositories.operations import SQLAlchemyOperationsRepository
from homestay_bot.routes.knowledge import KnowledgeAdminService
from homestay_bot.services.admin_operations_service import AdminOperationsService
from homestay_bot.services.approval_page_service import ApprovalPageService
from homestay_bot.services.customer_admin_service import CustomerListFilters
from homestay_bot.services.property_admin_service import PropertyAdminService
from homestay_bot.services.sensitive_data import SensitiveDataCipher

# 固定基准时间：周一 09:00 UTC，样例里的「周几」都相对它计算。
MONDAY = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def _day(offset: int) -> datetime:
    """返回基准周一之后第 offset 天的同一时刻。"""
    return MONDAY + timedelta(days=offset)


async def _conversation(session: AsyncSession, customer: Customer | None, key: str) -> Conversation:
    """建一条会话；客户可空，用于不关心客户归属的客诉、审批、资料核实样例。"""
    conversation = Conversation(
        open_kfid="kf",
        external_userid=f"user-{key}",
        customer_id=customer.id if customer is not None else None,
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def _complaint(
    session: AsyncSession,
    conversation: Conversation,
    key: str,
    *,
    status: ComplaintReviewStatus,
    risk: str,
    created: datetime,
) -> ComplaintReview:
    """建一条指定状态、风险和建单时间的客诉；更新时间与建单相反，防止误用。"""
    review = ComplaintReview(
        conversation_id=conversation.id,
        source_message_id=f"src-{key}",
        reason="设施问题",
        risk_level=risk,
        status=status,
        created_at=created,
        updated_at=MONDAY + timedelta(days=30) - (created - MONDAY),
    )
    session.add(review)
    await session.flush()
    return review


async def _property(session: AsyncSession, title: str, *, active: bool = True) -> PropertyProfile:
    """建一间房源；房源编号来自百居易、不自增，按已有数量顺延手工指定。"""
    existing = await session.scalar(select(func.count(PropertyProfile.id)))
    profile = PropertyProfile(id=1000 + int(existing or 0), title=title, is_active=active)
    session.add(profile)
    await session.flush()
    return profile


async def _order(session: AsyncSession, profile: PropertyProfile, key: str) -> StayOrder:
    """建一张有效订单，供入住提醒、凭证投递挂靠。"""
    order = StayOrder(
        hostex_reservation_code=f"R-{key}",
        stay_code=f"S-{key}",
        property_id=profile.id,
        check_in_date=date(2026, 12, 5),
        check_out_date=date(2026, 12, 6),
        status="accepted",
    )
    session.add(order)
    await session.flush()
    return order


def _task(
    status: BusinessTaskStatus,
    *,
    service_date: date | None,
    **values: object,
) -> BusinessTask:
    """构造一条业务任务，其余字段按需覆盖。

    除待确认、已取消、已失效外，数据库约束要求任务带房源和服务日，调用方负责传入。
    """
    return BusinessTask(
        task_type=BusinessTaskType.CLEANING,
        status=status,
        description="保洁",
        service_date=service_date,
        **values,
    )


# ---------------------------------------------------------------- L2 / L10 客诉


async def _complaint_trio(session: AsyncSession) -> dict[str, int]:
    """Codex S1 双入口样例：已退回最早建单、一般投递失败、严重待复核最晚建单。

    编号顺序（已退回 < 投递失败 < 待复核）与期望顺序相反。
    """
    conversation = await _conversation(session, None, "trio")
    returned = await _complaint(
        session, conversation, "returned",
        status=ComplaintReviewStatus.RETURNED, risk="critical", created=_day(0),
    )
    failed = await _complaint(
        session, conversation, "failed",
        status=ComplaintReviewStatus.DELIVERY_FAILED, risk="normal", created=_day(1),
    )
    review = await _complaint(
        session, conversation, "review",
        status=ComplaintReviewStatus.READY_FOR_REVIEW, risk="critical", created=_day(2),
    )
    return {"returned": returned.id, "failed": failed.id, "review": review.id}


@pytest.mark.asyncio
async def test_complaint_list_and_attention_share_the_same_work_order(sqlite_factory) -> None:
    """投诉处理页与待我关注对同一批客诉给出相同次序：严重待复核 → 一般投递失败 → 已退回。"""
    async with sqlite_factory() as session:
        ids = await _complaint_trio(session)
        await session.commit()
        listed = await SQLAlchemyComplaintRepository(session).list_open(offset=0, limit=50)
        records = await SQLAlchemyAdminOperationsRepository(session).list_attention()

    expected = [ids["review"], ids["failed"], ids["returned"]]
    assert [review.id for review in listed] == expected
    attention = AdminOperationsService._attention_items(records)
    assert [item.record_id for item in attention if item.kind == "complaint"] == expected


@pytest.mark.asyncio
async def test_complaint_groups_risk_tiers_and_fifo(sqlite_factory) -> None:
    """可处理组在等系统组前；「待核实」与高同档，同档由建单时间决胜；已排队发送最后。"""
    async with sqlite_factory() as session:
        conversation = await _conversation(session, None, "tiers")
        queued = await _complaint(
            session, conversation, "queued",
            status=ComplaintReviewStatus.SEND_QUEUED, risk="critical", created=_day(0),
        )
        pending = await _complaint(
            session, conversation, "pending",
            status=ComplaintReviewStatus.PENDING_ANALYSIS, risk="critical", created=_day(0),
        )
        normal_review = await _complaint(
            session, conversation, "normal",
            status=ComplaintReviewStatus.EDITING, risk="normal", created=_day(0),
        )
        # 「待核实」建单更早，与高同档时应排在高前面；若被当成严重或一般都会错位。
        high_review = await _complaint(
            session, conversation, "high",
            status=ComplaintReviewStatus.READY_FOR_REVIEW, risk="high", created=_day(3),
        )
        unknown_review = await _complaint(
            session, conversation, "unknown",
            status=ComplaintReviewStatus.READY_FOR_REVIEW, risk="odd-value", created=_day(2),
        )
        critical_review = await _complaint(
            session, conversation, "critical",
            status=ComplaintReviewStatus.READY_FOR_REVIEW, risk="critical", created=_day(4),
        )
        await session.commit()
        listed = await SQLAlchemyComplaintRepository(session).list_open(offset=0, limit=50)

    assert [review.id for review in listed] == [
        critical_review.id,
        unknown_review.id,
        high_review.id,
        normal_review.id,
        pending.id,
        queued.id,
    ]


# ---------------------------------------------------------------- L10 待我关注


@pytest.mark.asyncio
async def test_attention_orders_kinds_and_groups_by_earliest_wait(sqlite_factory) -> None:
    """类别次序固定；归并卡片按组内最早等待起点排，但展示组内最新时间和全组编号。

    凭证：甲房周一、周五两条，乙房周三一条 → 甲房在前，卡片显示周五。
    提醒：甲周一建、周五转人工，乙周二建、周三转人工，丙周四建、未记转人工时间
    （历史数据，回退建单时间）→ 乙、丙、甲。
    """
    async with sqlite_factory() as session:
        room_b = await _property(session, "乙房")
        room_a = await _property(session, "甲房")
        room_c = await _property(session, "丙房")
        merge_source = Customer(display_name="甲")
        merge_target = Customer(display_name="乙")
        session.add_all([merge_source, merge_target])
        await session.flush()
        # 合并建议编号最小、更新最新：旧的「按更新时间倒序」会把它排第一。
        session.add(
            CustomerMergeSuggestion(
                source_customer_id=merge_source.id,
                target_customer_id=merge_target.id,
                reason="同名",
                status=CustomerMergeStatus.PENDING,
                created_at=_day(0),
                updated_at=_day(20),
            )
        )
        credentials = {}
        for room in (room_b, room_a):
            credential = RoomCredential(
                property_id=room.id,
                version=1,
                password_ciphertext=b"x",
                guide_ciphertext=b"x",
                qr_file_id="x",
            )
            session.add(credential)
            await session.flush()
            credentials[room.id] = credential
        deliveries = []
        for room, created in ((room_b, _day(2)), (room_a, _day(4)), (room_a, _day(0))):
            order = await _order(session, room, f"cred-{room.id}-{created.day}")
            delivery = CredentialDelivery(
                order_id=order.id,
                credential_id=credentials[room.id].id,
                status=CredentialDeliveryStatus.MANUAL_FOLLOWUP,
                created_at=created,
                updated_at=created,
            )
            session.add(delivery)
            await session.flush()
            deliveries.append(delivery)
        reminder_ids = {}
        for room, created, manual in (
            (room_a, _day(0), _day(4)),
            (room_b, _day(1), _day(2)),
            (room_c, _day(3), None),
        ):
            order = await _order(session, room, f"rem-{room.id}")
            reminder = LifecycleReminder(
                order_id=order.id,
                reminder_type=ReminderType.PRE_ARRIVAL,
                scheduled_local_date=date(2026, 12, 4),
                scheduled_at=created,
                status=ReminderStatus.MANUAL_FOLLOWUP,
                manual_followup_at=manual,
                created_at=created,
                updated_at=manual or created,
            )
            session.add(reminder)
            await session.flush()
            reminder_ids[room.title] = reminder.id
        session.add(
            _task(
                BusinessTaskStatus.PENDING_CONFIRMATION,
                service_date=None,
                property_id=room_a.id,
                created_at=_day(0),
                updated_at=_day(0),
            )
        )
        conversation = await _conversation(session, None, "attention")
        complaint = await _complaint(
            session, conversation, "attention",
            status=ComplaintReviewStatus.READY_FOR_REVIEW, risk="normal", created=_day(5),
        )
        await session.commit()
        records = await SQLAlchemyAdminOperationsRepository(session).list_attention()

    items = AdminOperationsService._attention_items(records)
    assert [item.kind for item in items] == [
        "complaint",
        "credential",
        "credential",
        "reminder",
        "reminder",
        "reminder",
        "task",
        "customer_merge",
    ]
    assert items[0].record_id == complaint.id
    credential_cards = [item for item in items if item.kind == "credential"]
    assert [card.room_title for card in credential_cards] == ["甲房", "乙房"]
    room_a_card = credential_cards[0]
    assert room_a_card.related_count == 2
    assert set(room_a_card.record_ids) == {deliveries[1].id, deliveries[2].id}
    # 展示时间仍是组内最新的那条（周五），排序却按最早的周一。
    assert room_a_card.updated_at.replace(tzinfo=UTC) == _day(4)
    reminder_cards = [item for item in items if item.kind == "reminder"]
    assert [card.record_id for card in reminder_cards] == [
        reminder_ids["乙房"],
        reminder_ids["丙房"],
        reminder_ids["甲房"],
    ]


# ---------------------------------------------------------------- L1 / L1b 客户


async def _guest_message(
    session: AsyncSession,
    conversation: Conversation,
    key: str,
    sent_at: datetime,
    *,
    origin: MessageOrigin = MessageOrigin.GUEST,
    cleared: bool = False,
) -> None:
    """写一条消息；cleared 模拟测试数据重置留下的空行。"""
    session.add(
        Message(
            conversation_id=conversation.id,
            external_message_id=f"msg-{key}",
            origin=origin,
            message_type="text",
            content=None if cleared else "你好",
            message_metadata={"cleared_by": "test_data_reset"} if cleared else {},
            sent_at=sent_at,
        )
    )


@pytest.mark.asyncio
async def test_customer_main_list_puts_open_work_first_then_latest_guest_message(
    sqlite_factory,
) -> None:
    """主列表：有开放任务或未结客诉的在前；组内按最近客人来信；员工发言和已清空不算活动。"""
    async with sqlite_factory() as session:
        # 编号顺序与期望相反；主档更新时间也按旧序的反方向写，防止旧排序碰巧通过。
        silent = Customer(display_name="只有订单", updated_at=_day(30))
        staff_only = Customer(display_name="只有员工发言", updated_at=_day(29))
        cleared = Customer(display_name="来信已清空", updated_at=_day(28))
        older_guest = Customer(display_name="周一来信", updated_at=_day(27))
        recent_guest = Customer(display_name="周三来信", updated_at=_day(26))
        with_task = Customer(display_name="有开放任务", updated_at=_day(1))
        with_complaint = Customer(display_name="有未结客诉", updated_at=_day(0))
        session.add_all(
            [silent, staff_only, cleared, older_guest, recent_guest, with_task, with_complaint]
        )
        await session.flush()
        staff_conversation = await _conversation(session, staff_only, "staff")
        await _guest_message(
            session, staff_conversation, "staff", _day(6), origin=MessageOrigin.SERVICER
        )
        cleared_conversation = await _conversation(session, cleared, "cleared")
        await _guest_message(session, cleared_conversation, "cleared", _day(6), cleared=True)
        older_conversation = await _conversation(session, older_guest, "older")
        await _guest_message(session, older_conversation, "older", _day(0))
        # 同一客户多会话：取全部会话里最近的一条。
        recent_first = await _conversation(session, recent_guest, "recent-1")
        recent_second = await _conversation(session, recent_guest, "recent-2")
        await _guest_message(session, recent_first, "recent-1", _day(-5))
        await _guest_message(session, recent_second, "recent-2", _day(2))
        await _guest_message(
            session, recent_second, "recent-bot", _day(9), origin=MessageOrigin.BOT
        )
        session.add(
            _task(
                BusinessTaskStatus.ASSIGNED,
                service_date=date(2026, 12, 3),
                customer_id=with_task.id,
                property_id=(await _property(session, "客户房")).id,
            )
        )
        complaint_conversation = await _conversation(session, with_complaint, "complaint")
        await _guest_message(session, complaint_conversation, "complaint", _day(1))
        await _complaint(
            session, complaint_conversation, "customer",
            status=ComplaintReviewStatus.READY_FOR_REVIEW, risk="normal", created=_day(1),
        )
        await session.commit()
        repository = SQLAlchemyCustomerRepository(session)
        prioritized = await repository.list_customers(
            None, offset=0, limit=50, prioritized=True
        )
        legacy = await repository.list_customers(None, offset=0, limit=50)

    assert [customer.display_name for customer in prioritized] == [
        "有未结客诉",  # 提升组，有来信
        "有开放任务",  # 提升组，无来信 → 组末
        "周三来信",
        "周一来信",
        "来信已清空",  # 以下都没有有效客人来信，按编号倒序
        "只有员工发言",
        "只有订单",
    ]
    # 默认（合并对象搜索）保持旧序：主档更新时间倒序。
    assert [customer.display_name for customer in legacy][:2] == ["只有订单", "只有员工发言"]


@pytest.mark.asyncio
async def test_customer_pages_split_cleanly_at_the_50_51_boundary(sqlite_factory) -> None:
    """数据不变时，同排序键的客户翻页不重不漏（R0），第 51 条落在第二页。"""
    async with sqlite_factory() as session:
        session.add_all(Customer(display_name=f"客户{index:02d}") for index in range(52))
        await session.commit()
        repository = SQLAlchemyCustomerRepository(session)
        first = await repository.list_customers(None, offset=0, limit=51, prioritized=True)
        second = await repository.list_customers(None, offset=50, limit=51, prioritized=True)

    first_ids = [customer.id for customer in first[:50]]
    second_ids = [customer.id for customer in second]
    assert len(first) == 51
    assert first[50].id == second_ids[0]
    assert len(set(first_ids) | set(second_ids)) == 52
    assert not set(first_ids) & set(second_ids)


@pytest.mark.asyncio
async def test_merge_search_visible_set_keeps_legacy_order(sqlite_factory) -> None:
    """合并对象搜索只取前 50：命中超过 50 人时，可见集合仍按主档更新时间（R2 兼容保护）。

    一位「最近改过主档、但没有来信」的客户在旧序排第一、在新序排最后；它必须仍能
    出现在合并搜索里，而一位「来信最新、主档最旧」的客户在旧序被挤出前 50。
    """
    async with sqlite_factory() as session:
        edited = Customer(display_name="王 最近改档", updated_at=_day(10))
        session.add(edited)
        chatty = Customer(display_name="王 刚来信", updated_at=_day(-10))
        session.add(chatty)
        session.add_all(
            Customer(display_name=f"王 {index:02d}", updated_at=_day(0)) for index in range(50)
        )
        await session.flush()
        conversation = await _conversation(session, chatty, "chatty")
        await _guest_message(session, conversation, "chatty", _day(5))
        await session.commit()
        repository = SQLAlchemyCustomerRepository(session)
        merge_visible = await repository.list_customers("王", offset=0, limit=50)
        main_first_page = await repository.list_customers(
            CustomerListFilters(query="王"), offset=0, limit=50, prioritized=True
        )

    merge_names = {customer.display_name for customer in merge_visible}
    assert "王 最近改档" in merge_names
    assert "王 刚来信" not in merge_names
    assert main_first_page[0].display_name == "王 刚来信"


# ---------------------------------------------------------------- L12–L15 客户详情


@pytest.mark.asyncio
async def test_customer_detail_tabs_put_open_work_and_review_first(sqlite_factory) -> None:
    """详情页签：开放任务、未结客诉、待复核记忆在前；合并建议有编号平局键。"""
    async with sqlite_factory() as session:
        customer = Customer(display_name="详情")
        other = Customer(display_name="另一位")
        session.add_all([customer, other])
        await session.flush()
        room = await _property(session, "详情房")
        done = _task(
            BusinessTaskStatus.COMPLETED,
            service_date=date(2026, 12, 9),
            customer_id=customer.id,
            property_id=room.id,
        )
        undated = _task(
            BusinessTaskStatus.PENDING_CONFIRMATION, service_date=None, customer_id=customer.id
        )
        dated = _task(
            BusinessTaskStatus.ASSIGNED,
            service_date=date(2026, 12, 1),
            customer_id=customer.id,
            property_id=room.id,
        )
        session.add_all([done, undated, dated])
        conversation = await _conversation(session, customer, "detail")
        sent = await _complaint(
            session, conversation, "sent",
            status=ComplaintReviewStatus.SENT, risk="normal", created=_day(0),
        )
        sent.updated_at = _day(40)
        open_review = await _complaint(
            session, conversation, "open",
            status=ComplaintReviewStatus.EDITING, risk="normal", created=_day(0),
        )
        open_review.updated_at = _day(1)
        memories = {}
        for status in (
            CustomerMemoryStatus.STALE,
            CustomerMemoryStatus.ACTIVE,
            CustomerMemoryStatus.DISPUTED,
        ):
            item = CustomerMemoryItem(
                customer_id=customer.id,
                subject_key=f"pref.{status.value}",
                category=CustomerMemoryCategory.PREFERENCE,
                statement=status.value,
                evidence_type=CustomerMemoryEvidenceType.USER_EXPLICIT,
                confidence=0.9,
                status=status,
                review_at=_day(60),
                expires_at=_day(90),
                updated_at=_day(0),
            )
            session.add(item)
            memories[status] = item
        suggestions = [
            CustomerMergeSuggestion(
                source_customer_id=customer.id,
                target_customer_id=other.id,
                reason=f"同名{index}",
                status=CustomerMergeStatus.PENDING,
                created_at=_day(0),
            )
            for index in range(2)
        ]
        session.add_all(suggestions)
        await session.commit()
        repository = SQLAlchemyCustomerRepository(session)
        service_tab = await repository.customer_detail(customer.id, tab="service")
        memory_tab = await repository.customer_detail(customer.id, tab="memory")
        governance = await repository.customer_detail(customer.id, tab="governance")

    assert [row["id"] for row in service_tab["tasks"]] == [dated.id, undated.id, done.id]
    assert [row["id"] for row in service_tab["complaints"]] == [open_review.id, sent.id]
    assert [item.status for item in memory_tab["memories"]] == [
        CustomerMemoryStatus.DISPUTED,
        CustomerMemoryStatus.ACTIVE,
        CustomerMemoryStatus.STALE,
    ]
    assert [item.id for item in governance["merge_suggestions"]] == [
        suggestions[1].id,
        suggestions[0].id,
    ]


# ---------------------------------------------------------------- L3–L5 任务


@pytest.mark.asyncio
async def test_open_tasks_order_same_day_by_role(sqlite_factory) -> None:
    """同一服务日：管理员先看待调度的，执行人优先收尾（D7）；无日期仍最前。"""
    async with sqlite_factory() as session:
        worker = Employee(wecom_userid="worker", name="保洁", role=EmployeeRole.STAFF)
        session.add(worker)
        await session.flush()
        same_day = date(2026, 12, 3)
        room = await _property(session, "任务房")
        mine = {"assigned_employee_id": worker.id, "property_id": room.id}
        # 编号顺序与两种角色的期望都不同。
        assigned = _task(BusinessTaskStatus.ASSIGNED, service_date=same_day, **mine)
        inspection = _task(BusinessTaskStatus.PENDING_INSPECTION, service_date=same_day, **mine)
        progress = _task(BusinessTaskStatus.IN_PROGRESS, service_date=same_day, **mine)
        unassigned = _task(
            BusinessTaskStatus.PENDING_ASSIGNMENT, service_date=same_day, property_id=room.id
        )
        undated = _task(BusinessTaskStatus.PENDING_CONFIRMATION, service_date=None)
        session.add_all([assigned, inspection, progress, unassigned, undated])
        await session.commit()
        repository = SQLAlchemyOperationsRepository(session)
        admin_view = await repository.list_all_open(offset=0, limit=50)
        worker_view = await repository.list_assigned_open(worker.id, offset=0, limit=50)

    assert [task.id for task in admin_view] == [
        undated.id,
        unassigned.id,
        inspection.id,
        progress.id,
        assigned.id,
    ]
    assert [task.id for task in worker_view] == [progress.id, inspection.id, assigned.id]


@pytest.mark.asyncio
async def test_task_history_views_show_most_recently_closed_first(sqlite_factory) -> None:
    """归档视图（含同时筛终态）按归档时间倒序；只筛终态按关闭时间倒序；开放状态值仍走服务日。"""
    async with sqlite_factory() as session:
        worker = Employee(wecom_userid="worker", name="保洁", role=EmployeeRole.STAFF)
        session.add(worker)
        await session.flush()
        room = await _property(session, "历史房")
        old_service_recent_close = _task(
            BusinessTaskStatus.COMPLETED,
            service_date=date(2026, 11, 1),
            assigned_employee_id=worker.id,
            property_id=room.id,
            closed_at=_day(3),
            archived_at=_day(1),
        )
        new_service_old_close = _task(
            BusinessTaskStatus.COMPLETED,
            service_date=date(2026, 11, 20),
            assigned_employee_id=worker.id,
            property_id=room.id,
            closed_at=_day(0),
            archived_at=_day(4),
        )
        session.add_all([old_service_recent_close, new_service_old_close])
        await session.commit()
        repository = SQLAlchemyOperationsRepository(session)
        archived = await repository.list_all_open(
            offset=0, limit=50, archived=True, status=BusinessTaskStatus.COMPLETED
        )
        admin_closed = await repository.list_all_open(
            offset=0, limit=50, status=BusinessTaskStatus.COMPLETED
        )
        worker_closed = await repository.list_assigned_open(
            worker.id, offset=0, limit=50, status=BusinessTaskStatus.COMPLETED
        )

    assert [task.id for task in archived] == [new_service_old_close.id, old_service_recent_close.id]
    # 两条都已归档，未选归档的管理员终态视图看不到；执行人视图不按归档过滤。
    assert admin_closed == []
    assert [task.id for task in worker_closed] == [
        old_service_recent_close.id,
        new_service_old_close.id,
    ]


# ---------------------------------------------------------------- L6 审批


class _PlainSensitive:
    """审批列表只需要姓名与备注占位，不在本测试里解密。"""

    @staticmethod
    def read(approval: BookingApproval) -> SimpleNamespace:
        """返回固定的明文占位。"""
        return SimpleNamespace(guest_name="客人", special_requests=None)


@pytest.mark.asyncio
async def test_approvals_put_review_first_then_nearest_check_in(sqlite_factory) -> None:
    """需复核/冲突 → 待审批 → 创建中；同组入住近的在前，同一天先提交的先审。"""
    async with sqlite_factory() as session:
        conversation = await _conversation(session, None, "approval")
        rows = {}
        for key, status, check_in, created in (
            ("creating", ApprovalStatus.CREATING, date(2026, 12, 2), _day(0)),
            ("pending-late", ApprovalStatus.PENDING, date(2026, 12, 3), _day(0)),
            ("pending-same-day-later", ApprovalStatus.PENDING, date(2026, 12, 2), _day(2)),
            ("pending-same-day-earlier", ApprovalStatus.PENDING, date(2026, 12, 2), _day(1)),
            ("conflict", ApprovalStatus.CONFLICT, date(2026, 12, 9), _day(0)),
            ("review", ApprovalStatus.NEEDS_REVIEW, date(2026, 12, 8), _day(0)),
        ):
            approval = BookingApproval(
                approval_code=key,
                conversation_id=conversation.id,
                check_in_date=check_in,
                check_out_date=check_in + timedelta(days=1),
                number_of_guests=2,
                room_type_preference="大床房",
                status=status,
                created_at=created,
            )
            session.add(approval)
            await session.flush()
            rows[key] = approval.id
        await session.commit()
        service = ApprovalPageService(
            session=session,
            hostex=None,  # type: ignore[arg-type]
            booking=None,  # type: ignore[arg-type]
            sensitive_data=_PlainSensitive(),  # type: ignore[arg-type]
        )
        listed = await service.list_pending(offset=0, limit=50)

    assert [view.approval_code for view in listed] == [
        "review",
        "conflict",
        "pending-same-day-earlier",
        "pending-same-day-later",
        "pending-late",
        "creating",
    ]


# ---------------------------------------------------------------- L7 / L8 知识


@pytest.mark.asyncio
async def test_knowledge_entries_enabled_then_category_then_recent(sqlite_factory) -> None:
    """启用在前；同分类挨在一起；分类内最近更新的在前（D3）。"""
    async with sqlite_factory() as session:
        entries = {}
        for key, enabled, category, updated in (
            ("disabled", False, "a", _day(9)),
            ("b-old", True, "b", _day(0)),
            ("a-old", True, "a", _day(1)),
            ("b-new", True, "b", _day(5)),
            ("a-new", True, "a", _day(6)),
        ):
            entry = KnowledgeEntry(
                category=category,
                question_zh=key,
                answer_zh="答",
                question_en=key,
                answer_en="a",
                is_enabled=enabled,
                updated_at=updated,
            )
            session.add(entry)
            entries[key] = entry
        await session.commit()
        listed = await KnowledgeAdminService(session).list_all(offset=0, limit=50)

    assert [entry.question_zh for entry in listed] == [
        "a-new",
        "a-old",
        "b-new",
        "b-old",
        "disabled",
    ]


@pytest.mark.asyncio
async def test_knowledge_candidates_by_occurrences_then_recent_nulls_last(sqlite_factory) -> None:
    """问得多的先审；同次数按最近出现，没有出现时间的写死排最后。"""
    async with sqlite_factory() as session:
        for key, total, seen in (
            ("never-seen", 3, None),
            ("seen-old", 3, _day(0)),
            ("seen-new", 3, _day(5)),
            ("frequent", 9, _day(-30)),
        ):
            session.add(
                KnowledgeCandidate(
                    canonical_key=key,
                    canonical_question=key,
                    category="faq",
                    status=KnowledgeCandidateStatus.OPEN,
                    total_occurrences=total,
                    last_seen_at=seen,
                )
            )
        await session.commit()
        listed = await KnowledgeAdminService(session).list_candidates(offset=0, limit=50)

    assert [candidate.canonical_key for candidate in listed] == [
        "frequent",
        "seen-new",
        "seen-old",
        "never-seen",
    ]


# ---------------------------------------------------------------- L9 资料核实


@pytest.mark.asyncio
async def test_referrals_wait_for_people_first_and_fifo_within_status(sqlite_factory) -> None:
    """开放组：等人处理 → 待处理 → 整理中；同状态等得最久在前（Codex S2 甲乙丙样例）。

    甲乙丙于周一、二、三创建，周四、六、五更新：建单升序得甲乙丙；
    误用更新倒序得乙丙甲，误用建单倒序得丙乙甲。结束组保持建单倒序。
    """
    async with sqlite_factory() as session:
        conversation = await _conversation(session, None, "referral")
        rows = {}
        for key, status, created, updated in (
            ("closed-old", KnowledgeReferralStatus.CLOSED, _day(-9), _day(-9)),
            ("closed-new", KnowledgeReferralStatus.CLOSED, _day(-2), _day(-2)),
            ("drafting", KnowledgeReferralStatus.DRAFTING, _day(-8), _day(-8)),
            ("pending", KnowledgeReferralStatus.PENDING, _day(-7), _day(-7)),
            ("丙", KnowledgeReferralStatus.DRAFTED, _day(2), _day(4)),
            ("乙", KnowledgeReferralStatus.NO_ANSWER, _day(1), _day(5)),
            ("甲", KnowledgeReferralStatus.DRAFTED, _day(0), _day(3)),
        ):
            referral = KnowledgeReferral(
                conversation_id=conversation.id,
                source_message_id=f"src-{key}",
                unit_id=key,
                plan_item_id=1,
                status=status,
                created_at=created,
                updated_at=updated,
            )
            session.add(referral)
            await session.flush()
            rows[referral.id] = key
        await session.commit()
        listed = await SQLAlchemyKnowledgeReferralRepository(session).list_recent()

    assert [rows[referral.id] for referral in listed] == [
        "甲",
        "乙",
        "丙",
        "pending",
        "drafting",
        "closed-new",
        "closed-old",
    ]


# ---------------------------------------------------------------- L11 房源


@pytest.mark.asyncio
async def test_properties_active_first_then_title(sqlite_factory) -> None:
    """在用房源在前、停用沉底，再按房名。"""
    async with sqlite_factory() as session:
        await _property(session, "A 停用", active=False)
        await _property(session, "C 在用")
        await _property(session, "B 在用")
        admin = Employee(wecom_userid="admin", name="管理员", role=EmployeeRole.ADMIN)
        session.add(admin)
        await session.commit()
        service = PropertyAdminService(
            session, SensitiveDataCipher(Fernet.generate_key().decode())
        )
        listed = await service.list_all(admin)

    assert [item.title for item in listed] == ["B 在用", "C 在用", "A 停用"]
