from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BeforeValidator

from homestay_bot.domain.enums import EmployeeRole
from homestay_bot.domain.errors import OperationRefused
from homestay_bot.domain.models import Employee
from homestay_bot.routes.admin_form_csrf import (
    CUSTOMER_CSRF_FAMILY,
    CUSTOMER_MERGE_CSRF_FAMILY,
    TASK_CSRF_FAMILY,
    consume_form_csrf,
    drop_legacy_session_key,
    issue_form_csrf,
)
from homestay_bot.routes.employee_auth import require_employee_session
from homestay_bot.routes.page_errors import safe_return_path, wants_html
from homestay_bot.routes.query_params import empty_query_to_none
from homestay_bot.routes.tasks import BULK_TASK_CSRF_ENTITY
from homestay_bot.services.customer_admin_service import (
    CustomerDetailRequest,
    CustomerListFilters,
)
from homestay_bot.services.customer_errors import (
    CustomerConflictError,
    CustomerNotFoundError,
    CustomerPermissionError,
)
from homestay_bot.web import pop_page_notice, set_page_error, set_page_notice, templates

router = APIRouter(prefix="/employee/customers")


class CustomerAdminServicePort(Protocol):
    """定义客户管理页面所需的安全服务接口。"""

    async def release_conversation(
        self, customer_id: int, conversation_id: int, administrator: Employee,
    ) -> None:
        """交还属于该客户的人工会话。"""

    async def clear_test_data(self, customer_id: int, administrator: Employee) -> dict[str, int]:
        """清空测试号的聊天与订单。"""

    async def list_customers(
        self,
        query: str | CustomerListFilters | None,
        administrator: Employee,
        *,
        offset: int,
        limit: int,
        prioritized: bool = False,
    ) -> list[Any]:
        """按分页边界返回脱敏客户卡片；prioritized=True 时按工作优先级排序。"""

    async def get_detail(
        self,
        customer_id: int | CustomerDetailRequest,
        administrator: Employee,
    ) -> dict[str, Any]:
        """返回脱敏客户详情。"""

    async def get_merge_detail(
        self,
        suggestion_id: int,
        administrator: Employee,
    ) -> dict[str, Any]:
        """返回合并人工复核信息。"""

    async def set_tags(
        self,
        customer_id: int,
        tag_ids: list[int],
        administrator: Employee,
    ) -> None:
        """替换客户多选标签。"""

    async def update_note(
        self,
        customer_id: int,
        note: str,
        administrator: Employee,
    ) -> None:
        """更新员工备注。"""

    async def update_summary(
        self,
        customer_id: int,
        administrator: Employee,
        *,
        short_summary: str,
        long_summary: str,
        expected_version: int,
    ) -> None:
        """更正客户摘要。"""

    async def refresh_context(
        self, customer_id: int, administrator: Any, *, now: datetime
    ) -> None:
        """把摘要与记忆重算排入后台队列。"""

    async def delete_summary(
        self,
        customer_id: int,
        administrator: Employee,
    ) -> None:
        """删除客户摘要。"""

    async def review_memory(
        self,
        customer_id: int,
        memory_id: int,
        administrator: Employee,
        *,
        decision: str,
        expected_version: int,
    ) -> None:
        """复核单条结构化客户记忆。"""

    async def review_merge(
        self,
        suggestion_id: int,
        administrator: Employee,
        *,
        accepted: bool,
    ) -> None:
        """确认或拒绝客户合并建议。"""

    async def create_manual_merge(
        self,
        source_customer_id: int,
        target_customer_id: int,
        administrator: Employee,
    ) -> int:
        """创建待二次确认的管理员手动合并建议。"""


def _get_service(request: Request) -> CustomerAdminServicePort:
    """从应用状态读取客户管理服务。"""
    service = getattr(request.app.state, "customer_admin_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="客户管理服务尚未配置")
    return cast(CustomerAdminServicePort, service)


async def _current_admin(request: Request) -> Employee:
    """持续复核员工会话并拒绝普通员工进入 CRM。"""
    employee_id, role = await require_employee_session(request)
    if role is not EmployeeRole.ADMIN:
        raise HTTPException(status_code=403, detail="只有管理员可以管理客户")
    return Employee(
        id=employee_id,
        wecom_userid="",
        name="",
        role=role,
        is_active=True,
    )


# 迁移前两类令牌分别存放在这两个会话字典里，签发时一并清除。
_LEGACY_SESSION_KEYS = {
    CUSTOMER_CSRF_FAMILY: "customer_csrf",
    CUSTOMER_MERGE_CSRF_FAMILY: "customer_merge_csrf",
}


async def _issue_csrf(
    request: Request,
    *,
    family: str,
    object_id: int,
) -> str:
    """为客户或合并建议签发服务端一次性表单令牌。"""
    drop_legacy_session_key(request, _LEGACY_SESSION_KEYS[family])
    return await issue_form_csrf(
        request,
        family=family,
        entity_id=object_id,
    )


async def _consume_csrf(
    request: Request,
    *,
    family: str,
    object_id: int,
    token: str,
) -> None:
    """校验并原子消费客户管理令牌；令牌绑定该对象，跨对象重放必然失败。"""
    await consume_form_csrf(
        request,
        family=family,
        entity_id=object_id,
        token=token,
    )


def _raise_page_error(error: Exception, *, return_to: str | None = None) -> None:
    """POST 业务拒绝交给页面处理器；GET 保留 HTTP 状态避免缺失档案回跳循环。"""
    if return_to is not None and isinstance(error, OperationRefused):
        error.return_to = (
            "/employee/customers" if isinstance(error, CustomerNotFoundError) else return_to
        )
        raise error
    if isinstance(error, CustomerPermissionError):
        raise HTTPException(status_code=403, detail=str(error)) from error
    if isinstance(error, CustomerNotFoundError):
        raise HTTPException(status_code=404, detail=str(error)) from error
    if isinstance(error, CustomerConflictError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    # 未知异常可能携带 SQL 或敏感值，只向页面返回统一文案。
    raise HTTPException(
        status_code=500,
        detail="客户管理操作失败",
    ) from error


@router.get("", response_class=HTMLResponse)
async def customer_index(
    request: Request,
    query: Annotated[str | None, Query(max_length=100)] = None,
    stay_status: Annotated[
        Literal["upcoming", "in_house", "departed", "none"] | None,
        BeforeValidator(empty_query_to_none),
    ] = None,
    attention: bool = False,
    memory_review: bool = False,
    merge_review: bool = False,
    tag_id: Annotated[int | None, Query(ge=1)] = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    """展示管理员可搜索的脱敏客户列表。"""
    administrator = await _current_admin(request)
    try:
        filters = CustomerListFilters(
            query=query,
            stay_status=stay_status,
            attention=attention,
            memory_review=memory_review,
            merge_review=merge_review,
            tag_id=tag_id,
        )
        # 纯关键词查询保留旧服务协议；启用运营筛选时传递完整可恢复对象。
        service_query: str | CustomerListFilters | None = (
            filters
            if any((stay_status, attention, memory_review, merge_review, tag_id))
            else query
        )
        # 主列表按工作优先级排（Spec L1）；合并对象搜索不传，保持旧序。
        customers = await _get_service(request).list_customers(
            service_query,
            administrator,
            offset=(page - 1) * 50,
            limit=51,
            prioritized=True,
        )
    except Exception as error:
        _raise_page_error(error)
    query_params = {
        "query": query or "",
        "stay_status": stay_status or "",
        "attention": "1" if attention else "",
        "memory_review": "1" if memory_review else "",
        "merge_review": "1" if merge_review else "",
        "tag_id": str(tag_id) if tag_id is not None else "",
    }
    # 空筛选不写入地址，避免产生无意义参数并兼容既有链接。
    active_params = {key: value for key, value in query_params.items() if value}
    return templates.TemplateResponse(
        request=request,
        name="customers/index.html",
        context={
            "customers": customers[:50],
            "query": query or "",
            "filters": filters,
            "previous_url": (
                "/employee/customers?"
                + urlencode({**active_params, "page": page - 1})
                if page > 1
                else None
            ),
            "next_url": (
                "/employee/customers?"
                + urlencode({**active_params, "page": page + 1})
                if len(customers) > 50
                else None
            ),
            # 进入档案时带上当前列表地址，返回时筛选与页码还在（F10）。
            "current_view": (
                "/employee/customers?" + urlencode({**active_params, "page": page})
            ),
            "page_title": "客户管理",
            "active_nav": "customers",
        },
    )


@router.get("/merge/{suggestion_id}", response_class=HTMLResponse)
async def customer_merge_detail(
    request: Request,
    suggestion_id: int,
) -> Response:
    """展示两侧脱敏档案并要求管理员明确决定。"""
    administrator = await _current_admin(request)
    try:
        detail = await _get_service(request).get_merge_detail(
            suggestion_id,
            administrator,
        )
    except Exception as error:
        _raise_page_error(error)
    return templates.TemplateResponse(
        request=request,
        name="customers/merge.html",
        context={
            **detail,
            "csrf_token": await _issue_csrf(
                request,
                family=CUSTOMER_MERGE_CSRF_FAMILY,
                object_id=suggestion_id,
            ),
            "page_title": "复核客户合并",
            "active_nav": "customers",
        },
    )


@router.post("/merge/{suggestion_id}/{decision}")
async def review_customer_merge(
    request: Request,
    suggestion_id: int,
    decision: str,
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """校验管理员和一次性令牌后确认或拒绝客户合并。"""
    administrator = await _current_admin(request)
    if decision not in {"confirm", "reject"}:
        raise HTTPException(status_code=404, detail="不支持的合并操作")
    await _consume_csrf(
        request,
        family=CUSTOMER_MERGE_CSRF_FAMILY,
        object_id=suggestion_id,
        token=csrf_token,
    )
    try:
        await _get_service(request).review_merge(
            suggestion_id,
            administrator,
            accepted=decision == "confirm",
        )
    except Exception as error:
        _raise_page_error(error, return_to=f"/employee/customers/merge/{suggestion_id}")
    return RedirectResponse(
        "/employee/customers",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/{customer_id}", response_class=HTMLResponse)
async def customer_detail(
    request: Request,
    customer_id: int,
    merge_query: Annotated[str | None, Query(max_length=100)] = None,
    tab: Literal["overview", "stays", "chat", "service", "memory", "governance"] | None = None,
    before_message_id: Annotated[int | None, Query(gt=0)] = None,
    return_to: Annotated[str, Query(max_length=200)] = "",
) -> Response:
    """展示客户档案各页签；对话记录页签按 before_message_id 向前翻页。"""
    return await _render_customer_detail(
        request, customer_id, merge_query=merge_query, tab=tab or "overview",
        before_message_id=before_message_id, return_to=return_to,
    )


async def _render_customer_detail(
    request: Request, customer_id: int, *, merge_query: str | None = None,
    tab: str = "overview", before_message_id: int | None = None, return_to: str = "",
    summary_draft: dict[str, str] | None = None, error_message: str | None = None,
    status_code: int = 200,
) -> Response:
    """正常详情与摘要冲突共用最新数据、权限复核和新令牌，草稿只留在本次响应。"""
    administrator = await _current_admin(request)
    service = _get_service(request)
    try:
        # 无 tab 一律按概览处理。此前 tab is None 会走 legacy 长页面，把基础
        # 资料、标签、备注、AI 摘要、结构化记忆和合并区一次铺开，而日常入口和
        # 所有写操作都落在这个 URL 上，五个标签页形同虚设。旧 URL 仍可访问。
        detail = await service.get_detail(
            CustomerDetailRequest(customer_id, tab, before_message_id),
            administrator,
        )
        merge_targets = (
            [
                customer
                for customer in await service.list_customers(
                    merge_query,
                    administrator,
                    offset=0,
                    limit=50,
                )
                if customer.id != customer_id
            ]
            if merge_query and merge_query.strip()
            else []
        )
    except Exception as error:
        _raise_page_error(error, return_to=(
            await _customer_return_path(request, customer_id, tab)
            if request.method == "POST" else None
        ))
    return templates.TemplateResponse(
        request=request,
        name="customers/detail.html",
        status_code=status_code,
        context={
            **detail,
            "merge_query": merge_query or "",
            "merge_targets": merge_targets,
            "csrf_token": await _issue_csrf(
                request,
                family=CUSTOMER_CSRF_FAMILY,
                object_id=customer_id,
            ),
            # 服务任务栏的批量操作直接提交到 /employee/tasks 的既有路由，因此这里
            # 签发的是任务族的批量令牌，而不是客户族令牌。
            "bulk_task_csrf_token": await issue_form_csrf(
                request,
                family=TASK_CSRF_FAMILY,
                entity_id=BULK_TASK_CSRF_ENTITY,
            ),
            # 来源经 safe_return_path 限定在站内；页签、写表单和任务链接都带着它，
            # 返回按钮因此回到进入档案前的列表或合并复核（F10）。
            "return_to": safe_return_path(return_to, fallback="/employee/customers"),
            "notice": pop_page_notice(request) or None,
            "page_title": detail["customer"].display_name,
            "active_nav": "customers",
            "summary_draft": summary_draft,
            "error": error_message,
        },
    )


async def _customer_form_context(
    request: Request,
    customer_id: int,
    csrf_token: str,
) -> tuple[Employee, CustomerAdminServicePort]:
    """统一复核管理员并消耗客户详情页令牌。"""
    administrator = await _current_admin(request)
    await _consume_csrf(
        request,
        family=CUSTOMER_CSRF_FAMILY,
        object_id=customer_id,
        token=csrf_token,
    )
    return administrator, _get_service(request)


async def _customer_return_path(
    request: Request,
    customer_id: int,
    tab: str = "overview",
) -> str:
    """成功与业务拒绝复用站内客户页签及来源，避免错误落到任务中心。

    写操作原先一律回到无 tab 的详情，保存完又是一整页长内容；连续审几条记忆
    时每次都要重新滚到记忆区。回跳带上标签页，人就留在刚才做事的地方。

    表单里的 return_to（进入档案前的列表或合并复核）一并带回，否则做完一次操作
    返回按钮就丢了来源（F10）。这里读取的是框架已解析并缓存的表单，不重复读请求体；
    来源同样经 safe_return_path 限定在站内。
    """
    target = f"/employee/customers/{customer_id}?tab={tab}"
    source = (await request.form()).get("return_to")
    if isinstance(source, str) and source:
        target += "&" + urlencode(
            {"return_to": safe_return_path(source, fallback="/employee/customers")}
        )
    return target


async def _customer_redirect(
    request: Request, customer_id: int, tab: str = "overview",
) -> RedirectResponse:
    """完成操作后用统一地址返回原客户工作页。"""
    return RedirectResponse(await _customer_return_path(request, customer_id, tab),
                            status_code=status.HTTP_303_SEE_OTHER)


@router.post("/{customer_id}/merge/manual")
async def create_manual_customer_merge(
    request: Request,
    customer_id: int,
    target_customer_id: int = Form(),
    csrf_token: str = Form(),
) -> RedirectResponse:
    """消耗详情页令牌后创建建议，并进入既有二次复核页。"""
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        suggestion_id = await service.create_manual_merge(
            customer_id,
            target_customer_id,
            administrator,
        )
    except Exception as error:
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "governance")
        )
    return RedirectResponse(
        f"/employee/customers/merge/{suggestion_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/{customer_id}/tags")
async def update_customer_tags(
    request: Request,
    customer_id: int,
    tag_ids: Annotated[list[int] | None, Form(max_length=100)] = None,
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """保存客户多选标签，本地提交不依赖外部同步。"""
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        await service.set_tags(
            customer_id,
            tag_ids or [],
            administrator,
        )
    except Exception as error:
        _raise_page_error(error, return_to=await _customer_return_path(request, customer_id))
    return await _customer_redirect(request, customer_id, "overview")


@router.post("/{customer_id}/note")
async def update_customer_note(
    request: Request,
    customer_id: int,
    note: str = Form("", max_length=2000),
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """更新客户员工备注。"""
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        await service.update_note(customer_id, note, administrator)
    except Exception as error:
        _raise_page_error(error, return_to=await _customer_return_path(request, customer_id))
    return await _customer_redirect(request, customer_id, "overview")


@router.post("/{customer_id}/summary")
async def update_customer_summary(
    request: Request,
    customer_id: int,
    short_summary: str = Form("", max_length=4000),
    long_summary: str = Form("", max_length=4000),
    expected_version: int = Form(ge=0),
    csrf_token: str = Form(min_length=1, max_length=128),
) -> Response:
    """按页面版本保存摘要；HTML 冲突保留原稿并展示最新版本供人工核对。"""
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        await service.update_summary(
            customer_id,
            administrator,
            short_summary=short_summary,
            long_summary=long_summary,
            expected_version=expected_version,
        )
    except Exception as error:
        if isinstance(error, CustomerConflictError) and wants_html(request):
            source = (await request.form()).get("return_to")
            return await _render_customer_detail(
                request, customer_id, tab="memory",
                return_to=source if isinstance(source, str) else "",
                summary_draft={"short_summary": short_summary, "long_summary": long_summary},
                error_message=f"{error}。草稿尚未保存，请核对最新要点后再次保存。",
                status_code=status.HTTP_409_CONFLICT,
            )
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "memory")
        )
    return await _customer_redirect(request, customer_id, "memory")


@router.post("/{customer_id}/context-refresh")
async def refresh_customer_context(
    request: Request,
    customer_id: int,
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """把该客户的摘要与记忆重算排入后台队列。

    不在这里同步调模型：那会把请求挂到模型超时上限，也可能和每小时的后台维护撞上
    同一客户的事务。页面因此只能提示「已排队」，不能显示成已完成。
    """
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        await service.refresh_context(
            customer_id,
            administrator,
            now=datetime.now(UTC),
        )
    except CustomerConflictError as error:
        # 冷却中不是故障：回到记忆页签说明还要等多久，不给一段 JSON（F14）。
        set_page_error(request, str(error))
        return await _customer_redirect(request, customer_id, "memory")
    except Exception as error:
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "memory")
        )
    # 入队已提交才提示；完成与否看下方「最近一次整理」的任务状态，不在这里冒充完成。
    set_page_notice(request, "已排队，完成后会更新接手要点；可稍后刷新查看任务状态。")
    return await _customer_redirect(request, customer_id, "memory")


@router.post("/{customer_id}/summary/delete")
async def delete_customer_summary(
    request: Request,
    customer_id: int,
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """删除客户 AI 摘要但保留最小审计记录。"""
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        await service.delete_summary(customer_id, administrator)
    except Exception as error:
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "memory")
        )
    return await _customer_redirect(request, customer_id, "memory")


@router.post("/{customer_id}/memories/{memory_id}/{decision}")
async def review_customer_memory(
    request: Request,
    customer_id: int,
    memory_id: int,
    decision: str,
    expected_version: int = Form(ge=0),
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """消耗一次性令牌后复核一条结构化客户记忆。"""
    administrator, service = await _customer_form_context(
        request,
        customer_id,
        csrf_token,
    )
    try:
        await service.review_memory(
            customer_id,
            memory_id,
            administrator,
            decision=decision,
            expected_version=expected_version,
        )
    except Exception as error:
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "memory")
        )
    return await _customer_redirect(request, customer_id, "memory")


@router.post("/{customer_id}/test-data/clear")
async def clear_customer_test_data(
    request: Request, customer_id: int,
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """清空测试号的聊天与订单；只对带「测试专用号」标签的客户生效，权限沿用客户后台。"""
    administrator, service = await _customer_form_context(request, customer_id, csrf_token)
    try:
        await service.clear_test_data(customer_id, administrator)
    except Exception as error:
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "service")
        )
    return await _customer_redirect(request, customer_id, "service")


@router.post("/{customer_id}/conversations/{conversation_id}/release")
async def release_customer_conversation(
    request: Request, customer_id: int, conversation_id: int,
    csrf_token: str = Form(min_length=1, max_length=128),
) -> RedirectResponse:
    """消费客户绑定的一次性 CSRF 后交还机器人，权限沿用客户后台。"""
    administrator, service = await _customer_form_context(request, customer_id, csrf_token)
    try:
        await service.release_conversation(customer_id, conversation_id, administrator)
    except Exception as error:
        _raise_page_error(
            error, return_to=await _customer_return_path(request, customer_id, "service")
        )
    return await _customer_redirect(request, customer_id, "service")
