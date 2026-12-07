"""提供仅管理员可访问且不触发生产写操作的 AI 调试页面。

纯单轮 SSR：GET 只读本地房源投影并按白名单预设预填，POST 消费一次性 nonce 后在
端点内统一校验再调用只读预览服务。任何错误分支都不回显浏览器提交的原文。
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Protocol, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, Response
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from homestay_bot.domain.enums import EmployeeRole, Language
from homestay_bot.routes.admin_form_csrf import AdminCsrfServicePort
from homestay_bot.routes.employee_auth import require_employee_session
from homestay_bot.services.admin_csrf import AdminCsrfCapacityError
from homestay_bot.services.admin_debug_service import (
    CUSTOMER_MODE_LABELS,
    DebugCustomerMode,
    DebugPreviewCommand,
    DebugPreviewInputError,
    DebugPreviewRateLimitError,
    DebugPreviewResult,
    DebugProperty,
)
from homestay_bot.web import templates

logger = logging.getLogger(__name__)
DEBUG_CSRF_PURPOSE = "admin-debug-preview"
DEBUG_PATH = "/employee/admin/debug"
# 房源编号是有符号 64 位 BigInteger；超界整数绝不送进数据库绑定。
_BIGINT_MAX = 2**63 - 1
_MAX_QUESTION_LENGTH = 1000
_MAX_CSRF_LENGTH = 256
# GET 查询参数只接受短值；超长值静默丢弃，不进入任何比较或回显。
_MAX_QUERY_VALUE_LENGTH = 64
_PROPERTY_ID = re.compile(r"[0-9]{1,19}")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# SafeRoute 只输出固定文案，绝不透出 error.detail 或第三方异常正文。
_SAFE_STATUS_TEXT = {
    400: "调试请求格式无效，请刷新页面后重试。",
    401: "管理员会话无效，请重新登录后重试。",
    403: "只有管理员可以使用 AI 调试。",
    429: "调试表单请求过于频繁，请稍后重试。",
    500: "AI 调试出现内部错误，请稍后重试。",
    503: "AI 调试暂时不可用，请稍后重试。",
}
_SAFE_DEFAULT_TEXT = "调试请求未完成，请刷新页面后重试。"


def _no_store(response: Response) -> Response:
    """禁止浏览器和中间代理缓存问题或模型预览。"""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


class AdminDebugSafeRoute(APIRoute):
    """统一处理框架校验和权限错误，禁止回显原始表单。"""

    def get_route_handler(self):  # type: ignore[no-untyped-def]
        """为调试路径的所有响应补充 no-store 和安全错误正文。"""
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            """收敛框架异常，保留登录跳转等响应头。

            捕获 Starlette 基类：畸形 multipart 由 Starlette 直接抛出的 400 不是 FastAPI
            子类，若只捕获子类会误落到 503。CancelledError 不是 Exception，继续传播。
            """
            try:
                response = await original(request)
            except RequestValidationError:
                response = HTMLResponse(
                    "调试输入格式无效，请刷新页面后重试。",
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                )
            except StarletteHTTPException as error:
                response = HTMLResponse(
                    _SAFE_STATUS_TEXT.get(error.status_code, _SAFE_DEFAULT_TEXT),
                    status_code=error.status_code,
                    headers=error.headers,
                )
            except Exception as error:
                # 仅记录异常类型；第三方正文可能包含问题、UID 或查询参数。
                logger.warning(
                    "管理员调试路由异常：error_type=%s",
                    type(error).__name__,
                )
                response = HTMLResponse(
                    _SAFE_STATUS_TEXT[503],
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            return _no_store(response)

        return handler


router = APIRouter(
    prefix=DEBUG_PATH,
    route_class=AdminDebugSafeRoute,
)


class AdminDebugServicePort(Protocol):
    """定义调试路由使用的安全服务接口。"""

    async def list_properties(self) -> tuple[DebugProperty, ...]:
        """返回房源安全投影。"""

    async def preview(self, command: DebugPreviewCommand) -> DebugPreviewResult:
        """生成只读模型预览。"""

    def local_today(self) -> date:
        """返回武汉自然日。"""


@dataclass(frozen=True, slots=True)
class DebugPreset:
    """一个预设场景：固定、无隐私的服务端合成提问与默认上下文。"""

    label: str
    question: str
    language: Language
    customer_mode: DebugCustomerMode
    default_date_preset: str | None


DEBUG_PRESET_SCENARIOS: dict[str, DebugPreset] = {
    "availability_price": DebugPreset(
        "房态与参考价", "请问这几天还有空房吗？参考价大概多少？",
        Language.ZH, DebugCustomerMode.BLANK, "tonight",
    ),
    "multi_question": DebugPreset(
        "一句多问", "请问几点可以办理入住？停车怎么收费？附近有什么经典景点推荐？",
        Language.ZH, DebugCustomerMode.BLANK, None,
    ),
    "in_house_facility": DebugPreset(
        "在住报修", "房间空调制冷效果不好，麻烦安排看一下。",
        Language.ZH, DebugCustomerMode.IN_HOUSE, "tonight",
    ),
    "in_house_repair_progress": DebugPreset(
        "报修进度", "刚才报修的房间空调，师傅大概什么时候能过来处理？",
        Language.ZH, DebugCustomerMode.IN_HOUSE_REPAIR, "tonight",
    ),
    "high_risk_complaint": DebugPreset(
        "高风险投诉", "这次入住体验非常不满意，我要申请全额退款，否则就在平台投诉！",
        Language.ZH, DebugCustomerMode.BLANK, None,
    ),
    "knowledge_gap": DebugPreset(
        "知识缺口", "请问你们民宿提供机场接送服务和婴儿推车租借吗？",
        Language.ZH, DebugCustomerMode.BLANK, None,
    ),
}
_DATE_PRESET_LABELS = {
    "tonight": "今住明退",
    "tomorrow": "明住后退",
    "weekend": "本周末",
    "clear": "清空日期",
}
_LANGUAGE_LABELS = {Language.ZH: "中文", Language.EN: "English"}


@dataclass(frozen=True, slots=True)
class DebugFormState:
    """表单回填视图：只含白名单常量或已校验值，绝不包含任意查询或错误提交原文。"""

    question: str = ""
    language: Language = Language.ZH
    customer_mode: DebugCustomerMode = DebugCustomerMode.BLANK
    property_id: int | None = None
    check_in_date: date | None = None
    check_out_date: date | None = None
    preset: str | None = None


def _date_preset_range(name: str, today: date) -> tuple[date | None, date | None]:
    """按武汉自然日计算快捷日期；clear 表示显式清空。"""
    if name == "tonight":
        return today, today + timedelta(days=1)
    if name == "tomorrow":
        return today + timedelta(days=1), today + timedelta(days=2)
    if name == "weekend":
        saturday = today + timedelta(days=(5 - today.weekday()) % 7)
        return saturday, saturday + timedelta(days=1)
    return None, None


def _short_query(request: Request, name: str) -> str | None:
    """读取单个短查询值；超长或缺失一律视为未传。"""
    value = request.query_params.get(name)
    if value is None or len(value) > _MAX_QUERY_VALUE_LENGTH:
        return None
    return value


def _parse_property_id(value: str) -> int | None:
    """空串表示不指定；非空必须是 BigInteger 范围内的正整数，否则抛输入错误。"""
    if value == "":
        return None
    if _PROPERTY_ID.fullmatch(value) is None:
        raise DebugPreviewInputError("房间编号无效")
    number = int(value)
    if not 1 <= number <= _BIGINT_MAX:
        raise DebugPreviewInputError("房间编号无效")
    return number


def _parse_date(value: str) -> date | None:
    """空串表示不指定；非空必须是严格 10 位 YYYY-MM-DD 有效日期。"""
    if value == "":
        return None
    if _ISO_DATE.fullmatch(value) is None:
        raise DebugPreviewInputError("日期格式无效")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise DebugPreviewInputError("日期无效") from error


def _form_state_from_query(
    request: Request,
    properties: tuple[DebugProperty, ...],
    today: date,
) -> DebugFormState:
    """按白名单解析 GET 预设与快捷日期；非法值静默忽略，绝不回显任意 query。

    显式合法 date_preset（含 clear）一律覆盖预设的默认日期。
    """
    preset_key = _short_query(request, "preset")
    preset = DEBUG_PRESET_SCENARIOS.get(preset_key or "")
    language = Language.ZH
    customer_mode = DebugCustomerMode.BLANK
    if preset is not None:
        language, customer_mode = preset.language, preset.customer_mode
    else:
        raw_language = _short_query(request, "language")
        if raw_language in {item.value for item in Language}:
            language = Language(raw_language)
        raw_mode = _short_query(request, "customer_mode")
        if raw_mode in {item.value for item in DebugCustomerMode}:
            customer_mode = DebugCustomerMode(raw_mode)
    date_preset = _short_query(request, "date_preset")
    if date_preset not in _DATE_PRESET_LABELS:
        date_preset = preset.default_date_preset if preset is not None else None
    start, end = _date_preset_range(date_preset, today) if date_preset else (None, None)
    property_id: int | None = None
    raw_property = _short_query(request, "property_id")
    if raw_property is not None:
        try:
            parsed = _parse_property_id(raw_property)
        except DebugPreviewInputError:
            parsed = None
        if parsed is not None and any(item.id == parsed for item in properties):
            property_id = parsed
    return DebugFormState(
        question=preset.question if preset is not None else "",
        language=language,
        customer_mode=customer_mode,
        property_id=property_id,
        check_in_date=start,
        check_out_date=end,
        preset=preset_key if preset is not None else None,
    )


def _link_query(state: DebugFormState, **overrides: str) -> str:
    """生成保留已校验上下文的 GET 链接；只编码白名单键与服务端常量。"""
    params: dict[str, str] = {}
    if state.preset:
        params["preset"] = state.preset
    else:
        params["language"] = state.language.value
        params["customer_mode"] = state.customer_mode.value
    if state.property_id is not None:
        params["property_id"] = str(state.property_id)
    params.update(overrides)
    return f"{DEBUG_PATH}?{urlencode(params)}"


def _service(request: Request) -> AdminDebugServicePort:
    """读取应用生命周期装配的调试服务。"""
    service = getattr(request.app.state, "admin_debug_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="AI 调试服务尚未配置")
    return cast(AdminDebugServicePort, service)


def _csrf_service(request: Request) -> AdminCsrfServicePort:
    """读取服务端原子 nonce 服务。"""
    service = getattr(request.app.state, "admin_csrf_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="调试表单安全服务尚未配置")
    return cast(AdminCsrfServicePort, service)


async def _admin_context(request: Request) -> tuple[int, int]:
    """持续复核管理员，并读取审计主体与后台凭证编号。"""
    employee_id, role = await require_employee_session(request)
    if role is not EmployeeRole.ADMIN:
        raise HTTPException(status_code=403, detail="只有管理员可以使用 AI 调试")
    admin_id = request.session.get("admin_id")
    if not isinstance(admin_id, int):
        raise HTTPException(status_code=401, detail="管理员会话无效")
    return employee_id, admin_id


async def _issue_csrf(request: Request, admin_id: int) -> str:
    """为每次页面渲染签发用途绑定的一次性 nonce。

    开启作用域淘汰：连续刷新超过作用域上限时淘汰最旧 nonce，而不是在 GET 阶段 429
    锁住管理员；被淘汰的旧表单再提交得到 409 并原地拿到新 nonce。
    """
    try:
        return await _csrf_service(request).issue(
            DEBUG_CSRF_PURPOSE, admin_id=admin_id, evict_oldest_in_scope=True
        )
    except AdminCsrfCapacityError as error:
        raise HTTPException(status_code=429, detail="调试表单请求过于频繁") from error


async def _consume_csrf(request: Request, token: str, admin_id: int) -> bool:
    """原子消费 nonce；缺失或超长直接判失败，存储异常上抛由 SafeRoute 收敛为 503。"""
    if not 1 <= len(token) <= _MAX_CSRF_LENGTH:
        return False
    return await _csrf_service(request).consume(
        token,
        DEBUG_CSRF_PURPOSE,
        admin_id=admin_id,
    )


async def _render(
    request: Request,
    *,
    admin_id: int,
    result: DebugPreviewResult | None = None,
    error: str | None = None,
    status_code: int = 200,
    form_state: DebugFormState | None = None,
    properties: tuple[DebugProperty, ...] | None = None,
) -> Response:
    """只渲染受控 view model，异常正文和原始输入永不进入模板。"""
    service = _service(request)
    if properties is None:
        properties = await service.list_properties()
    state = form_state or DebugFormState()
    preset_links = [
        (key, preset.label, _link_query(DebugFormState(), preset=key))
        for key, preset in DEBUG_PRESET_SCENARIOS.items()
    ]
    date_links = [
        (key, label, _link_query(state, date_preset=key))
        for key, label in _DATE_PRESET_LABELS.items()
    ]
    response = templates.TemplateResponse(
        request=request,
        name="admin/debug.html",
        context={
            "page_title": "AI 调试台",
            "active_nav": "debug",
            "properties": properties,
            "csrf_token": await _issue_csrf(request, admin_id),
            "result": result,
            "error": error,
            "form_state": state,
            "preset_links": preset_links,
            "date_links": date_links,
            "customer_modes": list(CUSTOMER_MODE_LABELS.items()),
            "languages": list(_LANGUAGE_LABELS.items()),
            "current_mode_label": CUSTOMER_MODE_LABELS[
                result.customer_mode if result is not None else state.customer_mode
            ],
        },
        status_code=status_code,
    )
    return _no_store(response)


def _parse_preview_command(
    *,
    employee_id: int,
    admin_id: int,
    question: str,
    language: str,
    customer_mode: str,
    property_id: str,
    check_in_date: str,
    check_out_date: str,
) -> DebugPreviewCommand:
    """鉴权与 nonce 消费之后统一校验表单；任一失败抛输入错误走 422 原地重渲染。"""
    if len(question) > _MAX_QUESTION_LENGTH or not question.strip():
        raise DebugPreviewInputError("问题为空或超过 1000 字")
    try:
        parsed_language = Language(language)
        parsed_mode = DebugCustomerMode(customer_mode)
    except ValueError as error:
        raise DebugPreviewInputError("语言或客户态无效") from error
    return DebugPreviewCommand(
        actor_employee_id=employee_id,
        admin_id=admin_id,
        question=question,
        language=parsed_language,
        property_id=_parse_property_id(property_id),
        check_in_date=_parse_date(check_in_date),
        check_out_date=_parse_date(check_out_date),
        customer_mode=parsed_mode,
    )


@router.get("", response_class=HTMLResponse)
async def debug_page(request: Request) -> Response:
    """展示安全说明与一次性模拟问题表单；白名单预设只预填服务端常量，不调用预览。"""
    _, admin_id = await _admin_context(request)
    service = _service(request)
    properties = await service.list_properties()
    state = _form_state_from_query(request, properties, service.local_today())
    return await _render(request, admin_id=admin_id, form_state=state, properties=properties)


@router.post("", response_class=HTMLResponse)
async def debug_preview(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    question: Annotated[str, Form()] = "",
    language: Annotated[str, Form()] = "zh",
    customer_mode: Annotated[str, Form()] = "blank",
    property_id: Annotated[str, Form()] = "",
    check_in_date: Annotated[str, Form()] = "",
    check_out_date: Annotated[str, Form()] = "",
) -> Response:
    """消费 nonce 后调用只读调试服务，所有错误分支原地重渲染且不回显原文。

    表单字段不加 Form(max_length=...) 等前置约束：框架层 422 会绕过原地重渲染，
    校验统一放在鉴权与 nonce 消费之后。
    """
    employee_id, admin_id = await _admin_context(request)
    if not await _consume_csrf(request, csrf_token, admin_id):
        return await _render(
            request,
            admin_id=admin_id,
            error="表单已过期或已提交过，已为你换上新表单，请重新填写后提交。",
            status_code=status.HTTP_409_CONFLICT,
        )
    try:
        command = _parse_preview_command(
            employee_id=employee_id,
            admin_id=admin_id,
            question=question,
            language=language,
            customer_mode=customer_mode,
            property_id=property_id,
            check_in_date=check_in_date,
            check_out_date=check_out_date,
        )
        result = await _service(request).preview(command)
    except DebugPreviewInputError as error:
        # 错误文案全部是服务端固定常量，不含提交内容。
        return await _render(
            request,
            admin_id=admin_id,
            error=f"输入不在允许范围：{error}。请检查后重试。",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    except DebugPreviewRateLimitError:
        return await _render(
            request,
            admin_id=admin_id,
            error="AI 调试请求过于频繁，请稍后重试。",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    except StarletteHTTPException:
        # 预览路径显式抛出的 HTTP 错误（如 500）保留原状态码，交外层 SafeRoute 安全收敛。
        raise
    except Exception as error:
        logger.warning("管理员 AI 调试失败：error_type=%s", type(error).__name__)
        return await _render(
            request,
            admin_id=admin_id,
            error="AI 调试暂时不可用，请稍后重试。",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return await _render(
        request,
        admin_id=admin_id,
        result=result,
        form_state=DebugFormState(
            language=command.language,
            customer_mode=command.customer_mode,
            property_id=command.property_id,
            check_in_date=command.check_in_date,
            check_out_date=command.check_out_date,
        ),
    )
