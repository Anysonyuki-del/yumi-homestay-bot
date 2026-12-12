"""验证 AI 调试前后生产业务表保持不变且外部写接口不可达。"""

import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from homestay_bot import application as application_module
from homestay_bot.application import (
    ReadOnlySessionFaqCandidateRepository,
    SessionDebugAuditRepository,
    SessionDebugPropertyRepository,
    SessionFaqCandidateRepository,
    build_application_runtime_bundle,
)
from homestay_bot.domain.enums import (
    ApprovalStatus,
    BusinessTaskStatus,
    BusinessTaskType,
    ComplaintReviewStatus,
    ConversationMode,
    EmployeeRole,
    JobStatus,
    KnowledgeCandidateStatus,
    Language,
    MessageOrigin,
)
from homestay_bot.domain.models import (
    AuditLog,
    Base,
    BookingApproval,
    BusinessTask,
    ComplaintReview,
    Conversation,
    Employee,
    Job,
    KnowledgeCandidate,
    Message,
    PropertyProfile,
)
from homestay_bot.domain.runtime_config import RuntimeConfigSnapshot
from homestay_bot.integrations.deepseek_client import AssistantDecision
from homestay_bot.services import runtime_clients
from homestay_bot.services.admin_debug_service import (
    AdminDebugRateLimiter,
    AdminDebugService,
    DebugCustomerMode,
    DebugPreviewCommand,
)
from homestay_bot.services.faq_candidate_context import FaqCandidateContextService
from homestay_bot.services.runtime_clients import RuntimeClientRegistry

# 只读生产链测试始终使用未来两天，避免固定日期随时间失效。
_READ_ONLY_LOCAL_TODAY = date.today()
_READ_ONLY_CHECK_IN_DATE = _READ_ONLY_LOCAL_TODAY + timedelta(days=1)
_READ_ONLY_CHECK_OUT_DATE = _READ_ONLY_LOCAL_TODAY + timedelta(days=2)


class FailFastWrites:
    """任何消息、转人工、下单或标签写操作都会立即让测试失败。"""

    async def send_text(self, *args, **kwargs):
        """禁止发送客人消息。"""
        raise AssertionError("send_text 不得调用")

    async def transfer(self, *args, **kwargs):
        """禁止转人工。"""
        raise AssertionError("transfer 不得调用")

    async def create_reservation(self, *args, **kwargs):
        """禁止创建订单。"""
        raise AssertionError("create_reservation 不得调用")

    async def mark_tag(self, *args, **kwargs):
        """禁止修改客户标签。"""
        raise AssertionError("mark_tag 不得调用")


class ReadOnlyAssistant:
    """模拟模型预览，仅写当前请求 trace sink。"""

    async def respond(self, **kwargs):
        """返回固定决定，不访问任何生产服务。"""
        return AssistantDecision(
            reply_text="仅预览",
            language=Language.ZH,
            intent="faq",
            confidence=0.9,
        )


class Registry:
    """提供包含 fail-fast 写客户端的固定 revision bundle。"""

    def __init__(self) -> None:
        """保存不可触达的写接口。"""
        forbidden = FailFastWrites()
        self.bundle = SimpleNamespace(
            revision=3,
            debug_assistant=ReadOnlyAssistant(),
            wecom=forbidden,
            hostex=forbidden,
            contact_client=forbidden,
        )

    @asynccontextmanager
    async def acquire(self):
        """提供一次固定 bundle 租约。"""
        yield self.bundle


_BUSINESS_MODELS = (Conversation, Message, Job, BusinessTask, ComplaintReview, BookingApproval)
_EXPIRED_CANDIDATE_QUESTION = "可以提前寄存行李吗？"
# 纯服务只允许写安全审计；生产 bundle 外调可能记录 ExternalRequest。
SERVICE_ALLOWED_TABLES = frozenset({"audit_logs"})
PRODUCTION_ALLOWED_TABLES = frozenset({"audit_logs", "external_requests"})
_DML = re.compile(
    r"^\s*(INSERT|UPDATE|DELETE)\b(?:\s+OR\s+\w+)?\s+(?:INTO\s+|FROM\s+)?[\"`]?(\w+)",
    re.IGNORECASE,
)


class DmlAllowlistGuard:
    """允许表白名单 DML 守卫：命中非允许表时先记录 (op, table) 再抛异常阻断。

    先记录后阻断是为了穿透吞错：被调用方 `except Exception` 吞掉的违规写入仍留在
    `violations` 里，预览返回后断言 `violations == []` 必然变红。
    """

    def __init__(self, engine: AsyncEngine, allowed: frozenset[str]) -> None:
        """在引擎的同步层挂载执行前钩子。"""
        self.allowed = allowed
        self.violations: list[tuple[str, str]] = []
        self.armed = False
        event.listen(engine.sync_engine, "before_cursor_execute", self._check)

    def _check(self, conn, cursor, statement, parameters, context, executemany) -> None:
        """解析语句头部的操作与表名，非允许表一律拦截。"""
        match = _DML.match(statement)
        if not self.armed or match is None:
            return
        table = match.group(2).lower()
        if table not in self.allowed:
            self.violations.append((match.group(1).upper(), table))
            raise PermissionError(f"DML 守卫拦截：{match.group(1).upper()} {table}")


async def seed_world(factory) -> None:
    """预种管理员、房源与六张业务表各一行，供全字段快照比对。"""
    now = datetime(2026, 8, 1, tzinfo=UTC)
    async with factory() as session:
        session.add_all(
            [
                Employee(
                    id=1,
                    wecom_userid="admin",
                    name="管理员",
                    role=EmployeeRole.ADMIN,
                    is_active=True,
                ),
                PropertyProfile(id=11, title="江汉路一号房", room_number="301", is_active=True),
                Conversation(
                    id=1,
                    open_kfid="kf",
                    external_userid="guest",
                    language=Language.ZH,
                    mode=ConversationMode.BOT_ACTIVE,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Message(
                    conversation_id=1,
                    external_message_id="m-1",
                    origin=MessageOrigin.GUEST,
                    message_type="text",
                    message_metadata={},
                    sent_at=now,
                ),
                Job(job_type="seed", payload={"k": 1}, status=JobStatus.PENDING, available_at=now),
                BusinessTask(
                    task_type=BusinessTaskType.MAINTENANCE,
                    status=BusinessTaskStatus.PENDING_CONFIRMATION,
                    property_id=11,
                    description="种子维修任务",
                ),
                ComplaintReview(
                    conversation_id=1,
                    source_message_id="m-1",
                    reason="complaint",
                    risk_level="high",
                    status=ComplaintReviewStatus.PENDING_ANALYSIS,
                ),
                BookingApproval(
                    approval_code="A-1",
                    conversation_id=1,
                    status=ApprovalStatus.PENDING,
                    check_in_date=date(2026, 9, 1),
                    check_out_date=date(2026, 9, 2),
                    number_of_guests=2,
                    room_type_preference="大床房",
                ),
                # 关闭期已满的 FAQ 候选：客人路径下一次读取会把它重开并清零累计数，
                # 调试预览必须只读看到它、绝不触发这次重开写库。
                KnowledgeCandidate(
                    id=1,
                    canonical_key="expired-snoozed",
                    canonical_question=_EXPIRED_CANDIDATE_QUESTION,
                    category="入住",
                    status=KnowledgeCandidateStatus.SNOOZED,
                    snoozed_until=now,
                    total_occurrences=7,
                ),
            ]
        )
        await session.commit()


async def snapshot(session) -> dict[str, list[tuple[object, ...]]]:
    """六张业务表与 FAQ 候选表的全字段逐行快照（按主键排序）。"""
    rows: dict[str, list[tuple[object, ...]]] = {}
    for model in (*_BUSINESS_MODELS, KnowledgeCandidate):
        result = await session.execute(
            text(f"SELECT * FROM {model.__tablename__} ORDER BY id")  # noqa: S608
        )
        rows[model.__tablename__] = [tuple(row) for row in result]
    return rows


async def build_world(allowed: frozenset[str]):
    """建内存库、预种数据、取快照并挂载守卫。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await seed_world(factory)
    async with factory() as session:
        before = await snapshot(session)
    assert all(before[model.__tablename__] for model in _BUSINESS_MODELS)
    guard = DmlAllowlistGuard(engine, allowed)
    guard.armed = True
    return engine, factory, before, guard


async def counts(session) -> dict[str, int]:
    """统计六张生产业务表，明确排除允许新增的安全 AuditLog。"""
    models = (Conversation, Message, Job, BusinessTask, ComplaintReview, BookingApproval)
    return {
        model.__tablename__: int(await session.scalar(select(func.count(model.id))) or 0)
        for model in models
    }


class RecordingAssistant(ReadOnlyAssistant):
    """记录模型确有调用。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def respond(self, **kwargs):
        """计数后返回固定决定。"""
        self.calls += 1
        return await super().respond(**kwargs)


@pytest.mark.asyncio
async def test_preview_changes_only_safe_audit_log() -> None:
    """白名单守卫下调试前后六张业务表全字段逐行一致，只新增安全审计。"""
    engine, factory, before, guard = await build_world(SERVICE_ALLOWED_TABLES)
    registry = Registry()
    assistant = RecordingAssistant()
    registry.bundle.debug_assistant = assistant
    service = AdminDebugService(
        registry=registry,
        properties=SessionDebugPropertyRepository(factory),
        audits=SessionDebugAuditRepository(factory),
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: date(2026, 8, 30),
    )
    result = await service.preview(
        DebugPreviewCommand(
            actor_employee_id=1,
            admin_id=1,
            question="几点入住？",
            language=Language.ZH,
            property_id=11,
            check_in_date=date(2026, 8, 31),
            check_out_date=date(2026, 9, 1),
        )
    )

    async with factory() as session:
        after = await snapshot(session)
        audit_count = int(await session.scalar(select(func.count(AuditLog.id))) or 0)
    assert result.reply_text == "仅预览"
    assert assistant.calls == 1
    assert guard.violations == []
    assert after == before
    assert audit_count == 1
    await engine.dispose()


class ProductionToolCompletions:
    """模拟 SDK 首轮发起合法房态工具，次轮返回结构化决定。"""

    def __init__(self) -> None:
        """初始化请求记录。"""
        self.requests: list[dict[str, object]] = []

    async def create(self, **kwargs):
        """规划请求返回整句房态计划；主链依次返回 tool call 和 AssistantDecision JSON。"""
        if "意图规划器" in str(kwargs["messages"][0]["content"]):
            text = json.loads(kwargs["messages"][-1]["content"])["guest_text"]
            plan = {"items": [{"id": 1, "kind": "stay_query", "quote": text, "start": 0}]}
            message = SimpleNamespace(content=json.dumps(plan, ensure_ascii=False), tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])
        self.requests.append(kwargs)
        if len(self.requests) == 1:
            function = SimpleNamespace(
                name="search_availability",
                arguments=json.dumps(
                    {
                        "check_in_date": _READ_ONLY_CHECK_IN_DATE.isoformat(),
                        "check_out_date": _READ_ONLY_CHECK_OUT_DATE.isoformat(),
                    }
                ),
            )
            call = SimpleNamespace(id="debug-call-1", function=function)
            message = SimpleNamespace(
                content=None,
                tool_calls=[call],
                model_dump=lambda **kwargs: {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "debug-call-1",
                            "type": "function",
                            "function": {
                                "name": function.name,
                                "arguments": function.arguments,
                            },
                        }
                    ],
                },
            )
        else:
            payload = {
                "reply_text": "生产助手只读查询完成。",
                "language": "zh",
                "intent": "availability_query",
                "confidence": 0.95,
                "handoff_reason": None,
                "booking_fields": {
                    "check_in_date": _READ_ONLY_CHECK_IN_DATE.isoformat(),
                    "check_out_date": _READ_ONLY_CHECK_OUT_DATE.isoformat(),
                },
                "knowledge_gap": False,
                "knowledge_gap_topic": None,
                "staff_confirmation_required": False,
                "staff_confirmation_reason": None,
                "faq_candidate": False,
                "faq_candidate_id": None,
                "faq_canonical_question": None,
                "faq_category": None,
                "task_suggestion": None,
            }
            message = SimpleNamespace(
                content=json.dumps(payload, ensure_ascii=False),
                tool_calls=None,
            )
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeOpenAI:
    """提供生产 assistant 所需的无网络 OpenAI SDK 表面。"""

    instances: list["FakeOpenAI"] = []

    def __init__(self, **kwargs) -> None:
        """保存 completions fake，忽略凭证构造参数，并登记实例供断言。"""
        self.completions = ProductionToolCompletions()
        self.chat = SimpleNamespace(completions=self.completions)
        FakeOpenAI.instances.append(self)

    async def close(self) -> None:
        """允许生产 bundle 正常释放资源。"""


class FakeAnthropic:
    """提供旅游搜索构造所需的无网络 Anthropic SDK 表面。"""

    def __init__(self, **kwargs) -> None:
        """接受生产构造参数但不发起请求。"""

    async def close(self) -> None:
        """允许生产 bundle 正常释放资源。"""


class FakeRawHttp:
    """模拟由 SDK 接管前的 HTTP 客户端。"""

    async def aclose(self) -> None:
        """支持构造失败清理。"""


class HostexReadWriteSpy:
    """实现合法只读接口，并让任何写接口立即失败。"""

    def __init__(self, token: str) -> None:
        """初始化读取次数和零写入次数。"""
        self.read_calls: list[str] = []
        self.write_calls: list[str] = []

    async def list_properties(self):
        """返回生产工具可序列化的房源投影。"""
        self.read_calls.append("list_properties")
        return [
            SimpleNamespace(
                id=11,
                title="江汉路一号房",
                model_dump=lambda mode: {"id": 11, "title": "江汉路一号房"},
            )
        ]

    async def list_availabilities(self, property_ids, start_date, end_date):
        """返回生产工具可序列化的房态投影。"""
        self.read_calls.append("list_availabilities")
        return [
            SimpleNamespace(
                property_id=11,
                model_dump=lambda mode: {"property_id": 11, "available": True},
            )
        ]

    async def list_reference_prices(self, start_date, end_date, *, properties):
        """保留第三项只读接口，本测试不应使用。"""
        self.read_calls.append("list_reference_prices")
        return []

    async def create_reservation(self, *args, **kwargs):
        """禁止生产调试创建订单。"""
        self.write_calls.append("create_reservation")
        raise AssertionError("create_reservation 不得调用")

    async def mark_tag(self, *args, **kwargs):
        """禁止生产调试修改标签。"""
        self.write_calls.append("mark_tag")
        raise AssertionError("mark_tag 不得调用")

    async def aclose(self) -> None:
        """允许生产 bundle 正常释放百居易资源。"""


class WeComFailFastSpy:
    """让发送和转人工路径可观察且调用即失败。"""

    def __init__(self, *args) -> None:
        """初始化零写入记录。"""
        self.write_calls: list[str] = []

    async def send_text(self, *args, **kwargs):
        """禁止向客人发送消息。"""
        self.write_calls.append("send_text")
        raise AssertionError("send_text 不得调用")

    async def transfer(self, *args, **kwargs):
        """禁止转人工。"""
        self.write_calls.append("transfer")
        raise AssertionError("transfer 不得调用")

    async def aclose(self) -> None:
        """允许生产 bundle 正常释放企微资源。"""


class ContactFailFastSpy:
    """让客户标签写路径可观察且调用即失败。"""

    def __init__(self, *args) -> None:
        """初始化零写入记录。"""
        self.write_calls: list[str] = []

    async def mark_tag(self, *args, **kwargs):
        """禁止修改企业微信客户标签。"""
        self.write_calls.append("mark_tag")
        raise AssertionError("mark_tag 不得调用")

    async def aclose(self) -> None:
        """允许生产 bundle 正常释放客户联系资源。"""


class EmptyKnowledge:
    """为生产 assistant 提供空审核知识。"""

    async def retrieve(self, language: Language, query: str, **kwargs):
        """返回空知识列表。"""
        return []


def production_snapshot() -> RuntimeConfigSnapshot:
    """构造可通过生产 bundle 校验的完整运行配置。"""
    return RuntimeConfigSnapshot(
        deepseek_api_key="deepseek-test",
        deepseek_base_url="https://deepseek.example",
        deepseek_model="deepseek-model",
        hostex_access_token="hostex-test",
        hostex_webhook_secret_token="webhook-test",
        hostex_reconcile_interval_seconds=600.0,
        wecom_corp_id="corp-test",
        wecom_kf_secret="kf-test",
        wecom_callback_token="callback-test",
        wecom_encoding_aes_key="A" * 43,
        wecom_agent_id=100001,
        wecom_agent_secret="agent-test",
        wecom_contact_secret="contact-test",
        wecom_duty_userids="owner",
        wecom_poll_interval_seconds=10.0,
    )


class WritingFaqRepository:
    """模拟误接会写库的 FAQ 候选仓储：读取目录时顺手插入 knowledge_candidates。"""

    def __init__(self, factory) -> None:
        """保存受守卫监控的会话工厂。"""
        self.factory = factory
        self.attempts = 0

    async def list_context(self, *, now):
        """尝试违规写入；守卫抛出的异常由生产 assistant 吞掉并降级为空目录。"""
        self.attempts += 1
        async with self.factory() as session:
            session.add(
                KnowledgeCandidate(
                    canonical_key="debug-leak", canonical_question="泄漏", category="x"
                )
            )
            await session.commit()
        return []


async def build_production(monkeypatch: pytest.MonkeyPatch, *, writing_faq: bool = False):
    """装配无网络生产 bundle、预种库、快照与白名单守卫，返回测试所需全部句柄。"""
    FakeOpenAI.instances.clear()
    hostex = HostexReadWriteSpy("hostex-test")
    wecom = WeComFailFastSpy()
    contact = ContactFailFastSpy()
    monkeypatch.setattr(runtime_clients, "AsyncOpenAI", FakeOpenAI)
    monkeypatch.setattr(runtime_clients, "AsyncAnthropic", FakeAnthropic)
    monkeypatch.setattr(
        runtime_clients,
        "build_public_https_client",
        lambda policy, **kwargs: FakeRawHttp(),
    )
    monkeypatch.setattr(
        runtime_clients,
        "HostexClient",
        lambda token, **_options: hostex,
    )
    monkeypatch.setattr(runtime_clients, "WeComApiClient", lambda *args: wecom)
    monkeypatch.setattr(runtime_clients, "WeComContactClient", lambda *args: contact)
    engine, factory, before, guard = await build_world(PRODUCTION_ALLOWED_TABLES)
    writer = WritingFaqRepository(factory)
    if writing_faq:
        # 守卫自检：把生产装配里的调试侧只读仓储换成会违规写库的替身。
        monkeypatch.setattr(
            application_module, "ReadOnlySessionFaqCandidateRepository", lambda _factory: writer
        )
    # 直接走 application.py 的真实 bundle 装配，不在测试里复刻 build_runtime_client_bundle：
    # 装配把两份 FAQ 上下文传错或漏传时，这里的用例必须变红。
    bundle = await build_application_runtime_bundle(
        production_snapshot(),
        revision=9,
        factory=factory,
        callback_queue=SimpleNamespace(),
        hostex_event_recorder=SimpleNamespace(),
        knowledge=EmptyKnowledge(),
        safety_hmac_key=b"debug-test-key",
        web_search_status_setter=lambda value: None,
    )
    registry = RuntimeClientRegistry(bundle)
    service = AdminDebugService(
        registry=registry,
        properties=SessionDebugPropertyRepository(factory),
        audits=SessionDebugAuditRepository(factory),
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: _READ_ONLY_LOCAL_TODAY,
    )
    return SimpleNamespace(
        service=service,
        registry=registry,
        engine=engine,
        factory=factory,
        before=before,
        guard=guard,
        hostex=hostex,
        wecom=wecom,
        contact=contact,
        bundle=bundle,
        faq_writer=writer,
    )


def availability_command(**overrides) -> DebugPreviewCommand:
    """生产链用的合法房态提问命令。"""
    fields = {
        "actor_employee_id": 1,
        "admin_id": 1,
        "question": (
            f"{_READ_ONLY_CHECK_IN_DATE.isoformat()} 入住、"
            f"{_READ_ONLY_CHECK_OUT_DATE.isoformat()} 退房有房吗？"
        ),
        "language": Language.ZH,
        "property_id": 11,
        "check_in_date": _READ_ONLY_CHECK_IN_DATE,
        "check_out_date": _READ_ONLY_CHECK_OUT_DATE,
        **overrides,
    }
    return DebugPreviewCommand(**fields)


async def finish(world) -> tuple[dict[str, list[tuple[object, ...]]], list[AuditLog]]:
    """读取快照与审计后释放资源。"""
    try:
        async with world.factory() as session:
            after = await snapshot(session)
            audits = list((await session.scalars(select(AuditLog))).all())
    finally:
        await world.registry.close()
        await world.engine.dispose()
    return after, audits


def model_requests() -> list[dict[str, object]]:
    """本轮生产 bundle 发给模型的主链请求。"""
    return [request for item in FakeOpenAI.instances for request in item.completions.requests]


def assert_faq_context_read_only(world, after, audits) -> None:
    """到期候选经只读上下文进入模型请求，且状态、累计数和更新时间不变、无重开审计。"""
    payload = json.dumps(model_requests(), ensure_ascii=False, default=str)
    assert _EXPIRED_CANDIDATE_QUESTION in payload, "FAQ 候选上下文必须真实走通并看到到期候选"
    assert after["knowledge_candidates"] == world.before["knowledge_candidates"]
    assert [row[0] for row in after["knowledge_candidates"]] == [1]
    assert not [audit for audit in audits if audit.action == "faq_candidate.reopen"]


@pytest.mark.asyncio
async def test_production_bundle_assistant_is_read_only_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产 bundle 到真实 assistant、service 和 SQLite 全链只能执行只读工具。"""
    world = await build_production(monkeypatch)
    result = await world.service.preview(availability_command())
    after, audits = await finish(world)

    assert "江汉路一号房" in result.reply_text
    assert "房态未确认" in result.reply_text
    assert result.revision == 9
    assert [trace.name for trace in result.tool_trace] == ["search_availability"]
    assert world.hostex.read_calls == ["list_properties", "list_availabilities"]
    assert world.hostex.write_calls == []
    assert world.wecom.write_calls == []
    assert world.contact.write_calls == []
    assert world.guard.violations == []
    assert after == world.before
    assert len(audits) == 1
    assert audits[0].details["tool_names"] == ["search_availability"]
    assert model_requests()
    assert_faq_context_read_only(world, after, audits)


@pytest.mark.asyncio
async def test_application_bundle_binds_readonly_faq_repository_to_debug_assistant_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 application 装配：调试 assistant 只读 FAQ 仓储，客人 assistant 仍是会重开的仓储。"""
    world = await build_production(monkeypatch)
    try:
        guest = world.bundle.assistant._faq_candidate_context
        debug = world.bundle.debug_assistant._faq_candidate_context
        assert isinstance(guest, FaqCandidateContextService)
        assert isinstance(debug, FaqCandidateContextService)
        assert type(guest._repository) is SessionFaqCandidateRepository
        assert type(debug._repository) is ReadOnlySessionFaqCandidateRepository
        assert world.bundle.debug_assistant is not world.bundle.assistant
    finally:
        await finish(world)


@pytest.mark.asyncio
async def test_production_bundle_in_house_repair_respects_dml_allowlist_and_seeded_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """报修态模拟上下文经生产 assistant 送进模型信封，且全程零业务写入、零外部写。"""
    world = await build_production(monkeypatch)
    result = await world.service.preview(
        availability_command(
            # 含明确日期的独立房态问题会被生产链有意剥离客户上下文，这里用报修进度提问。
            question="刚才报修的房间空调，师傅大概什么时候能过来处理？",
            customer_mode=DebugCustomerMode.IN_HOUSE_REPAIR,
            check_in_date=None,
            check_out_date=None,
        )
    )
    after, audits = await finish(world)

    requests = model_requests()
    assert requests, "模型必须确有调用"
    envelope = str(requests[0]["messages"][-1]["content"])
    assert "simulated_debug" in envelope and "confirmed_stay" in envelope
    assert result.customer_mode_label == "模拟在住且报修中"
    assert (result.check_in_date, result.check_out_date) == (
        _READ_ONLY_LOCAL_TODAY,
        _READ_ONLY_LOCAL_TODAY + timedelta(days=1),
    )
    assert world.guard.violations == []
    assert after == world.before
    assert len(audits) == 1 and audits[0].details["succeeded"] is True
    assert_faq_context_read_only(world, after, audits)
    assert world.hostex.write_calls == []
    assert world.wecom.write_calls == []
    assert world.contact.write_calls == []


@pytest.mark.asyncio
async def test_dml_allowlist_guard_catches_business_update_candidate_insert_and_swallowed_faq_context_write(  # noqa: E501
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """守卫自检：六表 UPDATE、候选表 INSERT 被拦截记录；吞错路径的违规写入同样留痕。"""
    engine, factory, _, guard = await build_world(SERVICE_ALLOWED_TABLES)
    for model in _BUSINESS_MODELS:
        async with factory() as session:
            with pytest.raises(PermissionError):
                await session.execute(update(model).where(model.id == 1).values(id=1))
    async with factory() as session:
        session.add(KnowledgeCandidate(canonical_key="k", canonical_question="q", category="c"))
        with pytest.raises(PermissionError):
            await session.commit()
    assert guard.violations == [
        *[("UPDATE", model.__tablename__) for model in _BUSINESS_MODELS],
        ("INSERT", "knowledge_candidates"),
    ]
    await engine.dispose()

    # 真实 DeepSeekGuestAssistant._build_faq_candidate_context 会吞掉异常、预览照常成功；
    # 先记录后阻断让违规仍可见，常规用例的 `violations == []` 断言因此必红。
    world = await build_production(monkeypatch, writing_faq=True)
    result = await world.service.preview(availability_command())
    after, _ = await finish(world)
    assert result.revision == 9
    assert world.faq_writer.attempts >= 1
    assert ("INSERT", "knowledge_candidates") in world.guard.violations
    assert after == world.before
