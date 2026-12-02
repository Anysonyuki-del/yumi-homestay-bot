import re
from types import SimpleNamespace

import pytest
from admin_auth_helpers import configure_admin_auth, login_admin
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    CustomerMemoryCategory,
    CustomerMemoryEvidenceType,
    CustomerMemoryStatus,
    EmployeeRole,
)
from homestay_bot.domain.errors import OperationRefused
from homestay_bot.routes.customers import router as customers_router
from homestay_bot.routes.employee_auth import router as employee_auth_router
from homestay_bot.routes.page_errors import handle_operation_refused
from homestay_bot.services.customer_admin_service import (
    CustomerCard,
    CustomerDetailRequest,
    CustomerListFilters,
)
from homestay_bot.services.customer_errors import (
    CustomerConflictError,
    CustomerNotFoundError,
    CustomerPermissionError,
)


class CustomerAdminStub:
    """提供安全客户详情并记录所有管理员写操作。"""

    def __init__(self) -> None:
        """初始化客户、标签、摘要和合并建议。"""
        self.card = CustomerCard(
            id=7,
            display_name="测试客户",
            note="ROUTE_SOURCE_SECRET_NOTE",
            masked_phone="138****8000",
            latest_stay_note="8.14-8.16春和景明",
        )
        self.target_card = CustomerCard(
            id=8,
            display_name="订单客户",
            note="ROUTE_TARGET_SECRET_NOTE",
            masked_phone="139****9000",
            latest_stay_note=None,
        )
        self.tags = [
            SimpleNamespace(id=1, name="VIP"),
            SimpleNamespace(id=2, name="老客户"),
        ]
        self.summary = SimpleNamespace(
            short_summary="偏好安静",
            long_summary="曾咨询武汉旅游安排",
            unresolved_items=["待确认到达时间"],
            version=4,
        )
        self.memories = [
            SimpleNamespace(
                id=12,
                subject_key="pet_dog_name",
                statement="客户的狗叫查理",
                category=CustomerMemoryCategory.CONFIRMED_FACT,
                status=CustomerMemoryStatus.CANDIDATE,
                evidence_type=CustomerMemoryEvidenceType.MODEL_INFERENCE,
                confidence=0.86,
                source_excerpt="我的狗叫查理",
                source_occurred_at=None,
                status_reason="等待人工复核",
                version=2,
            )
        ]
        self.suggestion = SimpleNamespace(
            id=9,
            reason="verified_phone",
            source_customer_id=7,
            target_customer_id=8,
        )
        self.tag_calls: list[tuple[int, list[int], int]] = []
        self.note_calls: list[tuple[int, str, int]] = []
        self.summary_calls: list[dict[str, object]] = []
        self.delete_calls: list[tuple[int, int]] = []
        self.memory_calls: list[tuple[int, int, int, str, int]] = []
        self.merge_calls: list[tuple[int, int, bool]] = []
        self.manual_merge_calls: list[tuple[int, int, int]] = []
        self.list_calls: list[tuple[str | None, int, int, int]] = []
        self.manual_merge_error: Exception | None = None

    async def list_customers(
        self,
        query,
        administrator,
        *,
        offset: int = 0,
        limit: int = 50,
        prioritized: bool = False,
    ):
        """按测试查询返回安全客户卡片，记录管理员编号与是否按工作优先级排序。"""
        self._require_admin(administrator)
        self.list_calls.append((query, administrator.id, offset, limit))
        self.prioritized_calls = [*getattr(self, "prioritized_calls", []), prioritized]
        query_text = query.query if isinstance(query, CustomerListFilters) else query
        if query_text == "订单":
            return [self.card, self.target_card]
        return [self.card] * (limit if offset == 50 else 1)

    async def clear_test_data(self, customer_id, administrator):
        """记录清空测试数据的调用。"""
        self._require_admin(administrator)
        self.cleared = [*getattr(self, "cleared", []), customer_id]
        return {"messages": 1}

    async def get_detail(self, customer_id, administrator):
        """返回不包含手机号明文和密文的客户详情。"""
        self._require_admin(administrator)
        if isinstance(customer_id, CustomerDetailRequest):
            tab = customer_id.tab
            customer_id = customer_id.customer_id
        else:
            tab = "overview"
        if customer_id not in {7, 8}:
            raise CustomerNotFoundError("客户不存在")
        customer = self.card if customer_id == 7 else self.target_card
        base = {
            "customer": customer,
            "masked_phone": customer.masked_phone,
            "active_tab": tab,
        }
        if tab == "stays":
            return {
                **base,
                "orders": [
                    {
                        "id": 31,
                        "property_title": "春和景明",
                        "date_label": "2026年8月14日—8月16日",
                        "status_label": "已确认",
                    }
                ],
            }
        if tab == "service":
            return {
                **base,
                "tasks": [
                    {
                        "id": 11, "type_label": "保洁", "property_title": "东湖小院",
                        "service_date_label": "9月9日", "status_label": "已完成",
                        "can_archive": True, "can_cancel": False,
                        "status_enum": BusinessTaskStatus.COMPLETED,
                        "eligible_actions": frozenset({"archive"}),
                    },
                    {
                        "id": 12, "type_label": "维修", "property_title": "江景大床房",
                        "service_date_label": "9月12日", "status_label": "待分派",
                        "can_archive": False, "can_cancel": True,
                        "status_enum": BusinessTaskStatus.PENDING_ASSIGNMENT,
                        "eligible_actions": frozenset({"assign", "cancel"}),
                    },
                ],
                "complaints": [],
                "conversations": [
                    {
                        "id": 4,
                        "mode_label": "机器人接待",
                        "updated_at_label": "2026年8月14日 09:30",
                    }
                ],
                # 7 号模拟带「测试专用号」标签的测试客户。
                "is_test_account": customer_id == 7,
            }
        if tab == "governance":
            return {
                **base,
                "merge_suggestions": [self.suggestion],
            }
        return {
            **base,
            "tags": self.tags,
            "selected_tag_ids": [1],
            "summary": self.summary,
            "memories": self.memories,
            "current_memories": {},
            "merge_suggestions": [self.suggestion],
        }

    async def get_merge_detail(self, suggestion_id, administrator):
        """返回合并前人工对比所需的脱敏信息。"""
        self._require_admin(administrator)
        if suggestion_id != 9:
            raise CustomerNotFoundError("合并建议不存在")
        return {
            "suggestion": self.suggestion,
            "source": SimpleNamespace(
                id=7,
                display_name="测试客户",
                identity_count=1,
                conversation_count=2,
                order_count=0,
                task_count=1,
                phone="13800138000",
            ),
            "target": SimpleNamespace(
                id=8,
                display_name="订单客户",
                identity_count=1,
                conversation_count=0,
                order_count=3,
                task_count=2,
                phone="未登记",
            ),
        }

    async def create_manual_merge(
        self,
        source_customer_id,
        target_customer_id,
        administrator,
    ):
        """记录手动建议并稳定模拟自合并领域错误。"""
        self._require_admin(administrator)
        if self.manual_merge_error is not None:
            raise self.manual_merge_error
        if source_customer_id == target_customer_id:
            raise CustomerConflictError("不能将客户档案合并到自身")
        self.manual_merge_calls.append(
            (source_customer_id, target_customer_id, administrator.id)
        )
        return 9

    async def set_tags(self, customer_id, tag_ids, administrator):
        """记录标签多选提交。"""
        self._require_admin(administrator)
        self.tag_calls.append((customer_id, tag_ids, administrator.id))

    async def update_note(self, customer_id, note, administrator):
        """记录备注提交。"""
        self._require_admin(administrator)
        self.note_calls.append((customer_id, note, administrator.id))

    async def update_summary(
        self,
        customer_id,
        administrator,
        *,
        short_summary,
        long_summary,
        expected_version,
    ):
        """记录摘要更正提交。"""
        self._require_admin(administrator)
        self.summary_calls.append(
            {
                "customer_id": customer_id,
                "administrator_id": administrator.id,
                "short_summary": short_summary,
                "long_summary": long_summary,
                "expected_version": expected_version,
            }
        )

    async def delete_summary(self, customer_id, administrator):
        """记录摘要删除提交。"""
        self._require_admin(administrator)
        self.delete_calls.append((customer_id, administrator.id))

    async def review_memory(
        self,
        customer_id,
        memory_id,
        administrator,
        *,
        decision,
        expected_version,
    ):
        """记录结构化客户记忆复核。"""
        self._require_admin(administrator)
        self.memory_calls.append(
            (customer_id, memory_id, administrator.id, decision, expected_version)
        )

    async def review_merge(
        self,
        suggestion_id,
        administrator,
        *,
        accepted,
    ):
        """记录合并确认或拒绝。"""
        self._require_admin(administrator)
        self.merge_calls.append(
            (suggestion_id, administrator.id, accepted)
        )

    @staticmethod
    def _require_admin(administrator) -> None:
        """模拟服务层的管理员复核。"""
        if administrator.role is not EmployeeRole.ADMIN:
            raise CustomerPermissionError("只有管理员可以管理客户")


def build_client(
    role: EmployeeRole,
) -> tuple[TestClient, CustomerAdminStub]:
    """创建带签名会话的客户管理测试应用。"""
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="customer-test-secret")
    app.include_router(employee_auth_router)
    app.include_router(customers_router)
    app.add_exception_handler(OperationRefused, handle_operation_refused)
    configure_admin_auth(app, role)
    customers = CustomerAdminStub()
    app.state.customer_admin_service = customers
    return TestClient(app), customers


def login(client: TestClient) -> None:
    """通过独立账号密码表单建立版本化员工会话。"""
    login_admin(client, next_path="/employee/customers")


def detail_csrf(client: TestClient, customer_id: int = 7) -> str:
    """读取客户详情页的一次性 CSRF 令牌。"""
    response = client.get(f"/employee/customers/{customer_id}")
    assert response.status_code == 200
    return re.search(
        r'name="csrf_token" value="([^"]+)"',
        response.text,
    ).group(1)


def merge_csrf(client: TestClient, suggestion_id: int = 9) -> str:
    """读取合并确认页的一次性 CSRF 令牌。"""
    response = client.get(f"/employee/customers/merge/{suggestion_id}")
    assert response.status_code == 200
    return re.search(
        r'name="csrf_token" value="([^"]+)"',
        response.text,
    ).group(1)


@pytest.mark.parametrize("endpoint,method,fields,tab", [
    ("/7/merge/manual", "create_manual_merge", {"target_customer_id": 8}, "governance"),
    ("/7/tags", "set_tags", {}, "overview"),
    ("/7/note", "update_note", {}, "overview"),
    ("/7/summary", "update_summary", {"expected_version": 4}, "memory"),
    ("/7/context-refresh", "refresh_context", {}, "memory"),
    ("/7/summary/delete", "delete_summary", {}, "memory"),
    ("/7/memories/12/confirm", "review_memory", {"expected_version": 2}, "memory"),
    ("/7/test-data/clear", "clear_test_data", {}, "service"),
    ("/7/conversations/4/release", "release_conversation", {}, "service"),
    ("/merge/9/confirm", "review_merge", {}, None),
])
def test_all_customer_posts_restore_html_refusals(endpoint, method,
                                                 fields, tab, monkeypatch):
    """所有写入口均交给正式处理器，回到当前工作页且提示只出现一次。"""
    client, service = build_client(EmployeeRole.ADMIN)
    login(client)
    token = merge_csrf(client) if tab is None else detail_csrf(client)

    async def refuse(*args, **kwargs):
        """只注入领域拒绝，不替换路由、认证、令牌或生产处理器。"""
        raise CustomerPermissionError("操作权限已变更，请联系管理员")

    monkeypatch.setattr(service, method, refuse, raising=False)
    source = "/employee/customers?query=test&page=2"
    response = client.post("/employee/customers" + endpoint,
        data={**fields, "csrf_token": token, "return_to": source},
        headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 303
    target = response.headers["location"]
    if tab is None:
        assert target == "/employee/customers/merge/9"
    else:
        assert target.startswith(f"/employee/customers/7?tab={tab}&return_to=")
    assert "操作权限已变更" in client.get(target).text
    assert "操作权限已变更" not in client.get(target).text


@pytest.mark.parametrize("error,status_code", [
    (CustomerPermissionError, 403), (CustomerNotFoundError, 404), (CustomerConflictError, 409),
])
def test_customer_refusals_keep_json_and_safe_deleted_target(error, status_code, monkeypatch):
    """JSON 状态不变；HTML 删除后不回到不存在档案，外部来源也不能跳出站点。"""
    client, service = build_client(EmployeeRole.ADMIN)
    login(client)

    async def refuse(*args, **kwargs):
        """模拟安全业务拒绝。"""
        raise error("操作已被拒绝")

    monkeypatch.setattr(service, "update_note", refuse)
    for accept in ("application/json", "text/html"):
        response = client.post("/employee/customers/7/note",
            data={"csrf_token": detail_csrf(client), "return_to": "https://evil.example"},
            headers={"Accept": accept}, follow_redirects=False)
        if accept == "application/json":
            assert response.status_code == status_code
            assert response.json() == {"detail": "操作已被拒绝"}
        else:
            assert response.status_code == 303
            assert "evil.example" not in response.headers["location"]
            if status_code == 404:
                assert response.headers["location"] == "/employee/customers"


@pytest.mark.parametrize("error", [CustomerPermissionError, CustomerNotFoundError])
def test_summary_recovery_does_not_render_draft_if_latest_read_is_refused(error, monkeypatch):
    """冲突后若档案已删除或权限变更，只安全回跳，不把草稿或客户资料交给无权限主体。"""
    client, service = build_client(EmployeeRole.ADMIN)
    login(client)
    token = detail_csrf(client)

    async def conflict(*args, **kwargs):
        """保存遇到版本冲突。"""
        raise CustomerConflictError("要点已更新")

    async def refuse(*args, **kwargs):
        """模拟核对最新档案时再次拒绝。"""
        raise error("无法读取档案")

    monkeypatch.setattr(service, "update_summary", conflict)
    monkeypatch.setattr(service, "get_detail", refuse)
    response = client.post("/employee/customers/7/summary",
        data={"csrf_token": token, "expected_version": 4, "short_summary": "SENSITIVE_DRAFT"},
        headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 303
    assert "SENSITIVE_DRAFT" not in response.text
    assert "SENSITIVE_DRAFT" not in str(response.headers)
    if error is CustomerNotFoundError:
        assert response.headers["location"] == "/employee/customers"


def test_customer_missing_get_keeps_404_without_a_redirect_loop():
    """三个 GET 的不存在状态直接返回 HTTP 错误，避免重定向回同一缺失资源。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)
    for path in ("/employee/customers/999", "/employee/customers/merge/999"):
        response = client.get(path, headers={"Accept": "text/html"}, follow_redirects=False)
        assert response.status_code == 404 and "location" not in response.headers


def test_staff_cannot_open_customer_crm() -> None:
    """普通员工不能进入客户列表或伪造合并请求。"""
    client, customers = build_client(EmployeeRole.STAFF)
    login(client)

    index = client.get("/employee/customers")
    detail = client.get(
        "/employee/customers/7",
        params={"merge_query": "订单"},
    )
    merge_detail = client.get("/employee/customers/merge/9")
    manual_merge = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": "forged"},
    )
    merge = client.post(
        "/employee/customers/merge/9/confirm",
        data={"csrf_token": "forged"},
    )

    assert index.status_code == 403
    assert detail.status_code == 403
    assert merge_detail.status_code == 403
    assert manual_merge.status_code == 403
    assert merge.status_code == 403
    assert customers.list_calls == []
    assert customers.manual_merge_calls == []
    assert customers.merge_calls == []


def test_admin_sees_masked_customer_and_multi_select_tags() -> None:
    """详情页只显示脱敏手机号，并支持标签多选。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    index = client.get("/employee/customers")
    detail = client.get("/employee/customers/7")
    # 合并与记忆自 UX-05 起分属治理页与记忆页，默认详情只呈现概览。
    governance = client.get("/employee/customers/7?tab=governance")
    memory = client.get("/employee/customers/7?tab=memory")

    assert index.status_code == 200
    assert "测试客户" in index.text
    assert "138****8000" in detail.text
    assert "13800138000" not in detail.text
    assert "phone_ciphertext" not in detail.text
    assert detail.text.count('name="tag_ids"') == 2
    assert "/employee/customers/merge/9" in governance.text
    assert "客户的狗叫查理" in memory.text
    assert "/employee/customers/7/memories/12/approve" in memory.text
    # 2026-09-29 重做：要点按条列出，待审核记录归「待你确认」，主题名等只在折叠的技术详情里。
    assert "<li>偏好安静</li>" in memory.text
    assert "待你确认" in memory.text
    details = memory.text.index("技术详情")
    assert memory.text.index("pet_dog_name") > details


def test_customer_pages_use_admin_shell_and_responsive_views() -> None:
    """客户列表提供桌面表格与移动卡片，详情和合并页保护写操作。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    index = client.get("/employee/customers")
    detail = client.get("/employee/customers/7")
    memory = client.get("/employee/customers/7?tab=memory")
    merge = client.get("/employee/customers/merge/9")

    assert '/static/admin.js' in index.text
    assert 'href="/employee/customers" aria-current="page"' in detail.text
    assert 'class="responsive-table"' in index.text
    assert 'class="mobile-card-list clean-list"' in index.text
    assert 'data-unsaved-warning' in detail.text
    assert (
        'action="/employee/customers/7/summary/delete" data-danger-confirm='
        in memory.text
    )
    assert (
        'action="/employee/customers/merge/9/confirm" data-confirm='
        in merge.text
    )
    # 这个替身的列表与详情只给脱敏号；合并复核按 D5 显示完整号码，另有专门测试。
    assert "13800138000" not in index.text + detail.text


def test_customer_pages_show_read_only_latest_stay_note() -> None:
    """桌面、移动和详情均展示自动备注，且不污染员工备注输入框。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    index = client.get("/employee/customers?query=订单")
    detail = client.get("/employee/customers/7")
    empty_detail = client.get("/employee/customers/8")

    assert index.status_code == 200
    assert detail.status_code == 200
    assert empty_detail.status_code == 200
    assert index.text.count("8.14-8.16春和景明") == 2
    assert index.text.count("暂无入住记录") == 2
    assert "最新入住备注" in detail.text
    assert "8.14-8.16春和景明" in detail.text
    assert "最新入住备注" in empty_detail.text
    assert "暂无入住记录" in empty_detail.text
    assert (
        '<textarea name="note" maxlength="2000">ROUTE_SOURCE_SECRET_NOTE</textarea>'
        in detail.text
    )
    assert (
        '<textarea name="note" maxlength="2000">8.14-8.16春和景明</textarea>'
        not in detail.text
    )
    assert customers.note_calls == []


def test_latest_stay_note_escapes_untrusted_property_title() -> None:
    """平台房名作为不可信文本展示，不能在 CRM 页面执行 HTML。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    customers.card = CustomerCard(
        id=7,
        display_name="测试客户",
        note="安全员工备注",
        masked_phone="138****8000",
        latest_stay_note='8.14-8.16<script>alert("x")</script>',
    )
    login(client)

    detail = client.get("/employee/customers/7")

    assert detail.status_code == 200
    assert "<script>" not in detail.text
    assert "&lt;script&gt;" in detail.text


def test_admin_can_update_tags_note_and_summary_with_one_time_csrf() -> None:
    """客户写操作使用一次性令牌并向服务层传递清理前的表单值。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    tag_token = detail_csrf(client)
    tags = client.post(
        "/employee/customers/7/tags",
        data={
            "tag_ids": ["1", "2"],
            "csrf_token": tag_token,
        },
        follow_redirects=False,
    )
    replay = client.post(
        "/employee/customers/7/tags",
        data={"tag_ids": ["1"], "csrf_token": tag_token},
        follow_redirects=False,
    )
    note_token = detail_csrf(client)
    note = client.post(
        "/employee/customers/7/note",
        data={"note": " 新备注 ", "csrf_token": note_token},
        follow_redirects=False,
    )
    summary_token = detail_csrf(client)
    summary = client.post(
        "/employee/customers/7/summary",
        data={
            "short_summary": "短摘要",
            "long_summary": "长期摘要",
            "expected_version": "4",
            "csrf_token": summary_token,
        },
        follow_redirects=False,
    )

    assert tags.status_code == 303
    assert replay.status_code == 409
    assert note.status_code == 303
    assert summary.status_code == 303
    assert customers.tag_calls == [(7, [1, 2], 1)]
    assert customers.note_calls == [(7, " 新备注 ", 1)]
    assert customers.summary_calls[0]["expected_version"] == 4


def test_admin_can_delete_summary_and_review_merge() -> None:
    """管理员可以删除摘要，并明确确认或拒绝合并建议。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    delete_token = detail_csrf(client)
    deleted = client.post(
        "/employee/customers/7/summary/delete",
        data={"csrf_token": delete_token},
        follow_redirects=False,
    )
    confirm_token = merge_csrf(client)
    confirmed = client.post(
        "/employee/customers/merge/9/confirm",
        data={"csrf_token": confirm_token},
        follow_redirects=False,
    )
    reject_token = merge_csrf(client)
    rejected = client.post(
        "/employee/customers/merge/9/reject",
        data={"csrf_token": reject_token},
        follow_redirects=False,
    )

    assert deleted.status_code == 303
    assert confirmed.status_code == 303
    assert rejected.status_code == 303
    assert customers.delete_calls == [(7, 1)]
    assert customers.merge_calls == [(9, 1, True), (9, 1, False)]


def test_admin_can_review_structured_customer_memory() -> None:
    """管理员可通过一次性令牌批准结构化客户记忆。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    token = detail_csrf(client)
    reviewed = client.post(
        "/employee/customers/7/memories/12/approve",
        data={"csrf_token": token, "expected_version": "2"},
        follow_redirects=False,
    )

    assert reviewed.status_code == 303
    assert customers.memory_calls == [(7, 12, 1, "approve", 2)]


def test_admin_searches_masked_manual_merge_targets_from_detail() -> None:
    """详情页保留既有内容，并只显示排除来源后的脱敏目标卡片。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    detail = client.get(
        "/employee/customers/7",
        params={"merge_query": "订单", "tab": "governance"},
    )

    assert detail.status_code == 200
    assert "合并客户档案" in detail.text
    assert "来源档案：测试客户（客户 #7）" in detail.text
    assert "目标档案：订单客户（客户 #8）" in detail.text
    assert "139****9000" in detail.text
    assert "13900139000" not in detail.text
    assert "phone_ciphertext" not in detail.text
    assert "目标档案：测试客户（客户 #7）" not in detail.text
    assert customers.list_calls == [("订单", 1, 0, 50)]
    # 合并搜索只取前 50 个，必须保持旧序，不能跟主列表一起改成工作优先级（Spec L1b）。
    assert customers.prioritized_calls == [False]


def test_customer_list_uses_bounded_pagination_and_preserves_search() -> None:
    """客户第二页必须有查询上限，导航链接应保留搜索词。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    response = client.get("/employee/customers?query=老客户&page=2")

    assert response.status_code == 200
    assert customers.list_calls == [("老客户", 1, 50, 51)]
    assert customers.prioritized_calls == [True]
    assert (
        'href="/employee/customers?query=%E8%80%81%E5%AE%A2%E6%88%B7&amp;page=1"'
        in response.text
    )


def test_customer_list_preserves_operational_filters_in_url() -> None:
    """列表把运营筛选传给服务，并在分页链接中完整保留。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    response = client.get(
        "/employee/customers",
        params={
            "query": "订单",
            "stay_status": "in_house",
            "attention": "1",
            "memory_review": "1",
            "merge_review": "1",
            "page": "2",
        },
    )

    assert response.status_code == 200
    filters = customers.list_calls[0][0]
    assert isinstance(filters, CustomerListFilters)
    assert filters.stay_status == "in_house"
    assert filters.attention is True
    assert "stay_status=in_house" in response.text
    assert "memory_review=1" in response.text
    assert "merge_review=1" in response.text


def test_customer_filter_form_accepts_empty_stay_status() -> None:
    """只搜索客户时，原生表单附带的空住宿状态应按未筛选处理。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)

    response = client.get(
        "/employee/customers",
        params={"query": "订单", "stay_status": ""},
    )

    assert response.status_code == 200
    assert customers.list_calls == [("订单", 1, 0, 51)]
    assert "data-filter-form" in response.text
    assert client.get("/employee/customers?stay_status=unknown").status_code == 422


def test_customer_detail_tabs_load_separate_safe_views() -> None:
    """详情页签进入 URL，服务页只展示会话元数据且不展示消息正文。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    stays = client.get("/employee/customers/7?tab=stays")
    service = client.get("/employee/customers/7?tab=service")

    assert stays.status_code == 200
    assert "春和景明" in stays.text
    assert "AI 客户摘要" not in stays.text
    assert 'aria-current="page">住宿记录' in stays.text
    assert service.status_code == 200
    assert "机器人接待" in service.text
    assert "消息正文" not in service.text
    assert "ROUTE_SOURCE_SECRET_NOTE" not in service.text


def test_customer_detail_rejects_unknown_tab() -> None:
    """未知页签返回参数错误，避免静默加载全部客户资料。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    response = client.get("/employee/customers/7?tab=unknown")

    assert response.status_code == 422


def test_manual_merge_uses_one_time_csrf_and_redirects_to_review() -> None:
    """创建建议消耗详情页令牌，并跳转到现有二次复核页。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    token = detail_csrf(client)

    created = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": token},
        follow_redirects=False,
    )
    replay = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": token},
        follow_redirects=False,
    )
    forged = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": "forged"},
        follow_redirects=False,
    )

    assert created.status_code == 303
    assert created.headers["location"] == "/employee/customers/merge/9"
    assert replay.status_code == 409
    assert forged.status_code == 409
    assert customers.manual_merge_calls == [(7, 8, 1)]


def test_manual_merge_self_target_returns_stable_conflict() -> None:
    """自合并领域错误稳定返回冲突，且令牌已经被消耗。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    token = detail_csrf(client)

    response = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "7", "csrf_token": token},
        follow_redirects=False,
    )
    replay = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": token},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "不能将客户档案合并到自身"
    assert replay.status_code == 409
    assert customers.manual_merge_calls == []


def test_unknown_manual_merge_error_returns_redacted_server_error() -> None:
    """未知异常返回统一错误，不能向管理员泄露 SQL 或秘密文本。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    customers.manual_merge_error = RuntimeError(
        "SELECT phone_ciphertext FROM customers; SECRET_DATABASE_VALUE"
    )
    token = detail_csrf(client)

    response = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": token},
        follow_redirects=False,
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "客户管理操作失败"
    assert "phone_ciphertext" not in response.text
    assert "SECRET_DATABASE_VALUE" not in response.text


@pytest.mark.parametrize(
    "error, secret",
    [
        (KeyError("SECRET_KEY"), "SECRET_KEY"),
        (UnicodeError("SECRET_UNICODE_VALUE"), "SECRET_UNICODE_VALUE"),
        (
            UnicodeDecodeError(
                "utf-8",
                b"SECRET_DECODE_VALUE",
                0,
                1,
                "SECRET_DECODE_REASON",
            ),
            "SECRET_DECODE_REASON",
        ),
    ],
)
def test_builtin_error_subclasses_return_redacted_server_error(
    error: Exception,
    secret: str,
) -> None:
    """内建异常即使继承查找或值错误，也不能碰撞领域映射。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    customers.manual_merge_error = error
    token = detail_csrf(client)

    response = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": token},
        follow_redirects=False,
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "客户管理操作失败"
    assert secret not in response.text


@pytest.mark.parametrize(
    "error, expected_status",
    [
        (CustomerPermissionError("只有管理员可以管理客户"), 403),
        (CustomerNotFoundError("目标客户不存在"), 404),
        (CustomerConflictError("客户状态冲突"), 409),
    ],
)
def test_customer_domain_errors_keep_stable_status(
    error: Exception,
    expected_status: int,
) -> None:
    """CRM 专用异常继续映射为稳定且可读的页面状态。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    customers.manual_merge_error = error
    token = detail_csrf(client)

    response = client.post(
        "/employee/customers/7/merge/manual",
        data={"target_customer_id": "8", "csrf_token": token},
        follow_redirects=False,
    )

    assert response.status_code == expected_status
    assert response.json()["detail"] == str(error)


def test_merge_review_explains_direction_and_safe_association_counts() -> None:
    """复核页明确来源停用、目标保留，并只展示聚合关联数量。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    response = client.get("/employee/customers/merge/9")

    assert response.status_code == 200
    assert "来源档案将停用" in response.text
    assert "目标档案将保留" in response.text
    assert "会话 2 个" in response.text
    assert "订单 3 笔" in response.text
    assert "任务 2 项" in response.text
    # D5（2026-10-01）：两侧电话并排显示，帮助判断是否同一人；备注与密文仍不出现。
    assert "13800138000" in response.text
    assert "未登记" in response.text
    assert "phone_ciphertext" not in response.text
    assert "ROUTE_SOURCE_SECRET_NOTE" not in response.text
    assert "ROUTE_TARGET_SECRET_NOTE" not in response.text
    # F06：两份档案都能打开查看，并能回到这条合并复核。
    assert 'href="/employee/customers/7?return_to=/employee/customers/merge/9"' in response.text
    assert 'href="/employee/customers/8?return_to=/employee/customers/merge/9"' in response.text


def test_customer_source_survives_detail_tabs_and_writes() -> None:
    """AC10：从带筛选的列表进档案，页签切换和写操作后返回按钮仍回到原列表。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)
    source = "/employee/customers?q=abc&page=1"

    listing = client.get("/employee/customers?q=abc").text
    assert "/employee/customers/7?return_to=" in listing

    detail = client.get("/employee/customers/7", params={"return_to": source}).text
    assert f'href="{source.replace("&", "&amp;")}">返回客户列表' in detail
    assert "tab=memory&amp;return_to=/employee/customers%3Fq%3Dabc%26page%3D1" in detail
    token = re.search(r'name="csrf_token" value="([^"]+)"', detail).group(1)

    response = client.post(
        "/employee/customers/7/note",
        data={"csrf_token": token, "note": "备注", "return_to": source},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/employee/customers/7?tab=overview&return_to=")
    assert "返回客户列表" in client.get(location).text
    assert f'href="{source.replace("&", "&amp;")}"' in client.get(location).text


def test_customer_source_from_merge_review_goes_back_to_it() -> None:
    """从合并复核打开档案，返回按钮回到那条复核；站外来源退回客户列表。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    from_merge = client.get(
        "/employee/customers/7", params={"return_to": "/employee/customers/merge/9"}
    ).text
    foreign = client.get(
        "/employee/customers/7", params={"return_to": "https://evil.example/"}
    ).text

    assert 'href="/employee/customers/merge/9">返回合并复核' in from_merge
    assert 'href="/employee/customers">返回客户列表' in foreign


def test_customer_csrf_rejects_cross_entity_replay() -> None:
    """客户详情签发的令牌不得用于修改另一个客户。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    csrf_token = detail_csrf(client, customer_id=7)

    response = client.post(
        "/employee/customers/8/note",
        data={"note": "改到别人头上", "csrf_token": csrf_token},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert customers.note_calls == []


def test_customer_merge_csrf_is_not_interchangeable_with_detail_token() -> None:
    """客户详情令牌不得用于确认合并建议，两类作用域必须隔离。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    detail_token = detail_csrf(client, customer_id=7)

    response = client.post(
        "/employee/customers/merge/9/confirm",
        data={"csrf_token": detail_token},
        follow_redirects=False,
    )

    assert response.status_code == 409
    assert customers.merge_calls == []


def test_customer_detail_without_tab_shows_only_the_overview() -> None:
    """列表进入的默认详情只显示概览，不再摊开全部管理区。

    五个标签页早就存在，但日常入口和所有写操作都落回旧的长页面：基础资料、
    标签、备注、AI 摘要、结构化记忆和合并区一次性铺开，手机上要反复滚动。
    旧 URL 仍然可用，只是内容按 overview 呈现。
    """
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    page = client.get("/employee/customers/7")

    assert page.status_code == 200
    assert "客户标签" in page.text
    # 记忆与治理区不该在默认视图里展开。
    assert "结构化客户记忆" not in page.text
    assert "AI 客户摘要" not in page.text


def test_customer_writes_return_to_the_tab_they_came_from() -> None:
    """写操作回到对应标签页，而不是把人扔回长页面顶部。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    cases = {
        "/employee/customers/7/tags": ("tab=overview", {"tag_ids": []}),
        "/employee/customers/7/note": ("tab=overview", {"note": "备注"}),
    }
    for url, (expected_tab, extra) in cases.items():
        token = detail_csrf(client)
        response = client.post(
            url,
            data={"csrf_token": token, **extra},
            follow_redirects=False,
        )
        assert response.status_code == 303, url
        assert expected_tab in response.headers["location"], url


def test_memory_review_returns_to_the_memory_tab() -> None:
    """记忆审核后留在记忆页，便于连续处理下一条。"""
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)
    token = detail_csrf(client)

    response = client.post(
        "/employee/customers/7/memories/3/approve",
        data={"csrf_token": token, "expected_version": "1"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "tab=memory" in response.headers["location"]


def test_service_tab_offers_bulk_archive_and_cancel_to_admins() -> None:
    """客户页的服务任务栏要能批量归档与取消，不能只是只读列表。

    这一栏此前完全没有操作入口，运营要清理某位客户的历史任务只能去任务列表页逐条
    筛。批量能力（含 CSRF、权限与确认计数保护）在 /employee/tasks 已经具备，这里
    只接入口，不新增后端逻辑。
    """
    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    page = client.get("/employee/customers/7?tab=service")

    assert page.status_code == 200
    assert 'action="/employee/tasks/archive-selected"' in page.text
    # 全选框此前漏掉了：勾选逻辑靠 data-select-all，没有它就只能逐条点。
    assert "data-select-all" in page.text
    # 与任务列表页共用同一套表格结构，全选与镜像选择脚本因此直接生效。
    assert 'class="data-table"' in page.text
    assert 'class="mobile-card-list' in page.text
    assert 'formaction="/employee/tasks/cancel-selected"' in page.text
    assert 'name="task_ids" value="11"' in page.text
    assert 'name="task_ids" value="12"' in page.text
    # 客户页刻意不提供永久删除：不可恢复且牵涉墓碑，留在任务列表页做。
    assert "purge-selected" not in page.text


def test_the_bulk_token_on_the_customer_page_is_accepted_by_the_task_routes() -> None:
    """客户页签发的批量令牌必须与任务路由同族同实体，否则功能会静默失效。

    CSRF 的 family 或 entity 对不上时，表单提交只会被拒，页面不会有任何提示说明
    是令牌问题——这类错配从界面上看就是「点了没反应」。
    """
    from homestay_bot.routes import tasks as task_routes

    client, _ = build_client(EmployeeRole.ADMIN)
    login(client)

    page = client.get("/employee/customers/7?tab=service")
    token = re.search(
        r'name="csrf_token" value="([^"]+)"[^>]*>\s*<input[^>]*name="return_to"',
        page.text,
    )
    assert token, "服务标签页没有签发批量令牌"
    # 令牌本身由 admin_form_csrf 校验，这里锁住两处用的是同一个实体常量。
    assert task_routes.BULK_TASK_CSRF_ENTITY == 0


def test_a_non_admin_cannot_reach_the_customer_page_at_all() -> None:
    """非管理员整页都进不去，权限由 _current_admin 一处保证。

    模板里刻意不再判 is_admin：这个页面只有管理员到得了，那个变量永远为真，留着
    会让人误以为这里还有一道权限分支。真要有人放松了路由权限，页面上所有写操作
    都会一起暴露，模板挡住两个按钮毫无意义——纵深防御应该加在路由层，不是这里。
    """
    client, _ = build_client(EmployeeRole.STAFF)
    login(client)

    page = client.get("/employee/customers/7?tab=service")

    assert page.status_code == 403
    assert "archive-selected" not in page.text


def test_clear_test_data_button_only_for_test_accounts_and_requires_csrf():
    """「清空测试数据」只在测试号的接待页出现；提交需一次性 CSRF，员工角色无权限。"""
    client, service = build_client(EmployeeRole.ADMIN)
    login(client)
    assert "清空测试数据" in client.get("/employee/customers/7?tab=service").text
    assert "清空测试数据" not in client.get("/employee/customers/8?tab=service").text
    path = "/employee/customers/7/test-data/clear"
    assert client.post(path, data={"csrf_token": "forged"}).status_code == 409
    token = detail_csrf(client)
    response = client.post(path, data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/employee/customers/7?tab=service"
    assert service.cleared == [7]
    other, _ = build_client(EmployeeRole.STAFF)
    login(other)
    assert other.post(path, data={"csrf_token": token}).status_code == 403


def test_context_refresh_says_queued_and_cooldown_is_a_page_message() -> None:
    """AC14：入队成功后才提示「已排队」；冷却中回到记忆页签说明原因，不是 JSON。"""
    from homestay_bot.services.customer_errors import CustomerConflictError

    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    calls: list[int] = []

    async def refresh_context(customer_id, administrator, *, now):
        """第一次入队成功，第二次处于冷却。"""
        calls.append(customer_id)
        if len(calls) > 1:
            raise CustomerConflictError("刚刚已经重算过，请 9 分钟后再试。")

    customers.refresh_context = refresh_context

    first = client.post(
        "/employee/customers/7/context-refresh",
        data={"csrf_token": detail_csrf(client)},
        follow_redirects=False,
    )
    assert first.status_code == 303 and "tab=memory" in first.headers["location"]
    assert "已排队" in client.get(first.headers["location"]).text

    second = client.post(
        "/employee/customers/7/context-refresh",
        data={"csrf_token": detail_csrf(client)},
        follow_redirects=False,
    )
    assert second.status_code == 303
    page = client.get(second.headers["location"]).text
    assert "请 9 分钟后再试" in page
    assert "已排队" not in page


def test_in_house_badge_uses_the_same_tone_on_desktop_and_phone() -> None:
    """AC15：同一住宿状态在桌面表格和手机卡片用同一种语义色。"""
    client, customers = build_client(EmployeeRole.ADMIN)
    login(client)
    from dataclasses import replace

    customers.card = replace(customers.card, stay_status="in_house", stay_status_label="在住")

    text = client.get("/employee/customers").text

    assert "badge--info\">在住" not in text
    assert text.count("badge--success\">在住") >= 2
