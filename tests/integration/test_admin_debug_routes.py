"""验证管理员 AI 调试路由的权限、CSRF、缓存和脱敏边界。"""

import asyncio
import re
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, timedelta

import pytest
from admin_auth_helpers import configure_admin_auth, login_admin
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from homestay_bot.domain.enums import EmployeeRole, Language
from homestay_bot.integrations.deepseek_client import AssistantToolTrace
from homestay_bot.routes.admin_debug import router as admin_debug_router
from homestay_bot.routes.employee_auth import router as auth_router
from homestay_bot.services.admin_debug_service import (
    AdminDebugRateLimiter,
    AdminDebugService,
    DebugPreviewResult,
    DebugProperty,
)


class DebugServiceStub:
    """返回固定安全调试结果并记录命令。"""

    def __init__(self) -> None:
        """初始化调用记录。"""
        self.commands = []

    async def list_properties(self):
        """返回房源安全投影。"""
        return (DebugProperty(11, "江汉路一号房"),)

    def local_today(self) -> date:
        """固定武汉今日（周二），便于断言快捷日期。"""
        return date(2026, 8, 11)

    async def preview(self, command):
        """保存命令并返回不触发生产写操作的固定结果。"""
        self.commands.append(command)
        return DebugPreviewResult(
            reply_text="当前有房，请稍候确认具体房型。<script>alert(2)</script>",
            guest_messages=(
                "当前有房，请稍候确认具体房型。",
                "第二条<script>alert(2)</script>",
            ),
            simulated_action=None,
            intent="availability_query",
            confidence=0.9,
            knowledge_gap=False,
            tool_trace=(
                AssistantToolTrace(
                    name="search_availability",
                    succeeded=True,
                    duration_ms=5,
                    check_in_date=date(2026, 8, 12),
                    check_out_date=date(2026, 8, 13),
                ),
            ),
            selected_property_id=11,
            selected_property_title="江汉路一号房",
            check_in_date=date(2026, 8, 12),
            check_out_date=date(2026, 8, 13),
            staff_confirmation_required=True,
            faq_candidate=True,
            faq_candidate_id=23,
            revision=7,
            echoed_question="明天有房吗？<script>alert(1)</script>",
            staff_confirmation_label="房态结果需人工确认",
        )


class GetMustNotPreviewStub(DebugServiceStub):
    """验证 GET 只能读取本地房源投影，不能触发模型或外联。"""

    async def preview(self, command):
        """GET 若误触发预览则立即失败。"""
        raise AssertionError("GET 不得触发模型或网络")


class MissingFaqStub(DebugServiceStub):
    """返回没有 FAQ 候选字段的安全结果。"""

    async def preview(self, command):
        """清空可选 FAQ 字段以验证模板 fallback。"""
        result = await super().preview(command)
        return replace(result, faq_candidate=False, faq_candidate_id=None)


class FailingPropertyListStub(DebugServiceStub):
    """模拟房源列表异常且正文携带敏感内容。"""

    async def list_properties(self):
        """抛出必须由 SafeRoute 收敛的普通异常。"""
        raise RuntimeError("property-list-UID-secret?token=raw")


class CancelledPropertyListStub(DebugServiceStub):
    """模拟请求任务在读取房源列表时被取消。"""

    async def list_properties(self):
        """取消信号必须继续传播，不能伪装成 503。"""
        raise asyncio.CancelledError


class FailingConsumeCsrf:
    """模拟 POST 消费 nonce 时发生普通异常。"""

    async def issue(
        self,
        purpose: str,
        *,
        admin_id: int | None,
        evict_oldest_in_scope: bool = False,
        ttl: timedelta | None = None,
    ) -> str:
        """允许先渲染 GET 表单。"""
        return "csrf-post-exception"

    async def consume(
        self,
        token: str,
        purpose: str,
        *,
        admin_id: int | None,
    ) -> bool:
        """抛出携敏感正文异常。"""
        raise RuntimeError("csrf-UID-secret?token=raw")


class RoutePropertyStub:
    """为真实 route service 提供本地房源投影，并记录实际查询过的房源编号。"""

    def __init__(self) -> None:
        """初始化查询记录：超出 BigInteger 的编号绝不允许到达仓储。"""
        self.requested: list[int] = []

    async def list_debug_properties(self):
        """返回一个启用房源。"""
        return (DebugProperty(11, "江汉路一号房"),)

    async def get_debug_property(self, property_id: int):
        """按编号读取固定房源。"""
        self.requested.append(property_id)
        return DebugProperty(11, "江汉路一号房") if property_id == 11 else None

    async def list_debug_room_numbers(self) -> frozenset[str]:
        """只有 301 是启用房号。"""
        return frozenset({"301"})


class RouteAuditStub:
    """接受安全审计元数据。"""

    async def record_debug_preview(self, **details):
        """测试无需持久化审计。"""


class RouteAssistantStub:
    """返回固定预览用于真实限频服务。"""

    async def respond(self, **kwargs):
        """生成固定客服决定。"""
        from homestay_bot.integrations.deepseek_client import AssistantDecision

        return AssistantDecision(
            reply_text="仅预览",
            language=Language.ZH,
            intent="faq",
            confidence=0.9,
        )


class RouteRegistryStub:
    """提供固定 revision 助手。"""

    @asynccontextmanager
    async def acquire(self):
        """租用一次固定 bundle。"""
        yield type("Bundle", (), {"revision": 1, "debug_assistant": RouteAssistantStub()})()


def build_client(role: EmployeeRole = EmployeeRole.ADMIN) -> TestClient:
    """装配真实管理员认证与调试路由。"""
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="debug-route-secret")
    app.include_router(auth_router)
    app.include_router(admin_debug_router)
    configure_admin_auth(app, role)
    app.state.admin_debug_service = DebugServiceStub()
    return TestClient(app)


def csrf_token(html: str) -> str:
    """提取服务端签发的一次性调试 nonce。"""
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def test_debug_page_is_admin_only_no_store_and_explains_side_effects() -> None:
    """页面仅管理员可见，并说明费用、零发送和零订单修改。"""
    client = build_client()
    anonymous = client.get(
        "/employee/admin/debug",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert anonymous.status_code == 303
    login_admin(client, next_path="/employee/admin/debug")

    response = client.get("/employee/admin/debug")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "少量模型费用" in response.text
    assert "不会向客人发送消息" in response.text
    assert "不会修改订单" in response.text
    staff = build_client(EmployeeRole.STAFF)
    login_admin(staff, next_path="/employee/admin/debug")
    assert staff.get("/employee/admin/debug").status_code == 403


def test_debug_post_consumes_atomic_csrf_and_never_echoes_invalid_input() -> None:
    """POST 必须消费一次性 nonce，重放和超长输入都不得回显原文。"""
    client = build_client()
    login_admin(client, next_path="/employee/admin/debug")
    page = client.get("/employee/admin/debug")
    token = csrf_token(page.text)
    data = {
        "csrf_token": token,
        "question": "明天有房吗？",
        "language": "zh",
        "property_id": "11",
        "check_in_date": "2026-08-12",
        "check_out_date": "2026-08-13",
    }

    response = client.post("/employee/admin/debug", data=data)
    replay = client.post("/employee/admin/debug", data=data)
    secret = "UID-SECRET-RAW" * 200
    fresh = csrf_token(client.get("/employee/admin/debug").text)
    invalid = client.post(
        "/employee/admin/debug",
        data={**data, "csrf_token": fresh, "question": secret},
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "当前有房" in response.text
    assert "FAQ 候选：是" in response.text
    assert "候选编号 23" in response.text
    assert "共 2 条" in response.text
    # 气泡与回显都经 Jinja2 自动转义，绝不注入可执行脚本。
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "第二条&lt;script&gt;alert(2)&lt;/script&gt;" in response.text
    assert "<script>alert" not in response.text
    assert replay.status_code == 409
    assert replay.headers["cache-control"] == "no-store"
    assert invalid.status_code == 422
    assert secret not in invalid.text


def test_debug_get_never_calls_preview_or_external_connection() -> None:
    """打开页面只能获取本地表单投影，不能执行任何连接测试。"""
    client = build_client()
    client.app.state.admin_debug_service = GetMustNotPreviewStub()
    login_admin(client, next_path="/employee/admin/debug")

    response = client.get("/employee/admin/debug")

    assert response.status_code == 200


def test_debug_route_enforces_real_per_admin_rate_limit() -> None:
    """两个有效 nonce 也不能绕过同一管理员的模型费用限额。"""
    client = build_client()
    client.app.state.admin_debug_service = AdminDebugService(
        registry=RouteRegistryStub(),
        properties=RoutePropertyStub(),
        audits=RouteAuditStub(),
        limiter=AdminDebugRateLimiter(limit=1),
        local_date_provider=lambda: date(2026, 8, 11),
    )
    login_admin(client, next_path="/employee/admin/debug")
    data = {
        "question": "几点入住？",
        "language": "zh",
        "property_id": "11",
        "check_in_date": "2026-08-12",
        "check_out_date": "2026-08-13",
    }
    first_token = csrf_token(client.get("/employee/admin/debug").text)
    first = client.post(
        "/employee/admin/debug", data={**data, "csrf_token": first_token}
    )
    second_token = csrf_token(client.get("/employee/admin/debug").text)
    second = client.post(
        "/employee/admin/debug", data={**data, "csrf_token": second_token}
    )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["cache-control"] == "no-store"


def test_debug_template_falls_back_when_faq_fields_are_missing() -> None:
    """无候选时模板必须显示受控 fallback，不能渲染 None。"""
    client = build_client()
    client.app.state.admin_debug_service = MissingFaqStub()
    login_admin(client, next_path="/employee/admin/debug")
    token = csrf_token(client.get("/employee/admin/debug").text)

    response = client.post(
        "/employee/admin/debug",
        data={
            "csrf_token": token,
            "question": "几点入住？",
            "language": "zh",
        },
    )

    assert response.status_code == 200
    assert "FAQ 候选：否" in response.text
    assert "候选编号" not in response.text
    assert '<details class="debug-disclosure" open>' in response.text
    assert "None" not in response.text


def test_safe_route_converts_get_exception_to_no_store_503(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """GET 普通异常必须安全降级，响应和日志均不得含异常正文。"""
    client = build_client()
    client.app.state.admin_debug_service = FailingPropertyListStub()
    login_admin(client, next_path="/employee/admin/debug")

    with caplog.at_level("WARNING", logger="homestay_bot.routes.admin_debug"):
        response = client.get("/employee/admin/debug")

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert "error_type=RuntimeError" in caplog.text
    assert "property-list-UID-secret" not in response.text
    assert "property-list-UID-secret" not in caplog.text


def test_safe_route_converts_post_exception_to_no_store_503(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """POST 普通异常也必须由外层统一安全收敛。"""
    client = build_client()
    login_admin(client, next_path="/employee/admin/debug")
    client.app.state.admin_csrf_service = FailingConsumeCsrf()
    token = csrf_token(client.get("/employee/admin/debug").text)

    with caplog.at_level("WARNING", logger="homestay_bot.routes.admin_debug"):
        response = client.post(
            "/employee/admin/debug",
            data={"csrf_token": token, "question": "几点入住？", "language": "zh"},
        )

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert "error_type=RuntimeError" in caplog.text
    assert "csrf-UID-secret" not in response.text
    assert "csrf-UID-secret" not in caplog.text


def test_safe_route_does_not_swallow_request_cancellation() -> None:
    """CancelledError 不是普通异常，必须继续传播给请求执行器。"""
    client = build_client()
    client.app.state.admin_debug_service = CancelledPropertyListStub()
    login_admin(client, next_path="/employee/admin/debug")

    with pytest.raises(FutureCancelledError):
        client.get("/employee/admin/debug")


# ---------------------------------------------------------------------------
# 调试台一期：CSRF 淘汰与 409 原地重渲染、端点内校验、状态矩阵、GET 预设
# ---------------------------------------------------------------------------

_HOSTILE = "HOSTILE-RAW-7f3a"


class ScriptedAssistant:
    """按队列返回决定或抛出异常，记录调用次数。"""

    def __init__(self, *outcomes: object) -> None:
        """保存结果队列；队列耗尽后返回固定普通决定。"""
        self.outcomes = list(outcomes)
        self.calls = 0

    async def respond(self, **kwargs):
        """依次弹出结果；异常直接抛出。"""
        from homestay_bot.integrations.deepseek_client import AssistantDecision

        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome or AssistantDecision(
            reply_text="仅预览", language=Language.ZH, intent="faq", confidence=0.9
        )


class ScriptedRegistry:
    """提供固定 revision 与可编排助手的租约。"""

    def __init__(self, assistant: ScriptedAssistant) -> None:
        """保存助手。"""
        self.assistant = assistant

    @asynccontextmanager
    async def acquire(self):
        """租用一次固定 bundle。"""
        yield type("Bundle", (), {"revision": 1, "debug_assistant": self.assistant})()


def real_service_client(*outcomes: object, limit: int = 10):
    """装配真实 AdminDebugService 与真实限频器，返回已登录客户端和助手。"""
    client = build_client()
    assistant = ScriptedAssistant(*outcomes)
    client.app.state.admin_debug_service = AdminDebugService(
        registry=ScriptedRegistry(assistant),
        properties=RoutePropertyStub(),
        audits=RouteAuditStub(),
        limiter=AdminDebugRateLimiter(limit=limit),
        local_date_provider=lambda: date(2026, 8, 11),
    )
    login_admin(client, next_path="/employee/admin/debug")
    return client, assistant


def post_debug(client: TestClient, token: str, **fields: str):
    """提交一次调试表单，默认是合法的空白新客提问。"""
    data = {"csrf_token": token, "question": "几点入住？", "language": "zh", **fields}
    return client.post("/employee/admin/debug", data=data)


def assert_no_store(response) -> None:
    """全路径必须带双缓存头。"""
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"


def test_debug_get_evicts_oldest_csrf_after_eight_refreshes_without_429() -> None:
    """连续刷新超过作用域上限不再 429；被淘汰的最旧表单再提交得到 409。"""
    client = build_client()
    login_admin(client, next_path="/employee/admin/debug")
    first = csrf_token(client.get("/employee/admin/debug").text)
    pages = [client.get("/employee/admin/debug") for _ in range(12)]

    assert [page.status_code for page in pages] == [200] * 12
    replay = post_debug(client, first)
    assert replay.status_code == 409
    latest = csrf_token(pages[-1].text)
    assert post_debug(client, latest).status_code == 200


def test_debug_409_replay_rerenders_with_fresh_usable_csrf_preserves_rate_limit_and_429_when_pool_full(  # noqa: E501
) -> None:
    """缺失、超长、重放、跨管理员 nonce 都原地 409：新 nonce 可用、零回显、不扣额度。"""
    import asyncio as aio

    from homestay_bot.services.admin_csrf import AdminCsrfCapacityError

    client, assistant = real_service_client(limit=1)
    csrf = client.app.state.admin_csrf_service
    used = csrf_token(client.get("/employee/admin/debug").text)
    assert post_debug(client, used).status_code == 200
    other_admin = aio.run(csrf.issue("admin-debug-preview", admin_id=2))

    for bad in ("", "x" * 257, used, other_admin):
        response = post_debug(client, bad, question=f"{_HOSTILE} 几点入住？")
        assert response.status_code == 409
        assert_no_store(response)
        assert _HOSTILE not in response.text
        assert "表单已过期或已提交过" in response.text
        fresh = csrf_token(response.text)
        assert fresh not in (bad, used)
    assert assistant.calls == 1

    # 409 页面上的新 nonce 能再次提交：到达服务层后因额度已用完得到 429，而不是 409。
    limited = post_debug(client, fresh)
    assert limited.status_code == 429
    assert_no_store(limited)

    class FullPool:
        """全局配额池满：签发失败，消费总是失败。"""

        async def issue(self, purpose, *, admin_id, evict_oldest_in_scope=False, ttl=None):
            """模拟全局容量耗尽。"""
            raise AdminCsrfCapacityError("full")

        async def consume(self, token, purpose, *, admin_id):
            """令牌无效。"""
            return False

    client.app.state.admin_csrf_service = FullPool()
    full = post_debug(client, "stale-token")
    assert full.status_code == 429
    assert_no_store(full)
    assert "csrf_token" not in full.text


def test_debug_concurrent_csrf_replay_only_one_wins(tmp_path) -> None:
    """真实 SQLite CSRF 仓储上，同一 nonce 并发提交两次只有一次成功。"""
    import asyncio as aio

    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from homestay_bot.application import SessionAdminCsrfService
    from homestay_bot.domain.models import AdminCredential, Base, Employee

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'csrf.sqlite3'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def seed() -> None:
        """建表并预种员工与后台凭证，满足 nonce 外键。"""
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory() as session:
            session.add(
                Employee(id=1, wecom_userid="admin", name="管理员", role=EmployeeRole.ADMIN)
            )
            await session.flush()
            session.add(
                AdminCredential(id=1, employee_id=1, username="admin", password_hash="x")
            )
            await session.commit()

    aio.run(seed())
    client = build_client()
    client.app.state.admin_csrf_service = SessionAdminCsrfService(factory)
    login_admin(client, next_path="/employee/admin/debug")
    token = csrf_token(client.get("/employee/admin/debug").text)
    cookie = "; ".join(f"{name}={value}" for name, value in client.cookies.items())

    async def race() -> list[int]:
        """在同一事件循环里并发提交同一 nonce。"""
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers={"cookie": cookie}
        ) as http:
            data = {"csrf_token": token, "question": "几点入住？", "language": "zh"}
            responses = await aio.gather(
                http.post("/employee/admin/debug", data=data),
                http.post("/employee/admin/debug", data=data),
            )
        await engine.dispose()
        return sorted(response.status_code for response in responses)

    assert aio.run(race()) == [200, 409]


def test_debug_html_escapes_bubbles_and_never_renders_forbidden_raw_fields() -> None:
    """真实服务链路：模型草稿、FAQ 标准问题、任务描述、原因原文与外部来源编号都不进页面。"""
    from datetime import UTC, datetime

    from homestay_bot.domain.enums import BusinessTaskType
    from homestay_bot.integrations.deepseek_client import AssistantDecision, TaskSuggestion
    from homestay_bot.services.reply_plan import ReplyEvidence, ReplyPart

    decision = AssistantDecision(
        reply_text="早餐<b>7:00</b>供应。",
        language=Language.ZH,
        intent="room_service",
        confidence=0.8,
        knowledge_gap=True,
        knowledge_gap_topic=f"GAP-TOPIC-{_HOSTILE}",
        staff_confirmation_required=True,
        staff_confirmation_reason=f"REASON-{_HOSTILE}",
        faq_candidate=True,
        faq_candidate_id=5,
        faq_canonical_question=f"FAQ-Q-{_HOSTILE}",
        faq_category=f"FAQ-CAT-{_HOSTILE}",
        task_suggestion=TaskSuggestion(
            task_type=BusinessTaskType.SUPPLIES, description=f"TASK-DESC-{_HOSTILE}"
        ),
        reply_parts=[
            ReplyPart(
                question=f"PART-Q-{_HOSTILE}",
                status="grounded",
                text="早餐<b>7:00</b>供应。",
                evidence=(
                    ReplyEvidence(
                        source_kind="availability",
                        source_id="call_SDK_9z",
                        fetched_at=datetime.now(UTC),
                    ),
                    ReplyEvidence(
                        source_kind="public",
                        source_id="https://t.cn/raw",
                        fetched_at=datetime.now(UTC),
                    ),
                ),
            )
        ],
    )
    client, _ = real_service_client(decision)
    token = csrf_token(client.get("/employee/admin/debug").text)
    response = post_debug(client, token, question="早餐几点？请帮我补水")

    assert response.status_code == 200
    assert "早餐&lt;b&gt;7:00&lt;/b&gt;供应。" in response.text
    assert "<b>7:00</b>" not in response.text
    assert "房态查询 #1" in response.text and "公开来源 #1" in response.text
    assert "交易类回答置信度不足" not in response.text
    assert "需人工确认（已归类）" in response.text
    assert "补充用品" in response.text
    for raw in (_HOSTILE, "call_SDK_9z", "t.cn", "PART-Q"):
        assert raw not in response.text


def test_debug_post_empty_optional_fields_compatibility_and_context_persistence() -> None:
    """浏览器提交的空串可选字段兼容为未指定；成功后保留已校验上下文并清空提问框。"""
    client = build_client()
    stub = client.app.state.admin_debug_service
    login_admin(client, next_path="/employee/admin/debug")

    token = csrf_token(client.get("/employee/admin/debug").text)
    empty = post_debug(
        client, token, property_id="", check_in_date="", check_out_date="", customer_mode="blank"
    )
    assert empty.status_code == 200
    command = stub.commands[-1]
    assert (command.property_id, command.check_in_date, command.check_out_date) == (
        None,
        None,
        None,
    )

    token = csrf_token(empty.text)
    kept = post_debug(
        client,
        token,
        question="空调不制冷",
        language="en",
        customer_mode="in_house_repair",
        property_id="11",
        check_in_date="2026-08-11",
        check_out_date="2026-08-13",
    )
    assert kept.status_code == 200
    assert stub.commands[-1].customer_mode.value == "in_house_repair"
    assert '<option value="11" selected>' in kept.text
    assert '<option value="en" selected>' in kept.text
    assert 'value="in_house_repair" checked' in kept.text
    assert 'name="check_in_date" value="2026-08-11"' in kept.text
    assert 'rows="4" placeholder="例如：请问几点可以办理入住？"></textarea>' in kept.text


def test_debug_error_matrix_400_403_409_422_429_500_503_headers_nonce_and_quota(  # noqa: E501
    caplog: pytest.LogCaptureFixture,
) -> None:
    """状态矩阵：每支都带双缓存头、零原文；422 不扣额度，500 不重签、503 重签可再提交。"""
    from fastapi import HTTPException

    client, assistant = real_service_client(
        HTTPException(status_code=500, detail=f"EXPLICIT-{_HOSTILE}"),
        RuntimeError(f"RUNTIME-{_HOSTILE}"),
        limit=3,
    )
    properties = client.app.state.admin_debug_service._properties

    # 400：畸形 multipart 由 Starlette 基类异常抛出，必须保留 400 而不是误落 503。
    malformed = client.post(
        "/employee/admin/debug",
        content=b"--broken\r\nContent-Disposition: form-data\r\n\r\n" + _HOSTILE.encode(),
        headers={"content-type": "multipart/form-data; boundary=broken"},
    )
    assert malformed.status_code == 400
    assert_no_store(malformed)
    assert _HOSTILE not in malformed.text and "csrf_token" not in malformed.text

    # 403：非管理员 GET/POST 都是泛化文本。
    staff = build_client(EmployeeRole.STAFF)
    login_admin(staff, next_path="/employee/admin/debug")
    for response in (
        staff.get("/employee/admin/debug"),
        staff.post("/employee/admin/debug", data={"question": _HOSTILE}),
    ):
        assert response.status_code == 403
        assert_no_store(response)
        assert _HOSTILE not in response.text

    # 409：缺失 nonce。
    missing = client.post("/employee/admin/debug", data={"question": _HOSTILE})
    assert missing.status_code == 409
    assert_no_store(missing)

    # 422：鉴权与 nonce 消费后的字段错误，原地重渲染、零原文、零模型调用、零扣额。
    token = csrf_token(missing.text)
    invalid_fields = (
        {"question": _HOSTILE + "问" * 1000},
        {"question": "   "},
        {"check_in_date": "2026-08-120", "check_out_date": "2026-08-13"},
        {"check_in_date": "2026/08/12", "check_out_date": "2026-08-13"},
        {"property_id": "99999999999999999999"},
        {"property_id": "9223372036854775808"},
        {"property_id": "-1"},
        {"language": "fr"},
        {"customer_mode": "evil_mode"},
        {"customer_mode": "in_house"},
        {"question": "我叫张三来看，有房吗？"},
    )
    for fields in invalid_fields:
        response = post_debug(client, token, **fields)
        assert response.status_code == 422, fields
        assert_no_store(response)
        # 提交值不得回填进表单；合法客户态枚举本就是单选框常量，不算回显。
        for value in fields.values():
            if len(value) > 3 and value != "in_house":
                assert f'value="{value}"' not in response.text
        assert " checked" in response.text and 'value="blank" checked' in response.text
        assert _HOSTILE not in response.text
        assert "张三来看" not in response.text
        token = csrf_token(response.text)
    assert assistant.calls == 0
    # 超界房源编号必须在路由层拦截，绝不送进数据库绑定。
    assert all(1 <= value <= 2**63 - 1 for value in properties.requested)

    # 500：预览内显式 HTTP 500 保留状态码，不重签 nonce，不透出 detail。
    with caplog.at_level("WARNING", logger="homestay_bot.routes.admin_debug"):
        explicit = post_debug(client, token)
    assert explicit.status_code == 500
    assert_no_store(explicit)
    assert "AI 调试出现内部错误" in explicit.text
    assert "csrf_token" not in explicit.text
    assert _HOSTILE not in explicit.text

    # 503：普通异常在端点内原地重渲染并重签 nonce，日志只记类型。
    token = csrf_token(client.get("/employee/admin/debug").text)
    with caplog.at_level("WARNING", logger="homestay_bot.routes.admin_debug"):
        degraded = post_debug(client, token)
    assert degraded.status_code == 503
    assert_no_store(degraded)
    assert _HOSTILE not in degraded.text and _HOSTILE not in caplog.text
    assert "error_type=RuntimeError" in caplog.text

    # 503 页面的新 nonce 可再次提交并成功（第三次额度）；之后额度用完得到 429 重渲染。
    ok = post_debug(client, csrf_token(degraded.text))
    assert ok.status_code == 200
    limited = post_debug(client, csrf_token(ok.text))
    assert limited.status_code == 429
    assert_no_store(limited)
    assert csrf_token(limited.text)
    assert assistant.calls == 3


def test_debug_get_presets_fill_distinct_synthetic_questions_and_date_preset_overrides() -> None:
    """白名单预设填入固定合成提问；显式 date_preset 覆盖默认；非法 query 静默忽略且零预览。"""
    client = build_client()
    client.app.state.admin_debug_service = GetMustNotPreviewStub()
    login_admin(client, next_path="/employee/admin/debug")

    def page(**params: str) -> str:
        """读取一次 GET 页面。"""
        response = client.get("/employee/admin/debug", params=params)
        assert response.status_code == 200
        assert_no_store(response)
        return response.text

    def textarea(html: str) -> str:
        """提取提问框内容。"""
        match = re.search(r'<textarea name="question"[^>]*>([^<]*)</textarea>', html)
        assert match is not None
        return match.group(1)

    questions = {
        key: textarea(page(preset=key))
        for key in ("multi_question", "high_risk_complaint", "knowledge_gap")
    }
    assert questions["multi_question"].startswith("请问几点可以办理入住？")
    assert "全额退款" in questions["high_risk_complaint"]
    assert "机场接送" in questions["knowledge_gap"]
    assert len(set(questions.values())) == 3

    # 今日 2026-08-11 是周二：默认今住明退；clear 清空；weekend 落到周六。
    default = page(preset="availability_price")
    assert 'name="check_in_date" value="2026-08-11"' in default
    assert 'name="check_out_date" value="2026-08-12"' in default
    cleared = page(preset="availability_price", date_preset="clear")
    assert 'name="check_in_date" value=""' in cleared
    weekend = page(preset="multi_question", date_preset="weekend")
    assert 'name="check_in_date" value="2026-08-15"' in weekend
    tomorrow = page(date_preset="tomorrow", property_id="11", customer_mode="in_house")
    assert 'name="check_in_date" value="2026-08-12"' in tomorrow
    assert '<option value="11" selected>' in tomorrow
    assert 'value="in_house" checked' in tomorrow
    repair = page(preset="in_house_repair_progress")
    assert 'value="in_house_repair" checked' in repair

    hostile = page(
        preset=f"<script>{_HOSTILE}",
        property_id="99999999999999999999999",
        language=_HOSTILE,
        customer_mode=_HOSTILE,
        date_preset="yesterday",
    )
    assert _HOSTILE not in hostile
    assert textarea(hostile) == ""
    assert 'name="check_in_date" value=""' in hostile
    assert 'value="blank" checked' in hostile
    # 不在启用集合里的房源编号被忽略：只剩语言默认选中，房间仍为「不指定」。
    assert page(property_id="12").count(" selected>") == 1
