"""AI 调试台一期浏览器验收（调试台一期 Spec v5 T9）。

真实调试路由与 `AdminDebugService`、生产 `SessionAdminCsrfService` + SQLAlchemy 仓储接临时
SQLite（启用外键，预种 `Employee(id=1)` 与 `AdminCredential(id=1)` 匹配认证桩 admin_id=1），
并套用生产同一份 `AdminNoStoreMiddleware`（含 EMPLOYEE_CSP）。模型由合成助手替代，浏览器
只访问本地临时服务，外网请求一律阻断。
"""

import asyncio
import socket
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from admin_auth_helpers import configure_admin_auth, login_admin
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from homestay_bot.application import (
    SessionAdminCsrfService,
    SessionDebugAuditRepository,
    SessionDebugPropertyRepository,
)
from homestay_bot.db import create_engine, create_session_factory
from homestay_bot.domain.enums import EmployeeRole, Language
from homestay_bot.domain.models import AdminCredential, Base, Employee, PropertyProfile
from homestay_bot.integrations.deepseek_client import AssistantDecision, AssistantToolTrace
from homestay_bot.middleware import AdminNoStoreMiddleware
from homestay_bot.routes.admin_debug import router as admin_debug_router
from homestay_bot.routes.employee_auth import router as employee_auth_router
from homestay_bot.services.admin_debug_service import AdminDebugRateLimiter, AdminDebugService
from homestay_bot.services.stay_date_range import wuhan_today
from tests.browser.test_admin_interactions import (
    browser,  # noqa: F401
    playwright_runtime,  # noqa: F401
)
from tests.browser.test_admin_theme import _CONTRAST_JS
from tests.browser.test_knowledge_workbench import _CSP_PROBE, _in_thread

STATIC_ROOT = Path(__file__).resolve().parents[2] / "src/homestay_bot/static"
# 两段各约 1200 字节的合成回复：总长超过企业微信单条上限，必然拆成两条气泡。
_PARAGRAPH = "房间安静整洁采光很好" * 40
_LONG_REPLY = f"{_PARAGRAPH}\n\n{_PARAGRAPH}"
# 调试台所有文字容器：浅暗两态都按实际计算背景核对 4.5:1。
_TEXT_SELECTORS = (
    ".debug-diff-banner__title, .debug-diff-banner li, .debug-chip, .debug-mode-option span,"
    " .debug-panel h2, .debug-panel .eyebrow, .debug-panel .field-help, .debug-bubble__meta,"
    " .debug-bubble__text, .debug-preview__count, .debug-action-strip, .debug-meta__line,"
    " .debug-facts li, .debug-waterfall__label, .debug-disclosure > summary, .debug-panel label"
)
_TOUCH_SELECTORS = ".debug-chip, .debug-mode-option, .debug-disclosure > summary"


class SyntheticAssistant:
    """固定合成回复：带阶段耗时与只读工具轨迹，并可放慢以观察提交中状态。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0
        self.delay = 0.0

    async def respond(self, **kwargs: object) -> AssistantDecision:
        """回放阶段耗时与工具轨迹后返回长回复。"""
        self.calls += 1
        await asyncio.sleep(self.delay)
        stage = kwargs["stage_timing_sink"]
        trace = kwargs["tool_trace_sink"]
        stage("plan", 120)  # type: ignore[operator]
        stage("main_call", 480)  # type: ignore[operator]
        trace(  # type: ignore[operator]
            AssistantToolTrace(name="search_availability", succeeded=True, duration_ms=60)
        )
        return AssistantDecision(
            reply_text=_LONG_REPLY, language=Language.ZH, intent="faq", confidence=0.88
        )


class SyntheticRegistry:
    """单 revision 租约。"""

    def __init__(self, assistant: SyntheticAssistant) -> None:
        """保存合成助手。"""
        self.assistant = assistant

    @asynccontextmanager
    async def acquire(self):
        """租用固定 bundle。"""
        yield type("Bundle", (), {"revision": 3, "debug_assistant": self.assistant})()


def _seed(db_path: Path) -> None:
    """预种管理员员工、后台凭证与一间启用房源；外键开启时凭证必须先有员工。"""
    engine = create_sync_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Employee(
                id=1, wecom_userid="synthetic-admin", name="合成管理员",
                role=EmployeeRole.ADMIN, is_active=True,
            )
        )
        session.flush()
        session.add_all([
            AdminCredential(id=1, employee_id=1, username="admin", password_hash="synthetic"),
            PropertyProfile(id=11, room_number="301", title="合成301房", is_active=True),
        ])
        session.commit()
    engine.dispose()


@pytest.fixture
def debug_site(tmp_path):
    """同源真实服务：返回 origin、管理员 Cookie 与合成助手。"""
    db_path = tmp_path / "debug.db"
    _seed(db_path)
    engine = create_engine(f"sqlite+aiosqlite:///{db_path}")
    factory = create_session_factory(engine)
    assistant = SyntheticAssistant()
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-session")
    app.add_middleware(AdminNoStoreMiddleware)
    app.include_router(employee_auth_router)
    app.include_router(admin_debug_router)
    app.mount("/static", StaticFiles(directory=STATIC_ROOT), name="static")
    configure_admin_auth(app, EmployeeRole.ADMIN)
    # 生产 CSRF：nonce、配额与作用域淘汰都落在临时 SQLite。
    app.state.admin_csrf_service = SessionAdminCsrfService(factory)
    app.state.admin_debug_service = AdminDebugService(
        registry=SyntheticRegistry(assistant),
        properties=SessionDebugPropertyRepository(factory),
        audits=SessionDebugAuditRepository(factory),
        limiter=AdminDebugRateLimiter(limit=100),
        local_date_provider=wuhan_today,
    )
    client = TestClient(app)
    login_admin(client, next_path="/employee/admin/debug")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", ws="none"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started, "临时同源服务未能在期限内启动"
            cookies = [
                {"name": key, "value": value, "url": origin}
                for key, value in client.cookies.items()
            ]
            yield origin, cookies, assistant
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            _in_thread(engine.dispose())


class _Probe:
    """隔离浏览器上下文：记录控制台错误、页面异常与 CSP 违规，阻断外网。"""

    def __init__(
        self,
        instance,
        site,
        *,
        width: int = 1440,
        scheme: str = "light",
        java_script_enabled: bool = True,
    ) -> None:
        """按宽度、配色方案与脚本开关创建上下文。"""
        origin, cookies, _ = site
        self.origin = origin
        self.context = instance.new_context(
            viewport={"width": width, "height": 900},
            color_scheme=scheme,
            java_script_enabled=java_script_enabled,
            reduced_motion="reduce",
        )
        self.context.add_cookies(cookies)
        self.context.add_init_script(_CSP_PROBE)
        self.errors: list[str] = []
        self.context.route(
            "**/*",
            lambda route: route.continue_()
            if route.request.url.startswith(origin + "/")
            else route.abort(),
        )
        self.page = self.context.new_page()
        self.page.on("console", lambda message: message.type == "error"
                     and self.errors.append(message.text))
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def goto(self, path: str) -> None:
        """打开本站页面。"""
        self.page.goto(self.origin + path)

    def assert_clean(self, *, expected_statuses: tuple[int, ...] = ()) -> None:
        """零横向溢出、零控制台错误、零 CSP 违规。

        用例主动触发的 409/422 原地重渲染会让浏览器记一条「资源状态码」控制台错误，
        它不是脚本错误；只有调用方显式声明的状态码才放行。
        """
        page = self.page
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), page.url
        expected = tuple(
            f"the server responded with a status of {code}" for code in expected_statuses
        )
        errors = [error for error in self.errors if not any(e in error for e in expected)]
        assert errors == [], (page.url, errors)
        assert page.evaluate("window.__cspViolations || []") == [], page.url

    def close(self) -> None:
        """释放上下文。"""
        self.context.close()


def _submit_and_wait(page) -> None:
    """点击提交并等待服务端重渲染的新页面。"""
    with page.expect_navigation():
        page.locator("[data-debug-form] button[type=submit]").click()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [320, 1440])
def test_debug_workbench_both_themes_fit_contrast_touch_targets_and_bubbles(
    debug_site, browser, scheme, width  # noqa: F811
) -> None:
    """浅暗双主题 × 320/1440：零横滚零 CSP，实际对比度达标，触控 ≥44px，多气泡分段。"""
    probe = _Probe(browser, debug_site, width=width, scheme=scheme)
    page = probe.page
    try:
        probe.goto("/employee/admin/debug")
        probe.assert_clean()
        # 直接点合成预设再提交：blank 预设不需要选房间。
        with page.expect_navigation():
            page.locator(".debug-chip", has_text="知识缺口").click()
        assert "机场接送" in page.locator("textarea[name=question]").input_value()
        _submit_and_wait(page)
        probe.assert_clean()

        assert "共 2 条" in page.locator(".debug-preview__count").inner_text()
        assert page.locator(".debug-bubble--bot").count() == 2
        disclosures = page.locator("details.debug-disclosure")
        assert disclosures.count() == 5
        assert [disclosures.nth(i).get_attribute("open") is not None for i in range(5)] == [
            True, True, False, False, False,
        ]
        page.locator("details.debug-disclosure").evaluate_all(
            "nodes => nodes.forEach(node => { node.open = true; })"
        )
        probe.assert_clean()

        results = page.locator(_TEXT_SELECTORS).evaluate_all("nodes => {" + _CONTRAST_JS + """
          return nodes.filter(node => node.getClientRects().length).map(node => {
            const style = getComputedStyle(node);
            return { cls: node.className || node.tagName, text: node.textContent.slice(0, 20),
                     ratio: contrastRgba(parseRgba(style.color), effectiveBg(node, true)) };
          });
        }""")
        assert len(results) >= 20
        for result in results:
            assert result["ratio"] >= 4.5, (scheme, width, result)

        boxes = page.locator(_TOUCH_SELECTORS).evaluate_all(
            "nodes => nodes.filter(n => n.getClientRects().length).map(n => {"
            " const r = n.getBoundingClientRect();"
            " return {cls: n.className || n.tagName, w: r.width, h: r.height}; })"
        )
        assert len(boxes) >= 13
        for box in boxes:
            assert box["h"] >= 44 and box["w"] >= 44, box

        main = page.locator(".debug-workbench__main").bounding_box()
        inspector = page.locator(".debug-workbench__inspector").bounding_box()
        if width >= 1024:
            assert inspector["x"] >= main["x"] + main["width"] - 1
        else:
            assert inspector["y"] >= main["y"] + main["height"] - 1
    finally:
        probe.close()


def test_debug_workbench_without_javascript_navigates_submits_and_retries_errors(
    debug_site, browser  # noqa: F811
) -> None:
    """无 JS：导航入口、预设链接、提交、409/422 原地重渲染后重试与原生折叠全部可用。"""
    origin, _, assistant = debug_site
    probe = _Probe(browser, debug_site, width=390, java_script_enabled=False)
    page = probe.page
    try:
        probe.goto("/employee/admin/debug")
        page.locator("details.no-script-nav > summary").click()
        with page.expect_navigation():
            page.locator("details.no-script-nav a", has_text="AI 调试台").click()
        assert page.url.startswith(origin + "/employee/admin/debug")

        # 422：选在住却不选房间，原地重渲染且不回显；改选房间后重试成功。
        page.locator("input[name=customer_mode][value=in_house]").check()
        page.fill("textarea[name=question]", "房间空调不制冷")
        _submit_and_wait(page)
        assert page.locator("[data-error-focus]").count() == 1
        assert "房间空调不制冷" not in page.content()
        page.locator("input[name=customer_mode][value=in_house]").check()
        page.select_option("select[name=property_id]", "11")
        # 重试换成非设施问题：设施故障按生产出口只发一条固定建议，这里要看多气泡排版。
        page.fill("textarea[name=question]", "附近有什么好吃的推荐？")
        _submit_and_wait(page)
        assert page.locator(".debug-bubble--bot").count() == 2
        assert "模拟在住" in page.locator(".debug-diff-banner").inner_text()

        # 409：旧表单的 nonce 被另一页连续刷新淘汰，提交后原地拿到新表单并可重试。
        page.goto(origin + "/employee/admin/debug")
        other = probe.context.new_page()
        for _ in range(9):
            other.goto(origin + "/employee/admin/debug")
        other.close()
        page.fill("textarea[name=question]", "几点可以入住？")
        _submit_and_wait(page)
        assert "表单已过期" in page.locator("[data-error-focus]").inner_text()
        assert "几点可以入住？" not in page.locator("textarea[name=question]").input_value()
        page.fill("textarea[name=question]", "几点可以入住？")
        calls = assistant.calls
        _submit_and_wait(page)
        assert assistant.calls == calls + 1
        assert page.locator(".debug-bubble--bot").count() == 2

        # 原生 <details> 折叠无需脚本。
        tools = page.locator("details.debug-disclosure").nth(3)
        assert tools.get_attribute("open") is None
        tools.locator("summary").click()
        assert tools.get_attribute("open") is not None
        probe.assert_clean(expected_statuses=(409, 422))
    finally:
        probe.close()


def test_debug_workbench_js_submitting_state_blocks_double_submit_and_focuses_error(
    debug_site, browser  # noqa: F811
) -> None:
    """渐进增强：提交中文案与状态行、防双击只调一次模型、错误提示获得键盘焦点。"""
    _, _, assistant = debug_site
    probe = _Probe(browser, debug_site, width=1440)
    page = probe.page
    try:
        # 先观察提交中状态：在 admin.js 之后再挂一个阻止导航的监听，状态切换照常发生。
        probe.goto("/employee/admin/debug")
        page.fill("textarea[name=question]", "请问早餐几点开始？")
        page.evaluate(
            "() => document.querySelector('[data-debug-form]')"
            ".addEventListener('submit', event => event.preventDefault())"
        )
        button = page.locator("[data-debug-form] button[type=submit]")
        button.click()
        page.locator("[data-submit-status]").wait_for(state="visible")
        assert page.locator("[data-submit-status]").inner_text() == "正在生成预览…"
        assert button.is_disabled()
        assert button.inner_text() == "正在生成预览…"

        # 再真实双击提交：防双击只放行一次，模型只被调用一次，落地成功页。
        probe.goto("/employee/admin/debug")
        page.fill("textarea[name=question]", "请问早餐几点开始？")
        assistant.delay = 0.5
        calls = assistant.calls
        with page.expect_navigation():
            page.locator("[data-debug-form] button[type=submit]").dblclick()
        assistant.delay = 0.0
        assert assistant.calls == calls + 1
        assert page.locator(".debug-bubble--bot").count() == 2
        assert page.locator("[data-error-focus]").count() == 0

        page.locator("input[name=customer_mode][value=in_house_repair]").check()
        page.fill("textarea[name=question]", "报修进度怎么样了？")
        _submit_and_wait(page)
        assert page.evaluate("document.activeElement.matches('[data-error-focus]')")
        assert page.locator("[data-submit-status]").is_hidden()
        probe.assert_clean(expected_statuses=(422,))
    finally:
        probe.close()
