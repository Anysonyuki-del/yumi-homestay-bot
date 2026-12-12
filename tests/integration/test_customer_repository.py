from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    BusinessTaskType,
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
    Base,
    BusinessTask,
    Conversation,
    Customer,
    CustomerContextSummary,
    CustomerIdentity,
    CustomerMemoryEvent,
    CustomerMemoryItem,
    CustomerMergeSuggestion,
    CustomerTag,
    CustomerTagLink,
    Employee,
    Message,
    PropertyProfile,
    StayOrder,
)
from homestay_bot.repositories.customers import SQLAlchemyCustomerRepository
from homestay_bot.services.customer_admin_service import CustomerListFilters
from homestay_bot.services.customer_errors import CustomerConflictError
from homestay_bot.services.customer_service import CustomerService
from homestay_bot.services.message_service import IncomingMessage
from homestay_bot.services.sensitive_data import SensitiveDataCipher


class _RecordedScalarResult:
    """为锁语句测试返回固定客户集合。"""

    def __init__(self, values: list[object]) -> None:
        """保存即将由 all() 返回的对象。"""
        self._values = values

    def all(self) -> list[object]:
        """返回固定查询结果。"""
        return self._values


class _RecordingMergeSession:
    """记录仓储发出的查询，并提供创建建议所需最小会话行为。"""

    def __init__(self) -> None:
        """构造管理员、两个客户及语句记录容器。"""
        self.administrator = SimpleNamespace(
            id=1,
            role=EmployeeRole.ADMIN,
            is_active=True,
        )
        self.customers = [
            SimpleNamespace(id=7, merged_into_customer_id=None),
            SimpleNamespace(id=8, merged_into_customer_id=None),
        ]
        self.scalar_statements: list[object] = []
        self.scalars_statements: list[object] = []
        self.added: list[object] = []

    async def scalar(self, statement):
        """依次返回管理员和不存在的同方向建议。"""
        self.scalar_statements.append(statement)
        if len(self.scalar_statements) == 1:
            return self.administrator
        return None

    async def scalars(self, statement):
        """记录客户锁查询并返回两个有效客户。"""
        self.scalars_statements.append(statement)
        return _RecordedScalarResult(self.customers)

    def add(self, value) -> None:
        """记录新增建议或审计对象。"""
        self.added.append(value)

    async def flush(self) -> None:
        """模拟数据库为新建议生成主键。"""
        for value in self.added:
            if isinstance(value, CustomerMergeSuggestion) and value.id is None:
                value.id = 41


class _StopAfterSuggestionLocks(RuntimeError):
    """表示锁序测试已记录到建议锁，无需继续执行合并写入。"""


class _RecordingMergeLockSession:
    """记录确认合并路径的加锁实体和客户锁顺序。"""

    def __init__(self, source_id: int, target_id: int) -> None:
        """按指定方向构造建议快照与两个客户。"""
        self.administrator = SimpleNamespace(
            id=1,
            role=EmployeeRole.ADMIN,
            is_active=True,
        )
        self.suggestion = SimpleNamespace(
            id=31,
            source_customer_id=source_id,
            target_customer_id=target_id,
            status=CustomerMergeStatus.PENDING,
        )
        self.customers = [
            SimpleNamespace(id=customer_id, merged_into_customer_id=None)
            for customer_id in sorted([source_id, target_id])
        ]
        self.locked_entities: list[type[object]] = []
        self.customer_order_by: tuple[str, ...] = ()
        self.suggestion_order_by: tuple[str, ...] = ()
        self.locked_customer_ids: tuple[int, ...] = ()

    async def scalar(self, statement):
        """返回无锁建议快照或管理员，并记录旧式逐条锁行为。"""
        entity = statement.column_descriptions[0]["entity"]
        is_locked = statement._for_update_arg is not None
        if entity is CustomerMergeSuggestion:
            if is_locked:
                self.locked_entities.append(entity)
                raise _StopAfterSuggestionLocks
            return self.suggestion
        if entity is Employee:
            if is_locked:
                self.locked_entities.append(entity)
            return self.administrator
        if entity is Customer:
            if is_locked:
                self.locked_entities.append(entity)
            customer_id = (
                self.suggestion.target_customer_id
                if len(self.locked_entities) == 3
                else self.suggestion.source_customer_id
            )
            return next(
                item for item in self.customers if item.id == customer_id
            )
        return None

    async def scalars(self, statement):
        """记录批量客户锁和建议锁，并在锁齐建议后停止。"""
        entity = statement.column_descriptions[0]["entity"]
        if statement._for_update_arg is not None:
            self.locked_entities.append(entity)
        if entity is Customer:
            self.customer_order_by = tuple(
                str(clause) for clause in statement._order_by_clauses
            )
            self.locked_customer_ids = tuple(
                item.id for item in self.customers
            )
            return _RecordedScalarResult(self.customers)
        if entity is CustomerMergeSuggestion:
            self.suggestion_order_by = tuple(
                str(clause) for clause in statement._order_by_clauses
            )
            raise _StopAfterSuggestionLocks
        return _RecordedScalarResult([])


@pytest.mark.asyncio
async def test_customer_identity_and_conversation_share_customer() -> None:
    """客户身份、标签和会话必须稳定关联到同一个客户主档。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        customer = Customer(display_name="微信客户")
        identity = CustomerIdentity(
            customer=customer,
            provider=CustomerIdentityProvider.WECOM_KF,
            external_id="wm-1",
            is_verified=True,
        )
        tag = CustomerTag(name="老客户", wecom_tag_id="et-tag-1")
        link = CustomerTagLink(customer=customer, tag=tag)
        session.add_all([customer, identity, tag, link])
        await session.flush()
        conversation = Conversation(
            customer_id=customer.id,
            open_kfid="wk-1",
            external_userid="wm-1",
        )
        session.add(conversation)
        await session.commit()

        assert conversation.customer_id == customer.id
        assert identity.customer_id == customer.id
        assert link.sync_pending is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_search_escapes_wildcards_and_limits_results() -> None:
    """客户搜索按字面处理通配符，并始终最多返回五十条。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        session.add_all(
            [
                Customer(display_name="普通客户"),
                Customer(display_name="百分号%客户"),
                Customer(display_name="下划线_客户"),
                *[
                    Customer(display_name=f"批量客户{index:02d}")
                    for index in range(55)
                ],
            ]
        )
        await session.commit()
        repository = SQLAlchemyCustomerRepository(
            session,
            local_date_provider=lambda: date(2026, 8, 14),
        )

        percent_matches = await repository.list_customers(
            "%", offset=0, limit=50
        )
        underscore_matches = await repository.list_customers(
            "_", offset=0, limit=50
        )
        all_customers = await repository.list_customers(
            None, offset=0, limit=50
        )

        assert [customer.display_name for customer in percent_matches] == [
            "百分号%客户"
        ]
        assert [customer.display_name for customer in underscore_matches] == [
            "下划线_客户"
        ]
        assert len(all_customers) == 50

    await engine.dispose()


@pytest.mark.asyncio
async def test_latest_stay_notes_batch_query_uses_property_title_and_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """自动入住备注一次批量查询，使用房间名并安全降级缺失标题。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        named_customer = Customer(display_name="有房名客户")
        fallback_customer = Customer(display_name="占位房名客户")
        no_order_customer = Customer(display_name="无订单客户")
        named_property = PropertyProfile(id=301, title="春和景明")
        placeholder_property = PropertyProfile(
            id=302,
            title="百居易房间 302",
        )
        session.add_all(
            [
                named_customer,
                fallback_customer,
                no_order_customer,
                named_property,
                placeholder_property,
            ]
        )
        await session.flush()
        session.add_all(
            [
                StayOrder(
                    hostex_reservation_code="CRM-NAMED",
                    stay_code="CRM-NAMED",
                    customer_id=named_customer.id,
                    property_id=named_property.id,
                    check_in_date=date(2026, 8, 14),
                    check_out_date=date(2026, 8, 16),
                    status="confirmed",
                ),
                StayOrder(
                    hostex_reservation_code="CRM-FALLBACK",
                    stay_code="CRM-FALLBACK",
                    customer_id=fallback_customer.id,
                    property_id=placeholder_property.id,
                    check_in_date=date(2026, 8, 14),
                    check_out_date=date(2026, 8, 15),
                    status="confirmed",
                ),
                StayOrder(
                    hostex_reservation_code="CRM-INVALID-DATE",
                    stay_code="CRM-INVALID-DATE",
                    customer_id=named_customer.id,
                    property_id=named_property.id,
                    check_in_date=date(2026, 8, 20),
                    check_out_date=date(2026, 8, 19),
                    status="confirmed",
                ),
            ]
        )
        await session.commit()

        executed_sql: list[str] = []

        def record_sql(
            _connection,
            _cursor,
            statement,
            _parameters,
            _context,
            _executemany,
        ) -> None:
            """记录仓储方法实际提交的 SQL 数量。"""
            executed_sql.append(str(statement))

        event.listen(engine.sync_engine, "before_cursor_execute", record_sql)
        try:
            notes = await SQLAlchemyCustomerRepository(
                session
            ).latest_stay_notes(
                [
                    named_customer.id,
                    fallback_customer.id,
                    no_order_customer.id,
                ],
                today=date(2026, 8, 14),
            )
        finally:
            event.remove(
                engine.sync_engine,
                "before_cursor_execute",
                record_sql,
            )

        assert notes == {
            named_customer.id: "8.14-8.16春和景明",
            fallback_customer.id: "8.14-8.15房间 #302",
            no_order_customer.id: None,
        }
        assert len(executed_sql) == 1
        assert "latest_stay_note_invalid_candidate" in caplog.text
        assert "CRM-INVALID-DATE" not in caplog.text

    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_list_filters_operational_attention_and_reviews() -> None:
    """客户列表可组合筛选住宿状态、待办、记忆复核和合并复核。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        administrator = Employee(
            wecom_userid="customer-filter-admin",
            name="管理员",
            role=EmployeeRole.ADMIN,
        )
        customer = Customer(display_name="需关注客户")
        other = Customer(display_name="普通客户")
        room = PropertyProfile(id=701, title="春和景明")
        session.add_all([administrator, customer, other, room])
        await session.flush()
        session.add_all(
            [
                StayOrder(
                    hostex_reservation_code="FILTER-STAY",
                    stay_code="FILTER-STAY",
                    customer_id=customer.id,
                    property_id=room.id,
                    check_in_date=date(2026, 8, 14),
                    check_out_date=date(2026, 8, 16),
                    status="confirmed",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.SPECIAL_SERVICE,
                    status=BusinessTaskStatus.ASSIGNED,
                    customer_id=customer.id,
                    property_id=room.id,
                    service_date=date(2026, 8, 14),
                    description="准备儿童用品",
                ),
                CustomerMemoryItem(
                    customer_id=customer.id,
                    subject_key="quiet_room",
                    category=CustomerMemoryCategory.PREFERENCE,
                    statement="偏好安静",
                    status=CustomerMemoryStatus.CANDIDATE,
                    evidence_type=CustomerMemoryEvidenceType.MODEL_INFERENCE,
                    confidence=0.8,
                    review_at=datetime.now(UTC),
                    expires_at=datetime.now(UTC),
                ),
                CustomerMergeSuggestion(
                    source_customer_id=customer.id,
                    target_customer_id=other.id,
                    reason="verified_phone",
                ),
            ]
        )
        await session.commit()
        repository = SQLAlchemyCustomerRepository(
            session,
            local_date_provider=lambda: date(2026, 8, 14),
        )
        filters = CustomerListFilters(
            stay_status="in_house",
            attention=True,
            memory_review=True,
            merge_review=True,
        )

        customers = await repository.list_customers(
            filters,
            offset=0,
            limit=50,
        )
        facts = await repository.customer_list_facts(
            [customer.id],
            today=date(2026, 8, 14),
        )

        assert [item.id for item in customers] == [customer.id]
        assert facts[customer.id]["stay_status"] == "in_house"
        assert facts[customer.id]["property_title"] == "春和景明"
        assert facts[customer.id]["open_task_count"] == 1
        assert facts[customer.id]["has_memory_review"] is True
        assert facts[customer.id]["has_merge_review"] is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_list_excludes_invalid_stays_from_filters_and_cards() -> None:
    """历史渠道状态含大小写或首尾空白时，筛选结果和卡片仍认定同一批有效住宿。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    today = date(2026, 8, 14)
    async with async_sessionmaker(engine)() as session:
        room = PropertyProfile(id=701, title="春和景明")
        statuses = (
            "Cancelled", " CANCELED ", "\tDeclined\r\n", "Expired", "\u3000deleted\xa0",
            "confirmed",
        )
        customers = {status: Customer(display_name=status.strip()) for status in statuses}
        session.add_all([room, *customers.values()])
        await session.flush()
        for status, customer in customers.items():
            session.add(
                StayOrder(
                    hostex_reservation_code=f"CRM-STATUS-{customer.id}",
                    stay_code=f"CRM-STATUS-{customer.id}",
                    customer_id=customer.id,
                    property_id=room.id,
                    check_in_date=today,
                    check_out_date=date(2026, 8, 16),
                    status=status,
                )
            )

        confirmed_id = customers["confirmed"].id
        excluded_ids = {customer.id for customer in customers.values()} - {confirmed_id}
        repository = SQLAlchemyCustomerRepository(session, local_date_provider=lambda: today)
        for stay_status, expected_ids in (("in_house", {confirmed_id}), ("none", excluded_ids)):
            rows = await repository.list_customers(
                CustomerListFilters(stay_status=stay_status), offset=0, limit=20,
            )
            assert {row.id for row in rows} == expected_ids
        facts = await repository.customer_list_facts([confirmed_id, *excluded_ids], today=today)
        assert facts[confirmed_id]["stay_status"] == "in_house"
        assert facts[confirmed_id]["property_title"] == room.title
        for customer_id in excluded_ids:
            assert facts[customer_id]["stay_status"] == "none"
            assert facts[customer_id]["property_title"] is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_detail_stays_tab_does_not_load_other_domains() -> None:
    """住宿页签只返回订单与房间投影，不包含消息正文或记忆治理对象。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        customer = Customer(display_name="住宿客户")
        room = PropertyProfile(id=702, title="春和景明")
        session.add_all([customer, room])
        await session.flush()
        session.add(
            StayOrder(
                hostex_reservation_code="DETAIL-STAY",
                stay_code="DETAIL-STAY",
                customer_id=customer.id,
                property_id=room.id,
                check_in_date=date(2026, 8, 14),
                check_out_date=date(2026, 8, 16),
                status="confirmed",
            )
        )
        await session.commit()

        detail = await SQLAlchemyCustomerRepository(session).customer_detail(
            customer.id,
            tab="stays",
        )

        assert detail["orders"][0]["property_title"] == "春和景明"
        assert "memories" not in detail
        assert "summary" not in detail
        assert "merge_suggestions" not in detail
        assert "content" not in repr(detail)

    await engine.dispose()


@pytest.mark.asyncio
async def test_latest_stay_notes_empty_customer_ids_skips_database() -> None:
    """空客户集合直接返回，避免发出无意义数据库查询。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        executed_sql: list[str] = []

        def record_sql(*args) -> None:
            """记录空集合分支是否访问数据库。"""
            executed_sql.append(str(args[2]))

        event.listen(engine.sync_engine, "before_cursor_execute", record_sql)
        try:
            notes = await SQLAlchemyCustomerRepository(
                session
            ).latest_stay_notes([], today=date(2026, 8, 14))
        finally:
            event.remove(
                engine.sync_engine,
                "before_cursor_execute",
                record_sql,
            )

        assert notes == {}
        assert executed_sql == []

    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_notification_note_uses_stay_then_employee_note() -> None:
    """员工通知优先使用自动入住备注，没有订单时回退员工备注。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        with_stay = Customer(display_name="入住客户", note="员工手写备注")
        employee_only = Customer(
            display_name="备注客户",
            note="  需重点\n关注  ",
        )
        empty = Customer(display_name="普通客户", note="   ")
        property_profile = PropertyProfile(id=398, title="《春和景明》")
        session.add_all([with_stay, employee_only, empty, property_profile])
        await session.flush()
        session.add(
            StayOrder(
                hostex_reservation_code="NOTIFY-STAY",
                stay_code="NOTIFY-STAY",
                customer_id=with_stay.id,
                property_id=property_profile.id,
                check_in_date=date(2026, 8, 14),
                check_out_date=date(2026, 8, 16),
                status="accepted",
            )
        )
        await session.commit()
        repository = SQLAlchemyCustomerRepository(
            session,
            local_date_provider=lambda: date(2026, 8, 14),
        )

        assert (
            await repository.get_customer_notification_note(with_stay.id)
            == "8.14-8.16《春和景明》"
        )
        assert (
            await repository.get_customer_notification_note(employee_only.id)
            == "需重点 关注"
        )
        assert await repository.get_customer_notification_note(empty.id) is None

    await engine.dispose()


@pytest.mark.asyncio
async def test_latest_stay_notes_uses_one_query_for_fifty_customers() -> None:
    """客户数量增长到五十人时，自动入住备注仍只能执行一条 SQL。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        property_profile = PropertyProfile(id=399, title="批量测试房间")
        customers = [Customer(display_name=f"批量客户{i}") for i in range(50)]
        session.add_all([property_profile, *customers])
        await session.flush()
        session.add_all(
            [
                StayOrder(
                    hostex_reservation_code=f"CRM-BATCH-{index}",
                    stay_code=f"CRM-BATCH-{index}",
                    customer_id=customer.id,
                    property_id=property_profile.id,
                    check_in_date=date(2026, 8, 14),
                    check_out_date=date(2026, 8, 16),
                    status="confirmed",
                )
                for index, customer in enumerate(customers)
            ]
        )
        await session.commit()
        executed_sql: list[str] = []

        def record_sql(
            _connection,
            _cursor,
            statement,
            _parameters,
            _context,
            _executemany,
        ) -> None:
            """记录五十客户批量读取发出的 SQL。"""
            executed_sql.append(str(statement))

        event.listen(engine.sync_engine, "before_cursor_execute", record_sql)
        try:
            notes = await SQLAlchemyCustomerRepository(
                session
            ).latest_stay_notes(
                [customer.id for customer in customers],
                today=date(2026, 8, 14),
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record_sql)

        assert len(notes) == 50
        assert set(notes.values()) == {"8.14-8.16批量测试房间"}
        assert len(executed_sql) == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_can_edit_customer_crm_with_safe_audits() -> None:
    """CRM 写操作必须复核管理员身份，且审计不得复制备注或摘要正文。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-crm",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        customer = Customer(display_name="待维护客户")
        tag = CustomerTag(name="VIP", wecom_tag_id="et-vip")
        session.add_all([administrator, customer, tag])
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        added, removed, _revision = await repository.replace_tags(
            customer.id,
            [tag.id],
            administrator.id,
        )
        await repository.update_note(
            customer.id,
            "客户明确要求安静房间",
            administrator.id,
        )
        await repository.update_summary(
            customer_id=customer.id,
            administrator_id=administrator.id,
            short_summary="偏好安静",
            long_summary="过往咨询正文不应进入审计",
            expected_version=0,
        )
        await session.commit()

        link = await session.scalar(
            select(CustomerTagLink).where(
                CustomerTagLink.customer_id == customer.id,
                CustomerTagLink.tag_id == tag.id,
            )
        )
        summary = await session.scalar(
            select(CustomerContextSummary).where(
                CustomerContextSummary.customer_id == customer.id
            )
        )
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.target_id == str(customer.id)
                    )
                )
            ).all()
        )

        assert added == [tag.id]
        assert removed == []
        assert link is not None
        assert link.sync_pending is True
        assert summary is not None
        assert summary.version == 1
        with pytest.raises(CustomerConflictError, match="刷新"):
            await repository.update_summary(
                customer_id=customer.id,
                administrator_id=administrator.id,
                short_summary="过期页面内容",
                long_summary="不得覆盖",
                expected_version=0,
            )
        assert summary.short_summary == "偏好安静"
        assert customer.note == "客户明确要求安静房间"
        audit_payload = repr([audit.details for audit in audits])
        assert "客户明确要求安静房间" not in audit_payload
        assert "偏好安静" not in audit_payload
        assert "过往咨询正文不应进入审计" not in audit_payload

    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_reviews_and_physically_deletes_customer_memory() -> None:
    """管理员批准候选后可召回，删除摘要时必须同时物理删除记忆。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        administrator = Employee(
            wecom_userid="admin-memory",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        customer = Customer(display_name="记忆复核客户")
        session.add_all([administrator, customer])
        await session.flush()
        memory = CustomerMemoryItem(
            customer_id=customer.id,
            subject_key="pet_dog_name",
            category=CustomerMemoryCategory.CONFIRMED_FACT,
            statement="客户的狗叫查理",
            status=CustomerMemoryStatus.CANDIDATE,
            evidence_type=CustomerMemoryEvidenceType.MODEL_INFERENCE,
            confidence=0.88,
            review_at=datetime.now(UTC),
            expires_at=datetime.now(UTC),
        )
        session.add(memory)
        await session.flush()
        repository = SQLAlchemyCustomerRepository(session)

        await repository.review_memory(
            customer.id,
            memory.id,
            administrator.id,
            "approve",
            0,
        )
        detail = await repository.customer_detail(customer.id)

        assert memory.status is CustomerMemoryStatus.ACTIVE
        assert memory.evidence_type is CustomerMemoryEvidenceType.EMPLOYEE_CONFIRMED
        assert memory.verified_at is not None
        assert memory.version == 1
        assert detail["memories"] == [memory]
        event_row = await session.scalar(select(CustomerMemoryEvent))
        assert event_row is not None
        assert event_row.event_type == "approved"
        assert event_row.actor_employee_id == administrator.id

        with pytest.raises(CustomerConflictError, match="刷新"):
            await repository.review_memory(
                customer.id,
                memory.id,
                administrator.id,
                "stale",
                0,
            )

        await repository.delete_summary(customer.id, administrator.id)
        await session.flush()

        assert await session.scalar(select(CustomerMemoryItem)) is None
        audit_payload = repr(
            list((await session.scalars(select(AuditLog))).all())
        )
        assert "客户的狗叫查理" not in audit_payload

    await engine.dispose()


@pytest.mark.asyncio
async def test_staff_cannot_edit_customer_crm() -> None:
    """普通员工即使知道客户编号也不能修改 CRM。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        staff = Employee(
            wecom_userid="staff-crm",
            name="普通员工",
            role=EmployeeRole.STAFF,
        )
        customer = Customer(display_name="受保护客户")
        session.add_all([staff, customer])
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        with pytest.raises(PermissionError):
            await repository.update_note(
                customer.id,
                "越权修改",
                staff.id,
            )

    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_can_reject_merge_without_exposing_customer_text() -> None:
    """拒绝合并只结束建议，并以最小字段写审计。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-reject",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        source = Customer(display_name="来源客户", note="来源私密备注")
        target = Customer(display_name="目标客户", note="目标私密备注")
        session.add_all([administrator, source, target])
        await session.flush()
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="verified_phone",
        )
        session.add(suggestion)
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        await repository.review_merge(
            suggestion.id,
            administrator.id,
            accepted=False,
        )
        await session.commit()

        await session.refresh(suggestion)
        audit = await session.scalar(
            select(AuditLog).where(
                AuditLog.action == "customer_merge_rejected"
            )
        )
        assert suggestion.status is CustomerMergeStatus.REJECTED
        assert source.merged_into_customer_id is None
        assert audit is not None
        assert audit.details == {"suggestion_id": suggestion.id}
        assert "私密备注" not in repr(audit.details)

    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_identity_provider_and_external_id_are_unique() -> None:
    """同一渠道身份只能属于一个客户，避免重复建立正式档案。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        session.add_all(
            [
                CustomerIdentity(
                    customer=Customer(display_name="客户一"),
                    provider=CustomerIdentityProvider.WECOM_KF,
                    external_id="wm-duplicate",
                    is_verified=True,
                ),
                CustomerIdentity(
                    customer=Customer(display_name="客户二"),
                    provider=CustomerIdentityProvider.WECOM_KF,
                    external_id="wm-duplicate",
                    is_verified=True,
                ),
            ]
        )
        with pytest.raises(IntegrityError):
            await session.commit()

    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_merge_suggestion_defaults_to_pending() -> None:
    """可靠身份匹配只能形成待管理员确认的合并建议。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        source = Customer(display_name="微信客户")
        target = Customer(display_name="订单客户")
        session.add_all([source, target])
        await session.flush()
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="verified_phone",
        )
        session.add(suggestion)
        await session.commit()

        assert suggestion.status is CustomerMergeStatus.PENDING
        assert suggestion.reviewed_by is None

    await engine.dispose()


@pytest.mark.asyncio
async def test_merge_detail_returns_only_safe_association_counts() -> None:
    """合并复核只查询两侧关联数量，不加载消息、订单或任务正文。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        source = Customer(
            display_name="来源客户",
            note="REPOSITORY_SOURCE_SECRET_NOTE",
            phone_ciphertext=b"source-secret-ciphertext",
        )
        target = Customer(
            display_name="目标客户",
            note="REPOSITORY_TARGET_SECRET_NOTE",
            phone_ciphertext=b"target-secret-ciphertext",
        )
        property_profile = PropertyProfile(id=101, title="测试房源")
        session.add_all([source, target, property_profile])
        await session.flush()
        conversation = Conversation(
            customer_id=source.id,
            open_kfid="wk-count",
            external_userid="wm-count-source",
        )
        session.add_all(
            [
                CustomerIdentity(
                    customer_id=source.id,
                    provider=CustomerIdentityProvider.WECOM_KF,
                    external_id="wm-count-source",
                    is_verified=True,
                ),
                conversation,
                StayOrder(
                    hostex_reservation_code="count-order",
                    stay_code="count-stay",
                    customer_id=target.id,
                    property_id=property_profile.id,
                    check_in_date=date(2026, 8, 1),
                    check_out_date=date(2026, 8, 2),
                    status="confirmed",
                ),
                BusinessTask(
                    task_type=BusinessTaskType.CLEANING,
                    status=BusinessTaskStatus.PENDING_CONFIRMATION,
                    customer_id=target.id,
                    description="不应加载的任务正文",
                    checklist={},
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Message(
                    conversation_id=conversation.id,
                    external_message_id="merge-detail-secret-message",
                    origin=MessageOrigin.GUEST,
                    message_type="text",
                    content="SECRET_MESSAGE_BODY",
                    sent_at=datetime(2026, 7, 31, tzinfo=UTC),
                ),
                CustomerContextSummary(
                    customer_id=source.id,
                    short_summary="SECRET_SUMMARY_BODY",
                    long_summary="SECRET_SUMMARY_LONG_BODY",
                    unresolved_items=["SECRET_SUMMARY_ITEM"],
                ),
            ]
        )
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="administrator_manual",
        )
        session.add(suggestion)
        await session.commit()

        executed_sql: list[str] = []

        def record_sql(
            _connection,
            _cursor,
            statement,
            _parameters,
            _context,
            _executemany,
        ) -> None:
            """记录本次复核查询实际提交给数据库的 SQL。"""
            executed_sql.append(str(statement))

        event.listen(
            engine.sync_engine,
            "before_cursor_execute",
            record_sql,
        )
        try:
            detail = await SQLAlchemyCustomerRepository(
                session
            ).merge_detail(suggestion.id)
        finally:
            event.remove(
                engine.sync_engine,
                "before_cursor_execute",
                record_sql,
            )

        # 电话列是 D5（2026-10-01）确认加入的，其余字段仍按白名单收窄。
        assert set(detail["source"]) == {"id", "display_name", "phone", "phone_ciphertext"}
        assert (detail["source"]["id"], detail["source"]["display_name"]) == (
            source.id,
            "来源客户",
        )
        assert (detail["target"]["id"], detail["target"]["display_name"]) == (
            target.id,
            "目标客户",
        )
        assert not isinstance(detail["source"], Customer)
        assert not isinstance(detail["target"], Customer)
        # D5（2026-10-01）：电话密文只在仓储与服务之间传递，供服务层解密存量记录，
        # 页面拿到的复核卡片里没有它（见 test_customer_admin_service）。除这一个
        # 字段外，其余内容仍不得出现密文、备注或正文。
        assert detail["source"].pop("phone_ciphertext") == b"source-secret-ciphertext"
        assert detail["target"].pop("phone_ciphertext") == b"target-secret-ciphertext"
        serialized = repr(detail)
        assert "REPOSITORY_SOURCE_SECRET_NOTE" not in serialized
        assert "REPOSITORY_TARGET_SECRET_NOTE" not in serialized
        assert "source-secret-ciphertext" not in serialized
        assert "target-secret-ciphertext" not in serialized
        assert "SECRET_MESSAGE_BODY" not in serialized
        assert "SECRET_SUMMARY_BODY" not in serialized
        assert "不应加载的任务正文" not in serialized
        normalized_sql = [
            " ".join(statement.lower().split())
            for statement in executed_sql
        ]
        assert all(" messages " not in statement for statement in normalized_sql)
        assert all(
            "customer_context_summaries" not in statement
            for statement in normalized_sql
        )
        customer_queries = [
            statement
            for statement in normalized_sql
            if " from customers " in f" {statement} "
        ]
        assert len(customer_queries) == 2
        # 电话列按 D5 放开；备注等其他客户字段仍不得查询。
        assert all("customers.note" not in statement for statement in customer_queries)
        business_task_queries = [
            statement
            for statement in normalized_sql
            if "business_tasks" in statement
        ]
        assert len(business_task_queries) == 2
        assert all(
            "count(business_tasks.id)" in statement
            and "business_tasks.customer_id" in statement
            and "business_tasks.description" not in statement
            and "business_tasks.checklist" not in statement
            for statement in business_task_queries
        )
        assert detail["source_counts"] == {
            "identities": 1,
            "conversations": 1,
            "orders": 0,
            "tasks": 0,
        }
        assert detail["target_counts"] == {
            "identities": 0,
            "conversations": 0,
            "orders": 1,
            "tasks": 1,
        }

    await engine.dispose()


@pytest.mark.asyncio
async def test_manual_merge_suggestion_validates_and_reuses_pending() -> None:
    """手动建议复核管理员和两侧客户，并复用同方向未决建议。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-manual-merge",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        staff = Employee(
            wecom_userid="staff-manual-merge",
            name="普通员工",
            role=EmployeeRole.STAFF,
        )
        inactive_administrator = Employee(
            wecom_userid="inactive-admin-manual-merge",
            name="停用管理员",
            role=EmployeeRole.ADMIN,
            is_active=False,
        )
        source = Customer(display_name="来源客户")
        target = Customer(display_name="目标客户")
        merged = Customer(
            display_name="已合并客户",
            merged_into_customer_id=target.id,
        )
        session.add_all(
            [
                administrator,
                staff,
                inactive_administrator,
                source,
                target,
            ]
        )
        await session.flush()
        merged.merged_into_customer_id = target.id
        session.add(merged)
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        with pytest.raises(PermissionError):
            await repository.create_manual_merge_suggestion(
                source.id,
                target.id,
                staff.id,
            )
        with pytest.raises(ValueError):
            await repository.create_manual_merge_suggestion(
                source.id,
                source.id,
                administrator.id,
            )
        with pytest.raises(PermissionError):
            await repository.create_manual_merge_suggestion(
                source.id,
                target.id,
                inactive_administrator.id,
            )
        with pytest.raises(LookupError):
            await repository.create_manual_merge_suggestion(
                source.id,
                999_999,
                administrator.id,
            )
        with pytest.raises(LookupError):
            await repository.create_manual_merge_suggestion(
                merged.id,
                target.id,
                administrator.id,
            )

        first_id = await repository.create_manual_merge_suggestion(
            source.id,
            target.id,
            administrator.id,
        )
        second_id = await repository.create_manual_merge_suggestion(
            source.id,
            target.id,
            administrator.id,
        )
        await session.commit()

        suggestion = await session.get(CustomerMergeSuggestion, first_id)
        audit = await session.scalar(
            select(AuditLog).where(
                AuditLog.action == "customer_manual_merge_suggested"
            )
        )
        assert second_id == first_id
        assert suggestion is not None
        assert suggestion.reason == "administrator_manual"
        assert suggestion.status is CustomerMergeStatus.PENDING
        assert audit is not None
        assert audit.details == {
            "source_customer_id": source.id,
            "target_customer_id": target.id,
            "suggestion_id": suggestion.id,
        }

    await engine.dispose()


@pytest.mark.asyncio
async def test_manual_merge_locks_administrator_and_both_customers() -> None:
    """手动建议的管理员查询和两侧客户查询都必须请求行锁。"""
    session = _RecordingMergeSession()
    repository = SQLAlchemyCustomerRepository(session)  # type: ignore[arg-type]

    suggestion_id = await repository.create_manual_merge_suggestion(7, 8, 1)

    assert suggestion_id == 41
    assert session.scalar_statements[0]._for_update_arg is not None
    assert session.scalars_statements[0]._for_update_arg is not None
    assert tuple(
        str(clause)
        for clause in session.scalars_statements[0]._order_by_clauses
    ) == ("customers.id",)
    assert session.scalar_statements[1]._for_update_arg is not None
    assert tuple(
        str(clause)
        for clause in session.scalar_statements[1]._order_by_clauses
    ) == ("customer_merge_suggestions.id",)
    assert [
        session.scalar_statements[0].column_descriptions[0]["entity"],
        session.scalars_statements[0].column_descriptions[0]["entity"],
        session.scalar_statements[1].column_descriptions[0]["entity"],
    ] == [Employee, Customer, CustomerMergeSuggestion]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_id", "target_id"),
    [(7, 8), (8, 7)],
)
async def test_merge_uses_same_lock_hierarchy_for_reverse_directions(
    source_id: int,
    target_id: int,
) -> None:
    """共享客户的正反合并都按员工、客户主键、建议主键顺序加锁。"""
    session = _RecordingMergeLockSession(source_id, target_id)
    repository = SQLAlchemyCustomerRepository(session)  # type: ignore[arg-type]

    with pytest.raises(_StopAfterSuggestionLocks):
        await repository.merge_locked(31, 1)

    assert session.locked_entities == [
        Employee,
        Customer,
        CustomerMergeSuggestion,
    ]
    assert session.customer_order_by == ("customers.id",)
    assert session.locked_customer_ids == (7, 8)
    assert session.suggestion_order_by == (
        "customer_merge_suggestions.id",
    )


@pytest.mark.asyncio
async def test_ensure_for_message_is_idempotent() -> None:
    """重复处理同一联系人消息不得重复建立客户或身份。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    message = IncomingMessage(
        msgid="msg-1",
        open_kfid="wk-1",
        external_userid="wm-idempotent",
        origin=MessageOrigin.GUEST,
        msgtype="text",
        content="你好",
        sent_at=datetime(2026, 7, 31, tzinfo=UTC),
    )

    async with factory() as session:
        service = CustomerService(
            SQLAlchemyCustomerRepository(session),
            SensitiveDataCipher(Fernet.generate_key().decode("ascii")),
        )
        first = await service.ensure_for_message(message)
        second = await service.ensure_for_message(message)
        await session.commit()

        customer_count = await session.scalar(select(func.count(Customer.id)))
        identity_count = await session.scalar(
            select(func.count(CustomerIdentity.id))
        )
        assert first.id == second.id
        assert customer_count == 1
        assert identity_count == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_confirm_merge_moves_existing_links_and_writes_safe_audit() -> None:
    """管理员确认后应原子迁移现有关系并写不含客户正文的审计。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-1",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        source = Customer(
            display_name="微信客户",
            phone_ciphertext=cipher.encrypt("13800000000"),
            phone_fingerprint=cipher.fingerprint("13800000000"),
            note="来源备注",
        )
        target = Customer(
            display_name="订单客户",
            phone_ciphertext=cipher.encrypt("13800000000"),
            phone_fingerprint=cipher.fingerprint("13800000000"),
            note="目标备注",
        )
        source_identity = CustomerIdentity(
            customer=source,
            provider=CustomerIdentityProvider.WECOM_KF,
            external_id="wm-source",
            is_verified=True,
        )
        target_identity = CustomerIdentity(
            customer=target,
            provider=CustomerIdentityProvider.HOSTEX,
            external_id="hostex-target",
            is_verified=True,
        )
        tag = CustomerTag(name="老客户")
        source_tag = CustomerTagLink(customer=source, tag=tag)
        conversation = Conversation(
            customer=source,
            open_kfid="wk-1",
            external_userid="wm-source",
        )
        property_profile = PropertyProfile(id=101, title="测试房间")
        session.add_all(
            [
                administrator,
                source,
                target,
                source_identity,
                target_identity,
                tag,
                source_tag,
                conversation,
                property_profile,
            ]
        )
        await session.flush()
        order = StayOrder(
            hostex_reservation_code="R-MERGE",
            stay_code="S-MERGE",
            customer_id=source.id,
            property_id=property_profile.id,
            check_in_date=date(2026, 8, 14),
            check_out_date=date(2026, 8, 16),
            status="confirmed",
        )
        target_order = StayOrder(
            hostex_reservation_code="R-MERGE-TARGET",
            stay_code="S-MERGE-TARGET",
            customer_id=target.id,
            property_id=property_profile.id,
            check_in_date=date(2026, 8, 20),
            check_out_date=date(2026, 8, 22),
            status="confirmed",
        )
        task = BusinessTask(
            dedupe_key="manual:merge-test",
            task_type=BusinessTaskType.SUPPLIES,
            status=BusinessTaskStatus.PENDING_ASSIGNMENT,
            customer_id=source.id,
            property_id=property_profile.id,
            service_date=date(2026, 8, 1),
            description="补矿泉水",
        )
        session.add_all([order, target_order, task])
        await session.flush()
        source_summary = CustomerContextSummary(
            customer_id=source.id,
            short_summary="来源短摘要",
            long_summary="来源长摘要",
            unresolved_items=["待确认到店时间", "重复事项"],
            version=2,
        )
        target_summary = CustomerContextSummary(
            customer_id=target.id,
            short_summary="目标短摘要",
            long_summary="目标长摘要",
            unresolved_items=["重复事项", "待确认早餐"],
            version=3,
        )
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="verified_phone",
        )
        other_target = Customer(display_name="其他目标")
        session.add_all(
            [
                source_summary,
                target_summary,
                suggestion,
                other_target,
            ]
        )
        await session.flush()
        other_suggestion = CustomerMergeSuggestion(
            source_customer_id=other_target.id,
            target_customer_id=source.id,
            reason="verified_phone",
        )
        session.add(other_suggestion)
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        merged = await repository.merge_locked(
            suggestion.id,
            administrator.id,
        )
        repeated = await repository.merge_locked(
            suggestion.id,
            administrator.id,
        )
        await session.commit()

        await session.refresh(source)
        await session.refresh(conversation)
        await session.refresh(suggestion)
        await session.refresh(order)
        await session.refresh(task)
        await session.refresh(target_summary)
        await session.refresh(other_suggestion)
        identities = list(
            (
                await session.scalars(
                    select(CustomerIdentity).where(
                        CustomerIdentity.customer_id == target.id
                    )
                )
            ).all()
        )
        links = list(
            (
                await session.scalars(
                    select(CustomerTagLink).where(
                        CustomerTagLink.customer_id == target.id
                    )
                )
            ).all()
        )
        audit = await session.scalar(
            select(AuditLog).where(AuditLog.action == "customer_merge")
        )
        latest_notes = await repository.latest_stay_notes(
            [source.id, target.id],
            today=date(2026, 8, 14),
        )

        assert merged.id == target.id
        assert repeated.id == target.id
        assert target.display_name == "订单客户"
        assert target.note == "目标备注\n\n来自合并档案：\n来源备注"
        assert source.merged_into_customer_id == target.id
        assert conversation.customer_id == target.id
        assert {identity.external_id for identity in identities} == {
            "wm-source",
            "hostex-target",
        }
        assert [link.tag_id for link in links] == [tag.id]
        assert suggestion.status is CustomerMergeStatus.ACCEPTED
        assert suggestion.reviewed_by == administrator.id
        assert order.customer_id == target.id
        assert target_order.customer_id == target.id
        assert latest_notes == {
            source.id: None,
            target.id: "8.14-8.16测试房间",
        }
        assert task.customer_id == target.id
        assert target_summary.short_summary == (
            "目标短摘要\n\n来自合并档案：\n来源短摘要"
        )
        assert target_summary.long_summary == (
            "目标长摘要\n\n来自合并档案：\n来源长摘要"
        )
        assert target_summary.unresolved_items == [
            "重复事项",
            "待确认早餐",
            "待确认到店时间",
        ]
        assert other_suggestion.status is CustomerMergeStatus.REJECTED
        assert other_suggestion.reason == "source_customer_merged"
        assert audit is not None
        assert audit.details == {
            "source_customer_id": source.id,
            "target_customer_id": target.id,
            "suggestion_id": suggestion.id,
        }

    await engine.dispose()


@pytest.mark.asyncio
async def test_merge_inherits_phone_and_moves_source_only_summary() -> None:
    """目标缺少资料时继承来源电话，并把来源唯一摘要转到目标。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-inherit-merge",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        source = Customer(
            display_name="来源客户",
            phone_ciphertext=cipher.encrypt("13800000000"),
            phone="13800000000",
            phone_fingerprint=cipher.fingerprint("13800000000"),
            note="来源备注",
        )
        target = Customer(display_name="目标客户")
        session.add_all([administrator, source, target])
        await session.flush()
        summary = CustomerContextSummary(
            customer_id=source.id,
            short_summary="短" * 4100,
            long_summary="长" * 8100,
            unresolved_items=[
                "重复事项",
                *[f"事项-{index}" for index in range(25)],
                "重复事项",
            ],
        )
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="administrator_manual",
        )
        session.add_all([summary, suggestion])
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        await repository.merge_locked(suggestion.id, administrator.id)
        await session.commit()
        await session.refresh(summary)

        assert target.display_name == "目标客户"
        assert target.phone_ciphertext == source.phone_ciphertext
        assert target.phone == "13800000000"  # 1.41.0 起明文手机号随合并一并继承
        assert target.phone_fingerprint == source.phone_fingerprint
        assert target.note == "来源备注"
        assert summary.customer_id == target.id
        assert summary.short_summary == "短" * 4000
        assert summary.long_summary == "长" * 8000
        assert summary.unresolved_items == [
            "重复事项",
            *[f"事项-{index}" for index in range(19)],
        ]

    await engine.dispose()


@pytest.mark.asyncio
async def test_merge_keeps_target_phone_and_limits_merged_note() -> None:
    """双方电话不同时保留目标电话，并把合并备注限制在两千字。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-phone-priority",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        source = Customer(
            display_name="来源客户",
            phone_ciphertext=cipher.encrypt("13800000000"),
            phone_fingerprint=cipher.fingerprint("13800000000"),
            note="来源" * 100,
        )
        target_phone = cipher.encrypt("13900000000")
        target_fingerprint = cipher.fingerprint("13900000000")
        target_note = "目标" * 995
        target = Customer(
            display_name="目标客户",
            phone_ciphertext=target_phone,
            phone_fingerprint=target_fingerprint,
            note=target_note,
        )
        session.add_all([administrator, source, target])
        await session.flush()
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="administrator_manual",
        )
        session.add(suggestion)
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        await repository.merge_locked(suggestion.id, administrator.id)
        await session.commit()

        assert target.phone_ciphertext == target_phone
        assert target.phone_fingerprint == target_fingerprint
        assert target.note is not None
        assert len(target.note) == 2000
        assert target.note.startswith(f"{target_note}\n\n来自合并档案：\n")

    await engine.dispose()


@pytest.mark.asyncio
async def test_replayed_merge_resolves_current_final_customer() -> None:
    """A 合并到 B、B 再合并到 C 后，重放 A 到 B 应直接返回 C。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-chain-merge",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        customer_a = Customer(display_name="客户 A", note="A 备注")
        customer_b = Customer(display_name="客户 B", note="B 备注")
        customer_c = Customer(display_name="客户 C", note="C 备注")
        session.add_all(
            [administrator, customer_a, customer_b, customer_c]
        )
        await session.flush()
        suggestion_ab = CustomerMergeSuggestion(
            source_customer_id=customer_a.id,
            target_customer_id=customer_b.id,
            reason="administrator_manual",
        )
        suggestion_bc = CustomerMergeSuggestion(
            source_customer_id=customer_b.id,
            target_customer_id=customer_c.id,
            reason="administrator_manual",
        )
        session.add_all([suggestion_ab, suggestion_bc])
        await session.commit()

        repository = SQLAlchemyCustomerRepository(session)
        await repository.merge_locked(suggestion_ab.id, administrator.id)
        await session.commit()
        await repository.merge_locked(suggestion_bc.id, administrator.id)
        await session.commit()
        note_after_two_merges = customer_c.note

        replayed = await repository.merge_locked(
            suggestion_ab.id,
            administrator.id,
        )
        await session.commit()

        assert replayed.id == customer_c.id
        assert customer_c.note == note_after_two_merges

    await engine.dispose()


@pytest.mark.asyncio
async def test_merge_changes_are_rolled_back_when_final_flush_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """末次 flush 异常并由外层回滚后，全部关系和正文保持原状。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        administrator = Employee(
            wecom_userid="admin-rollback-merge",
            name="YuMi",
            role=EmployeeRole.ADMIN,
        )
        source = Customer(display_name="来源客户", note="来源备注")
        target = Customer(display_name="目标客户", note="目标备注")
        tag = CustomerTag(name="回滚标签")
        identity = CustomerIdentity(
            customer=source,
            provider=CustomerIdentityProvider.WECOM_KF,
            external_id="wm-rollback-source",
            is_verified=True,
        )
        conversation = Conversation(
            customer=source,
            open_kfid="wk-rollback",
            external_userid="wm-rollback-source",
        )
        session.add_all(
            [
                administrator,
                source,
                target,
                tag,
                identity,
                conversation,
            ]
        )
        await session.flush()
        tag_link = CustomerTagLink(customer_id=source.id, tag_id=tag.id)
        property_profile = PropertyProfile(id=202, title="回滚测试房间")
        session.add_all([tag_link, property_profile])
        await session.flush()
        order = StayOrder(
            hostex_reservation_code="R-MERGE-ROLLBACK",
            stay_code="S-MERGE-ROLLBACK",
            customer_id=source.id,
            property_id=property_profile.id,
            check_in_date=date(2026, 8, 1),
            check_out_date=date(2026, 8, 2),
            status="confirmed",
        )
        task = BusinessTask(
            dedupe_key="manual:merge-rollback",
            task_type=BusinessTaskType.SUPPLIES,
            status=BusinessTaskStatus.PENDING_ASSIGNMENT,
            customer_id=source.id,
            property_id=property_profile.id,
            service_date=date(2026, 8, 1),
            description="回滚测试任务",
        )
        summary = CustomerContextSummary(
            customer_id=source.id,
            short_summary="来源短摘要",
            long_summary="来源长摘要",
            unresolved_items=["来源待确认项"],
        )
        suggestion = CustomerMergeSuggestion(
            source_customer_id=source.id,
            target_customer_id=target.id,
            reason="administrator_manual",
        )
        session.add_all([order, task, summary, suggestion])
        await session.commit()

        async def fail_final_flush() -> None:
            """在仓储完成所有内存和数据库改动后模拟最终写入失败。"""
            raise RuntimeError("injected final flush failure")

        repository = SQLAlchemyCustomerRepository(session)
        monkeypatch.setattr(session, "flush", fail_final_flush)
        with pytest.raises(RuntimeError, match="injected final flush failure"):
            await repository.merge_locked(suggestion.id, administrator.id)
        await session.rollback()

        await session.refresh(source)
        await session.refresh(target)
        await session.refresh(identity)
        await session.refresh(conversation)
        await session.refresh(order)
        await session.refresh(task)
        await session.refresh(tag_link)
        await session.refresh(summary)
        await session.refresh(suggestion)
        audit_count = await session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "customer_merge"
            )
        )
        assert source.merged_into_customer_id is None
        assert target.note == "目标备注"
        assert identity.customer_id == source.id
        assert conversation.customer_id == source.id
        assert order.customer_id == source.id
        assert task.customer_id == source.id
        assert tag_link.customer_id == source.id
        assert summary.customer_id == source.id
        assert summary.short_summary == "来源短摘要"
        assert summary.long_summary == "来源长摘要"
        assert summary.unresolved_items == ["来源待确认项"]
        assert suggestion.status is CustomerMergeStatus.PENDING
        assert audit_count == 0

    await engine.dispose()


@pytest.mark.asyncio
async def test_context_refresh_cooldown_survives_new_request_transactions() -> None:
    """真实装配每次新建服务；冷却应跨请求持久化、按客户隔离且恰满十分钟可重试。"""
    from datetime import timedelta
    from unittest.mock import patch

    from homestay_bot.application import SessionCustomerAdminService
    from homestay_bot.domain.enums import JobStatus
    from homestay_bot.domain.models import Job
    from homestay_bot.repositories.jobs import SQLAlchemyJobRepository

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    administrator = SimpleNamespace(id=1, role=EmployeeRole.ADMIN, is_active=True)
    try:
        async with factory() as session:
            session.add_all([
                Customer(id=7, display_name="客户甲"),
                Customer(id=8, display_name="客户乙"),
            ])
            await session.commit()
        service = SessionCustomerAdminService(factory, cipher)
        await service.refresh_context(7, administrator, now=datetime.now(UTC))
        async with factory() as session:
            first = await session.scalar(select(Job))
            start = first.created_at.replace(tzinfo=UTC)
            first.status = JobStatus.COMPLETED
            await session.commit()
        # 重建外层装配也不能清掉冷却，已完成的任务同样保留十分钟窗口。
        service = SessionCustomerAdminService(factory, cipher)
        with pytest.raises(CustomerConflictError):
            await service.refresh_context(7, administrator, now=start + timedelta(minutes=9))
        # 入队异常回滚后，不应留下不存在作业的冷却记录。
        with (
            patch.object(SQLAlchemyJobRepository, "enqueue", side_effect=RuntimeError("入队失败")),
            pytest.raises(RuntimeError, match="入队失败"),
        ):
            await service.refresh_context(8, administrator, now=start + timedelta(minutes=9))
        await service.refresh_context(8, administrator, now=start + timedelta(minutes=9))
        await service.refresh_context(7, administrator, now=start + timedelta(minutes=10))
        async with factory() as session:
            assert await session.scalar(select(func.count(Job.id))) == 3
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_memory_tab_shows_the_latest_manual_refresh_job_state() -> None:
    """AC14：记忆页签读到这位客户最近一次手动整理的任务状态；自动维护与别人的任务不算。"""
    from homestay_bot.application import SessionCustomerAdminService
    from homestay_bot.domain.enums import JobStatus
    from homestay_bot.domain.models import Job
    from homestay_bot.services.customer_admin_service import CustomerDetailRequest

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    administrator = SimpleNamespace(id=1, role=EmployeeRole.ADMIN, is_active=True)
    try:
        async with factory() as session:
            session.add_all([
                Customer(id=7, display_name="客户甲"),
                Customer(id=8, display_name="客户乙"),
            ])
            # 每小时自动维护用的是另一种去重键，不能冒充「这次手动整理」。
            session.add(Job(
                job_type="customer_context_refresh", payload={"customer_id": 7},
                dedupe_key="customer-maintenance:7:hourly", status=JobStatus.COMPLETED,
                attempts=1, available_at=datetime.now(UTC),
            ))
            await session.commit()
        service = SessionCustomerAdminService(factory, cipher)

        async def memory_tab():
            detail = await service.get_detail(
                CustomerDetailRequest(7, "memory", None), administrator
            )
            return detail["context_refresh_job"]

        assert await memory_tab() is None

        await service.refresh_context(8, administrator, now=datetime.now(UTC))
        assert await memory_tab() is None

        await service.refresh_context(7, administrator, now=datetime.now(UTC))
        pending = await memory_tab()
        assert pending["status"] is JobStatus.PENDING
        assert pending["created_at"].tzinfo is not None

        async with factory() as session:
            job = await session.scalar(
                select(Job).where(Job.dedupe_key.startswith("customer-context-refresh:7:"))
            )
            job.status = JobStatus.FAILED
            job.last_error_code = "INTERNAL-DETAIL"
            await session.commit()
        failed = await memory_tab()
        assert failed["status"] is JobStatus.FAILED
        assert "INTERNAL-DETAIL" not in repr(failed)
        assert set(failed) == {"status", "created_at", "updated_at"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_clear_test_customer_data_removes_chat_and_orders_only_for_test_accounts():
    """清空测试号：删消息、记忆、摘要、客诉复核与订单，会话复位；非测试号拒绝且不删。"""
    from datetime import UTC, date, datetime

    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from homestay_bot.domain.enums import ConversationMode, MessageOrigin
    from homestay_bot.domain.models import (
        AuditLog,
        Base,
        Conversation,
        Customer,
        CustomerContextSummary,
        CustomerTag,
        CustomerTagLink,
        Message,
        PropertyProfile,
        StayOrder,
    )
    from homestay_bot.repositories.customers import TEST_ACCOUNT_TAG, SQLAlchemyCustomerRepository
    from homestay_bot.services.customer_errors import CustomerPermissionError

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        tag = CustomerTag(name=TEST_ACCOUNT_TAG, is_active=True)
        session.add_all([
            Customer(id=1, display_name="合成测试号"), Customer(id=2, display_name="合成真客人"),
            PropertyProfile(id=1, title="合成房"), tag,
        ])
        await session.flush()
        session.add(CustomerTagLink(customer_id=1, tag_id=tag.id))
        for customer_id in (1, 2):
            conversation = Conversation(
                customer_id=customer_id, open_kfid="kf", external_userid=f"u{customer_id}",
                mode=ConversationMode.HUMAN_ACTIVE, stay_confirmation={"status": "pending"},
            )
            session.add(conversation)
            await session.flush()
            session.add_all([
                Message(conversation_id=conversation.id, external_message_id=f"m{customer_id}",
                        origin=MessageOrigin.GUEST, message_type="text", content="合成",
                        sent_at=datetime.now(UTC)),
                StayOrder(customer_id=customer_id, property_id=1,
                          hostex_reservation_code=f"synthetic-{customer_id}",
                          stay_code=f"synthetic-{customer_id}", check_in_date=date(2026, 10, 1),
                          check_out_date=date(2026, 10, 2), status="confirmed"),
                CustomerContextSummary(customer_id=customer_id),
            ])
        await session.commit()
        repo = SQLAlchemyCustomerRepository(session)
        with pytest.raises(CustomerPermissionError):
            await repo.clear_test_customer_data(2, administrator_id=1)
        await session.rollback()
        counts = await repo.clear_test_customer_data(1, administrator_id=1)
        await session.commit()
        assert counts["messages"] == 1 and counts["stay_orders"] == 1
        assert counts["context_summaries"] == 1

        async def count(model, **where):
            """按客户或会话统计剩余行数。"""
            statement = select(func.count()).select_from(model)
            for key, value in where.items():
                statement = statement.where(getattr(model, key) == value)
            return await session.scalar(statement)

        assert await count(StayOrder, customer_id=1) == 0
        assert await count(StayOrder, customer_id=2) == 1
        # 消息行保留、只抹正文：企业微信重复拉到同一编号时必须被认出是旧消息，
        # 不能再当新消息回复（2026-09-29 清空测试号后 15 条旧消息被重放）。
        assert await count(Message) == 2
        assert await session.scalar(
            select(Message.content).where(Message.external_message_id == "m1")
        ) is None
        from homestay_bot.repositories.conversations import SQLAlchemyMessageRepository
        from homestay_bot.services.message_service import IncomingMessage, MessageService

        replay = IncomingMessage(
            msgid="m1", open_kfid="kf", external_userid="u1", origin=MessageOrigin.GUEST,
            msgtype="text", content="合成", sent_at=datetime.now(UTC),
        )
        test_conversation_id = await session.scalar(
            select(Conversation.id).where(Conversation.customer_id == 1)
        )
        assert await MessageService(SQLAlchemyMessageRepository(session)).record_incoming(
            test_conversation_id, replay
        ) is False
        assert await count(CustomerContextSummary, customer_id=2) == 1
        cleared = await session.scalar(select(Conversation).where(Conversation.customer_id == 1))
        assert cleared.mode is ConversationMode.BOT_ACTIVE and cleared.stay_confirmation is None
        kept = await session.scalar(select(Conversation).where(Conversation.customer_id == 2))
        assert kept.mode is ConversationMode.HUMAN_ACTIVE
        audit = await session.scalar(
            select(AuditLog).where(AuditLog.action == "customer.test_data_cleared")
        )
        assert audit.target_id == "1" and audit.details["messages"] == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_customer_service_tasks_keep_eligibility_fields_owner_and_latest_fifty() -> None:
    """真实服务页投影应补资格字段，同时保持客户归属、五十条上限和日期编号倒序。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        customer = Customer(display_name="本客户")
        other = Customer(display_name="其他客户")
        room = PropertyProfile(id=101, title="测试房间")
        session.add_all([customer, other, room])
        await session.flush()
        tasks = [
            BusinessTask(
                customer_id=customer.id,
                task_type=BusinessTaskType.CLEANING,
                status=BusinessTaskStatus.COMPLETED,
                property_id=room.id,
                service_date=date(2026, 10, 2),
                archived_at=datetime(2026, 10, 1, tzinfo=UTC),
                description="原始说明不应进入客户服务投影",
            )
            for _ in range(51)
        ]
        foreign = BusinessTask(
            customer_id=other.id,
            task_type=BusinessTaskType.CLEANING,
            status=BusinessTaskStatus.COMPLETED,
            property_id=room.id,
            service_date=date(2026, 10, 3),
            description="其他客户任务",
        )
        session.add_all([*tasks, foreign])
        await session.flush()
        # 更晚日期即使编号更小也应排在最前，随后以编号倒序排列。
        tasks[0].service_date = date(2026, 10, 4)
        await session.flush()

        detail = await SQLAlchemyCustomerRepository(session).customer_detail(
            customer.id, tab="service"
        )
        rows = detail["tasks"]
        assert len(rows) == 50
        assert [row["id"] for row in rows] == [tasks[0].id, *[item.id for item in tasks[2:][::-1]]]
        assert foreign.id not in [row["id"] for row in rows]
        assert all(row["property_id"] == 101 and row["archived_at"] is not None for row in rows)
        assert all("description" not in row for row in rows)

        from homestay_bot.services.customer_admin_service import CustomerAdminService

        CustomerAdminService._localize_detail(detail)
        assert all(row["status_enum"] is BusinessTaskStatus.COMPLETED for row in rows)
        assert all(row["eligible_actions"] == frozenset({"archive", "purge"}) for row in rows)
    await engine.dispose()


async def test_tag_retry_rechecks_links_without_clearing_other_work(sqlite_factory) -> None:
    """旧添加重试必须按最新意图删除，且不能清掉另一笔新增标签的待同步状态。"""
    from unittest.mock import AsyncMock

    from homestay_bot.services.customer_tag_sync import CustomerTagSyncService

    async with sqlite_factory() as session:
        customer = Customer(display_name="合成客户")
        session.add_all([
            customer, Employee(id=1, name="管理员", wecom_userid="admin", role=EmployeeRole.ADMIN),
            CustomerIdentity(customer=customer, provider=CustomerIdentityProvider.WECOM_CONTACT,
                             external_id="contact", is_verified=True),
            CustomerTag(id=1, name="甲", wecom_tag_id="a"),
            CustomerTag(id=2, name="乙", wecom_tag_id="b"),
        ])
        await session.flush()
        repo = SQLAlchemyCustomerRepository(session)
        added, removed, _ = await repo.replace_tags(customer.id, [1], 1)
        old = {"customer_id": customer.id, "add_tag_ids": added, "remove_tag_ids": removed}
        api = AsyncMock()
        service = CustomerTagSyncService(repo, api)
        api.mark_tags.side_effect = [TimeoutError(), None]
        with pytest.raises(TimeoutError):
            await service.handle(old)
        await repo.replace_tags(customer.id, [2], 1)
        await session.commit()
        await service.handle(old)
        api.mark_tags.assert_awaited_with("contact", add_tag_ids=[], remove_tag_ids=["a"])
        assert (await session.get(CustomerTagLink, (customer.id, 2))).sync_pending
