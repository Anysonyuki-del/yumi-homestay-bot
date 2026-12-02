from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from homestay_bot.domain.enums import (
    ARCHIVABLE_TASK_STATUSES,
    BusinessTaskStatus,
    EmployeeRole,
)
from homestay_bot.services.customer_admin_service import (
    CustomerAdminService,
    CustomerDetailRequest,
    CustomerListFilters,
)
from homestay_bot.services.sensitive_data import SensitiveDataCipher


def employee(role=EmployeeRole.ADMIN):
    """构造启用员工。"""
    return SimpleNamespace(id=1, role=role, is_active=True)


class CustomerAdminRepositoryStub:
    """记录 CRM 管理服务写操作。"""

    tasks: list[dict] = []

    async def latest_context_refresh_at(self, customer_id):
        """入队单测默认没有历史作业；跨请求冷却由真实仓储集成测试覆盖。"""
        return None

    async def latest_context_refresh_job(self, customer_id):
        """单测默认没有手动整理作业；状态读取由真实仓储集成测试覆盖。"""
        return None

    def __init__(self, cipher) -> None:
        """初始化一个带加密手机号的客户。"""
        self.customer = SimpleNamespace(
            id=7,
            display_name="测试客户",
            phone_ciphertext=cipher.encrypt("13800138000"),
            note="老客户",
        )
        self.tag_calls: list[tuple[int, list[int], int]] = []
        self.note_calls: list[tuple[int, str, int]] = []
        self.summary_calls: list[dict[str, object]] = []
        self.deleted_summaries: list[tuple[int, int]] = []
        self.memory_reviews: list[tuple[int, int, int, str, int]] = []
        self.merge_calls: list[tuple[int, int, bool]] = []
        self.manual_merge_calls: list[tuple[int, int, int]] = []
        self.sync_completed: list[int] = []
        self.latest_stay_note_calls: list[tuple[list[int], date]] = []

    async def list_customers(
        self, query, *, offset: int, limit: int, prioritized: bool = False
    ):
        """返回固定客户列表，并记录是否请求主列表的工作优先级排序。"""
        self.prioritized_calls = [*getattr(self, "prioritized_calls", []), prioritized]
        return [self.customer][offset : offset + limit]

    async def customer_detail(self, customer_id):
        """返回客户、标签和摘要详情。"""
        assert customer_id == 7
        return {
            "customer": self.customer,
            "tags": [],
            "selected_tag_ids": [],
            "summary": None,
            "memories": [],
            "merge_suggestions": [],
            "tasks": list(self.tasks),
        }

    async def latest_stay_notes(self, customer_ids, *, today):
        """记录批量备注读取，并返回固定自动入住备注。"""
        self.latest_stay_note_calls.append((list(customer_ids), today))
        return {7: "8.14-8.16春和景明"}

    async def customer_list_facts(self, customer_ids, *, today):
        """返回列表所需的批量运营事实。"""
        return {
            7: {
                "stay_status": "in_house",
                "stay_status_label": "在住",
                "property_title": "春和景明",
                "stay_date_label": "2026年8月14日入住，8月16日退房",
                "open_task_count": 1,
                "has_attention": True,
                "has_memory_review": True,
                "has_merge_review": False,
                "tag_names": ["老客户"],
            }
        }

    async def merge_detail(self, suggestion_id):
        """返回不含电话、备注或 ORM 对象的复核安全投影。"""
        assert suggestion_id == 9
        return {
            "suggestion": SimpleNamespace(id=9),
            "source": {"id": 7, "display_name": "来源客户"},
            "target": {"id": 8, "display_name": "目标客户"},
            "source_counts": {
                "identities": 1,
                "conversations": 2,
                "orders": 0,
                "tasks": 1,
            },
            "target_counts": {
                "identities": 1,
                "conversations": 0,
                "orders": 3,
                "tasks": 2,
            },
        }

    async def replace_tags(self, customer_id, tag_ids, administrator_id):
        """记录标签替换并返回增删差异。"""
        self.tag_calls.append((customer_id, tag_ids, administrator_id))
        return [2], [3], 17

    async def update_note(self, customer_id, note, administrator_id):
        """记录备注更新。"""
        self.note_calls.append((customer_id, note, administrator_id))

    async def update_summary(self, **fields):
        """记录摘要更正。"""
        self.summary_calls.append(fields)

    async def delete_summary(self, customer_id, administrator_id):
        """记录摘要删除。"""
        self.deleted_summaries.append((customer_id, administrator_id))

    async def review_memory(
        self, customer_id, memory_id, administrator_id, decision, expected_version
    ):
        """记录结构化客户记忆复核。"""
        self.memory_reviews.append(
            (customer_id, memory_id, administrator_id, decision, expected_version)
        )

    async def review_merge(self, suggestion_id, administrator_id, accepted):
        """记录合并确认或拒绝。"""
        self.merge_calls.append(
            (suggestion_id, administrator_id, accepted)
        )

    async def create_manual_merge_suggestion(
        self,
        source_customer_id,
        target_customer_id,
        administrator_id,
    ):
        """记录手动合并建议并返回固定编号。"""
        self.manual_merge_calls.append(
            (
                source_customer_id,
                target_customer_id,
                administrator_id,
            )
        )
        return 23

    async def has_verified_contact_identity(self, customer_id):
        """返回客户存在已验证企业微信客户联系身份。"""
        return True

    async def mark_sync_completed(self, customer_id):
        """记录无需外部同步。"""
        self.sync_completed.append(customer_id)


class JobQueueStub:
    """记录标签同步后台任务。"""

    def __init__(self) -> None:
        """初始化任务列表。"""
        self.items: list[dict[str, object]] = []

    async def enqueue(self, job_type, payload, *, dedupe_key):
        """记录同步任务。"""
        self.items.append(
            {
                "job_type": job_type,
                "payload": payload,
                "dedupe_key": dedupe_key,
            }
        )


class ManualMergeRepositoryStub:
    """只暴露手动合并所需编号接口，禁止读取客户敏感资料。"""

    def __init__(self) -> None:
        """初始化手动合并调用记录。"""
        self.manual_merge_calls: list[tuple[int, int, int]] = []

    async def create_manual_merge_suggestion(
        self,
        source_customer_id,
        target_customer_id,
        administrator_id,
    ):
        """记录三个编号并返回固定建议编号。"""
        self.manual_merge_calls.append(
            (
                source_customer_id,
                target_customer_id,
                administrator_id,
            )
        )
        return 23

    def __getattr__(self, name):
        """任何额外仓储访问都视为读取了不必要的客户资料。"""
        raise AssertionError(f"手动合并不应访问仓储属性：{name}")


@pytest.mark.asyncio
async def test_detail_shows_the_full_phone_to_logged_in_staff() -> None:
    """1.41.0 起 CRM 页面显示完整手机号：用户决定可记录客人信息，只有登录员工可见。

    存量记录只有密文时解密显示；明文列回填后直接读明文。
    """
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
        local_date_provider=lambda: date(2026, 8, 14),
    )

    detail = await service.get_detail(7, employee())

    assert detail["masked_phone"] == "13800138000"
    assert detail["customer"].latest_stay_note == "8.14-8.16春和景明"
    assert detail["customer"].note == "老客户"
    assert repository.latest_stay_note_calls == [
        ([7], date(2026, 8, 14))
    ]


@pytest.mark.asyncio
async def test_list_loads_latest_stay_notes_in_one_batch() -> None:
    """CRM 列表只批量读取一次自动入住备注，并保留人工备注。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    second_customer = SimpleNamespace(
        id=8,
        display_name="第二位客户",
        phone_ciphertext=None,
        note="人工备注二",
    )

    async def list_two_customers(query, *, offset, limit, prioritized=False):
        """返回两个客户，验证服务不会逐客查询订单。"""
        return [repository.customer, second_customer]

    async def latest_stay_notes(customer_ids, *, today):
        """记录完整编号集合并返回其中一位客户的备注。"""
        repository.latest_stay_note_calls.append((list(customer_ids), today))
        return {7: "8.14-8.16春和景明", 8: None}

    repository.list_customers = list_two_customers
    repository.latest_stay_notes = latest_stay_notes
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
        local_date_provider=lambda: date(2026, 8, 14),
    )

    cards = await service.list_customers(
        None,
        employee(),
        offset=0,
        limit=50,
    )

    assert [card.latest_stay_note for card in cards] == [
        "8.14-8.16春和景明",
        None,
    ]
    assert [card.note for card in cards] == ["老客户", "人工备注二"]
    assert repository.latest_stay_note_calls == [
        ([7, 8], date(2026, 8, 14))
    ]


@pytest.mark.asyncio
async def test_list_accepts_operational_filters_and_returns_safe_facts() -> None:
    """列表筛选透传到仓储，客户卡片只增加安全运营字段。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    captured: list[object] = []

    async def filtered_customers(filters, *, offset, limit, prioritized=False):
        """记录结构化筛选并返回一位客户。"""
        captured.append(filters)
        return [repository.customer]

    repository.list_customers = filtered_customers
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
        local_date_provider=lambda: date(2026, 8, 14),
    )
    filters = CustomerListFilters(
        query="安静",
        stay_status="in_house",
        attention=True,
        memory_review=True,
        merge_review=False,
        tag_id=3,
    )

    cards = await service.list_customers(
        filters,
        employee(),
        offset=0,
        limit=51,
    )

    assert captured == [filters]
    assert cards[0].stay_status_label == "在住"
    assert cards[0].property_title == "春和景明"
    assert cards[0].open_task_count == 1
    assert cards[0].tag_names == ("老客户",)
    assert "phone_ciphertext" not in repr(cards[0])


@pytest.mark.asyncio
async def test_detail_request_only_loads_requested_tab() -> None:
    """服务按详情页签查询，住宿页不得顺带读取记忆或治理数据。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    calls: list[tuple[int, str | None]] = []

    async def tab_detail(customer_id, *, tab=None):
        """返回住宿页最小投影并记录页签。"""
        calls.append((customer_id, tab))
        return {
            "customer": repository.customer,
            "orders": [
                {
                    "id": 5,
                    "property_title": "春和景明",
                    "check_in_date": date(2026, 8, 14),
                    "check_out_date": date(2026, 8, 16),
                    "status": "confirmed",
                }
            ],
        }

    repository.customer_detail = tab_detail
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    detail = await service.get_detail(
        CustomerDetailRequest(customer_id=7, tab="stays"),
        employee(),
    )

    assert calls == [(7, "stays")]
    assert detail["active_tab"] == "stays"
    assert detail["orders"][0]["status_label"] == "已确认"
    assert detail["orders"][0]["date_label"] == "2026年8月14日—8月16日"
    assert "memories" not in detail
    assert "merge_suggestions" not in detail


@pytest.mark.asyncio
async def test_merge_detail_returns_dedicated_safe_cards() -> None:
    """合并复核卡片只保留编号、名称、电话（D5）和四类聚合计数。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    service = CustomerAdminService(
        CustomerAdminRepositoryStub(cipher),
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    detail = await service.get_merge_detail(9, employee())

    assert vars(detail["source"]) == {
        "id": 7,
        "display_name": "来源客户",
        "identity_count": 1,
        "conversation_count": 2,
        "order_count": 0,
        "task_count": 1,
        "phone": "未登记",
    }
    assert vars(detail["target"]) == {
        "id": 8,
        "display_name": "目标客户",
        "identity_count": 1,
        "conversation_count": 0,
        "order_count": 3,
        "task_count": 2,
        "phone": "未登记",
    }
    assert "note" not in repr(detail)


@pytest.mark.asyncio
async def test_staff_cannot_modify_customer() -> None:
    """普通员工不能修改客户备注、标签、摘要或合并决定。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    service = CustomerAdminService(
        CustomerAdminRepositoryStub(cipher),
        cipher,
        JobQueueStub(),
        tag_sync_enabled=True,
    )

    with pytest.raises(PermissionError):
        await service.update_note(7, "备注", employee(EmployeeRole.STAFF))


@pytest.mark.asyncio
async def test_local_tags_succeed_when_contact_sync_not_configured() -> None:
    """未配置客户联系 Secret 时仍保存本地标签且不创建同步任务。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    jobs = JobQueueStub()
    service = CustomerAdminService(
        repository,
        cipher,
        jobs,
        tag_sync_enabled=False,
    )

    await service.set_tags(7, [1, 2], employee())

    assert repository.tag_calls == [(7, [1, 2], 1)]
    assert jobs.items == []
    assert repository.sync_completed == [7]


@pytest.mark.asyncio
async def test_linked_customer_enqueues_internal_tag_diff_only() -> None:
    """已关联客户只把内部标签差异放入可重试任务。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    jobs = JobQueueStub()
    service = CustomerAdminService(
        repository,
        cipher,
        jobs,
        tag_sync_enabled=True,
    )

    await service.set_tags(7, [1, 2], employee())

    assert jobs.items[0]["job_type"] == "customer_tag_sync"
    assert jobs.items[0]["payload"] == {
        "customer_id": 7,
        "add_tag_ids": [2],
        "remove_tag_ids": [3],
    }


@pytest.mark.asyncio
async def test_staff_cannot_create_manual_merge() -> None:
    """普通员工不能创建手动合并建议。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = ManualMergeRepositoryStub()
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    with pytest.raises(PermissionError):
        await service.create_manual_merge(
            7,
            8,
            employee(EmployeeRole.STAFF),
        )

    assert repository.manual_merge_calls == []


@pytest.mark.asyncio
async def test_manual_merge_rejects_same_customer() -> None:
    """手动合并不能把客户档案合并到自身。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = ManualMergeRepositoryStub()
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    with pytest.raises(ValueError):
        await service.create_manual_merge(7, 7, employee())

    assert repository.manual_merge_calls == []


@pytest.mark.asyncio
async def test_admin_creates_manual_merge_with_identifiers_only() -> None:
    """管理员仅提交三个编号并得到待复核建议编号。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = ManualMergeRepositoryStub()
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    suggestion_id = await service.create_manual_merge(7, 8, employee())

    assert suggestion_id == 23
    assert repository.manual_merge_calls == [(7, 8, 1)]


@pytest.mark.asyncio
async def test_admin_reviews_structured_memory_through_existing_customer_service() -> None:
    """结构化记忆复核复用既有管理员权限和客户服务边界。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    await service.review_memory(
        7,
        12,
        employee(),
        decision="approve",
        expected_version=3,
    )

    assert repository.memory_reviews == [(7, 12, 1, "approve", 3)]


@pytest.mark.asyncio
async def test_structured_memory_review_rejects_unknown_decision() -> None:
    """未知记忆状态转换必须在服务层停止。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
    )

    with pytest.raises(ValueError, match="不支持"):
        await service.review_memory(
            7,
            12,
            employee(),
            decision="archive",
            expected_version=3,
        )

    assert repository.memory_reviews == []


@pytest.mark.asyncio
async def test_task_actionability_follows_the_same_rule_as_task_routes() -> None:
    """客户页给出的可归档／可取消，必须与 routes/tasks 的批量校验判定一致。

    两处各写一份规则时，界面会出现「勾得上但提交被拒」的按钮：用户看到的是点了
    没反应，服务端其实明确拒绝了。规则来自 ARCHIVABLE_TASK_STATUSES——可归档==终态，
    可取消==非终态，两者互斥且覆盖全部状态。
    """
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    repository.tasks = [
        {"id": index, "status": state, "task_type": "cleaning", "service_date": None}
        for index, state in enumerate(BusinessTaskStatus, start=1)
    ]
    service = CustomerAdminService(
        repository,
        cipher,
        JobQueueStub(),
        tag_sync_enabled=False,
        local_date_provider=lambda: date(2026, 8, 14),
    )

    detail = await service.get_detail(7, employee())

    seen = {task["id"]: task for task in detail["tasks"]}
    assert len(seen) == len(BusinessTaskStatus), "有状态在投影里丢失了"
    for index, state in enumerate(BusinessTaskStatus, start=1):
        task = seen[index]
        expected_archive = state in ARCHIVABLE_TASK_STATUSES
        assert task["can_archive"] is expected_archive, (
            f"{state.value} 的可归档判定与 ARCHIVABLE_TASK_STATUSES 不一致"
        )
        # 互斥且穷尽：没有任何状态既不能归档也不能取消，否则那条任务在页面上
        # 会有复选框却两个按钮都用不了。
        assert task["can_cancel"] is not expected_archive


def test_customer_task_projection_handles_raw_status_and_unknown_safely() -> None:
    """客户任务的字符串状态应有统一标签和资格，未知值不能误开放批量操作。"""
    detail = {
        "tasks": [
            {
                "status": "pending_assignment",
                "task_type": "cleaning",
                "property_id": 101,
                "service_date": date(2026, 10, 2),
                "archived_at": None,
            },
            {
                "status": "expired",
                "archived_at": datetime(2026, 10, 2, tzinfo=UTC),
            },
            {"status": "unrecognized", "archived_at": datetime(2026, 10, 2, tzinfo=UTC)},
        ]
    }

    CustomerAdminService._localize_detail(detail)

    pending, expired, unknown = detail["tasks"]
    assert pending["status"] == "pending_assignment"
    assert pending["status_enum"] is BusinessTaskStatus.PENDING_ASSIGNMENT
    assert pending["status_label"] == "待分派"
    assert pending["eligible_actions"] == frozenset({"assign", "cancel"})
    assert pending["can_cancel"] is True
    assert pending["can_archive"] is False
    assert expired["status_label"] == "已失效"
    assert expired["eligible_actions"] == frozenset({"archive", "purge"})
    assert unknown["status_enum"] is None
    assert unknown["status_label"] == "待核实"
    assert unknown["eligible_actions"] == frozenset()
    assert unknown["can_archive"] is unknown["can_cancel"] is False


@pytest.mark.asyncio
async def test_refreshing_context_enqueues_a_job_instead_of_calling_the_model() -> None:
    """手动重算摘要与记忆走入队，不在请求里同步调模型。

    同步执行会让请求挂到模型超时上限（45 秒），还可能与每小时的后台维护撞上同一
    客户的事务。入队与既有 worker 架构一致，失败可重试，也不阻塞页面。
    """
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    jobs = JobQueueStub()
    service = CustomerAdminService(
        repository,
        cipher,
        jobs,
        tag_sync_enabled=False,
        local_date_provider=lambda: date(2026, 8, 14),
    )

    await service.refresh_context(7, employee(), now=datetime(2026, 8, 14, 10, 0, tzinfo=UTC))

    assert len(jobs.items) == 1
    assert jobs.items[0]["job_type"] == "customer_context_refresh"
    assert jobs.items[0]["payload"] == {"customer_id": 7}


@pytest.mark.asyncio
async def test_merge_cards_show_decrypted_phone_but_never_ciphertext() -> None:
    """D5：两侧电话按详情页同一规则展示（明文优先、存量密文解密），卡片不带密文。"""
    cipher = SensitiveDataCipher(Fernet.generate_key().decode("ascii"))
    repository = CustomerAdminRepositoryStub(cipher)
    base = await repository.merge_detail(9)
    ciphertext = cipher.encrypt("13900000000")

    async def merge_detail(suggestion_id):
        """来源只有存量密文，目标有明文。"""
        return {
            **base,
            "source": {**base["source"], "phone": None, "phone_ciphertext": ciphertext},
            "target": {**base["target"], "phone": "13800000000", "phone_ciphertext": None},
        }

    repository.merge_detail = merge_detail
    service = CustomerAdminService(repository, cipher, JobQueueStub(), tag_sync_enabled=False)

    detail = await service.get_merge_detail(9, employee())

    assert detail["source"].phone == "13900000000"
    assert detail["target"].phone == "13800000000"
    assert repr(ciphertext) not in repr(detail)
