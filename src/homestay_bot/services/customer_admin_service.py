from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from homestay_bot.display import status_zh
from homestay_bot.domain.enums import BusinessTaskStatus, EmployeeRole
from homestay_bot.domain.models import Employee
from homestay_bot.services.customer_errors import (
    CustomerConflictError,
    CustomerPermissionError,
)
from homestay_bot.services.sensitive_data import SensitiveDataCipher
from homestay_bot.services.task_lifecycle_service import ConversationReleaseRepositoryPort
from homestay_bot.services.task_page_service import task_bulk_eligibility

WUHAN_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _wuhan_today() -> date:
    """返回武汉自然日，避免服务器 UTC 日期污染 CRM 展示。"""

    return datetime.now(WUHAN_TIMEZONE).date()


@dataclass(frozen=True)
class CustomerListFilters:
    """保存客户列表可通过 URL 恢复的运营筛选条件。"""

    query: str | None = None
    stay_status: str | None = None
    attention: bool = False
    memory_review: bool = False
    merge_review: bool = False
    tag_id: int | None = None


@dataclass(frozen=True)
class CustomerDetailRequest:
    """通过既有应用服务位置参数传递客户编号和详情页签。"""

    customer_id: int
    tab: str
    # 对话记录页签的翻页游标：只看这条消息之前的一页。
    before_message_id: int | None = None


# 对话记录每页条数：一次入住的来回通常在这之内，更早的按「查看更早消息」翻页。
CHAT_PAGE_SIZE = 100
_SENDER_LABELS = {"guest": "客人", "bot": "YuMi 机器人", "servicer": "人工客服"}
_NON_TEXT_LABELS = {
    "image": "[图片]",
    "voice": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "location": "[位置]",
    "link": "[链接]",
    "business_card": "[名片]",
    "miniprogram": "[小程序]",
}


@dataclass(frozen=True)
class CustomerCard:
    """只包含 CRM 页面允许渲染的客户字段。"""

    id: int
    display_name: str
    note: str
    masked_phone: str
    latest_stay_note: str | None = None
    stay_status: str = "none"
    stay_status_label: str = "暂无有效订单"
    property_title: str | None = None
    stay_date_label: str | None = None
    open_task_count: int = 0
    has_attention: bool = False
    has_memory_review: bool = False
    has_merge_review: bool = False
    tag_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeCustomerCard:
    """只包含合并复核所需的安全标量与关联数量。"""

    id: int
    display_name: str
    identity_count: int
    conversation_count: int
    order_count: int
    task_count: int
    # 与客户详情页同一展示规则：完整号码，没有时为「未登记」（D5）。
    phone: str = "未登记"


class CustomerAdminRepositoryPort(Protocol):
    """定义管理员 CRM 页面所需的查询和写操作。"""

    async def clear_test_customer_data(
        self, customer_id: int, administrator_id: int
    ) -> dict[str, int]:
        """清空测试号的聊天与订单；非测试号拒绝。"""

    async def customer_messages(
        self,
        customer_id: int,
        *,
        before_message_id: int | None = None,
        limit: int = 100,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        """返回这位客户一页消息（按时间正序）、是否还有更早消息、隐藏的已清空消息条数。"""

    async def latest_context_refresh_at(self, customer_id: int) -> datetime | None:
        """锁定客户并返回最近重算作业时间，锁保持到入队事务结束。"""

    async def latest_context_refresh_job(self, customer_id: int) -> dict[str, Any] | None:
        """只读返回最近一次手动重新整理任务的状态与时间，没有时为 None。"""

    async def list_customers(
        self,
        query: str | CustomerListFilters | None,
        *,
        offset: int,
        limit: int,
        prioritized: bool = False,
    ) -> list[Any]:
        """按分页边界搜索未合并客户；prioritized 只给主列表，合并搜索保持旧序。"""

    async def customer_list_facts(
        self,
        customer_ids: list[int],
        *,
        today: date,
    ) -> dict[int, dict[str, Any]]:
        """批量返回列表所需的住宿、任务和治理事实。"""

    async def customer_detail(
        self,
        customer_id: int,
        *,
        tab: str | None = None,
    ) -> dict[str, Any]:
        """返回客户关联标签、摘要和合并建议。"""

    async def latest_stay_notes(
        self,
        customer_ids: list[int],
        *,
        today: date,
    ) -> dict[int, str | None]:
        """一次批量返回客户的只读最新入住备注。"""

    async def merge_detail(self, suggestion_id: int) -> dict[str, Any]:
        """返回待审核合并建议及两侧客户。"""

    async def replace_tags(
        self,
        customer_id: int,
        tag_ids: list[int],
        administrator_id: int,
    ) -> tuple[list[int], list[int], int]:
        """替换本地标签并返回增删差异和审计修订号。"""

    async def update_note(
        self,
        customer_id: int,
        note: str,
        administrator_id: int,
    ) -> None:
        """更新客户备注。"""

    async def update_summary(
        self,
        *,
        customer_id: int,
        administrator_id: int,
        short_summary: str,
        long_summary: str,
        expected_version: int,
    ) -> None:
        """管理员更正客户摘要。"""

    async def delete_summary(
        self,
        customer_id: int,
        administrator_id: int,
    ) -> None:
        """删除客户摘要。"""

    async def review_memory(
        self,
        customer_id: int,
        memory_id: int,
        administrator_id: int,
        decision: str,
        expected_version: int,
    ) -> None:
        """复核单条结构化客户记忆。"""

    async def review_merge(
        self,
        suggestion_id: int,
        administrator_id: int,
        accepted: bool,
    ) -> None:
        """确认或拒绝客户合并建议。"""

    async def create_manual_merge_suggestion(
        self,
        source_customer_id: int,
        target_customer_id: int,
        administrator_id: int,
    ) -> int:
        """创建待二次确认的管理员手动合并建议。"""

    async def has_verified_contact_identity(self, customer_id: int) -> bool:
        """判断客户是否关联已验证企业微信客户联系身份。"""

    async def mark_sync_completed(self, customer_id: int) -> None:
        """清除无需同步或已完成的标签待同步状态。"""


# 保留旧协议名，避免现有扩展代码因类型端口更名而中断。
CustomerAdminRepository = CustomerAdminRepositoryPort


class CustomerAdminJobQueue(Protocol):
    """定义企业微信标签同步任务入队接口。"""

    async def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        dedupe_key: str,
    ) -> Any:
        """登记本地提交后的异步标签同步任务。"""


# 手动重算的冷却窗口。后台维护本来每小时跑一次，这个窗口只用于挡住连点造成的
# 重复模型计费，不影响「想立刻重算一次」这个合理需求。
_CONTEXT_REFRESH_COOLDOWN = timedelta(minutes=10)


class CustomerAdminService:
    """执行管理员 CRM 权限、脱敏展示和本地优先写入。"""

    def __init__(
        self,
        repository: CustomerAdminRepositoryPort,
        cipher: SensitiveDataCipher,
        jobs: CustomerAdminJobQueue,
        *,
        tag_sync_enabled: bool,
        release_repository: ConversationReleaseRepositoryPort | None = None,
        local_date_provider: Callable[[], date] | None = None,
    ) -> None:
        """注入 CRM 仓储、加密服务、任务队列、同步开关和武汉日期。"""
        self._repository = repository
        self._release_repository = release_repository
        self._cipher = cipher
        self._jobs = jobs
        self._tag_sync_enabled = tag_sync_enabled
        self._local_date_provider = local_date_provider or _wuhan_today

    async def list_customers(
        self,
        query: str | CustomerListFilters | None,
        administrator: Employee,
        *,
        offset: int,
        limit: int,
        prioritized: bool = False,
    ) -> list[CustomerCard]:
        """按分页边界向管理员返回不含密文的客户卡片。

        prioritized=True 时按工作优先级排序（主列表入口），默认保持旧序供合并搜索。
        """
        self._require_admin(administrator)
        customers = await self._repository.list_customers(
            query,
            offset=offset,
            limit=limit,
            prioritized=prioritized,
        )
        customer_ids = [int(item.id) for item in customers]
        today = self._local_date_provider()
        notes = await self._repository.latest_stay_notes(
            customer_ids,
            today=today,
        )
        facts = await self._repository.customer_list_facts(
            customer_ids,
            today=today,
        )
        return [
            self._card(
                item,
                latest_stay_note=notes.get(int(item.id)),
                facts=facts.get(int(item.id)),
            )
            for item in customers
        ]

    async def get_detail(
        self,
        customer_id: int | CustomerDetailRequest,
        administrator: Employee,
    ) -> dict[str, Any]:
        """按页签返回脱敏详情；旧调用仍保留完整详情兼容性。"""
        self._require_admin(administrator)
        if isinstance(customer_id, CustomerDetailRequest):
            actual_customer_id = customer_id.customer_id
            tab: str | None = customer_id.tab
        else:
            actual_customer_id = customer_id
            tab = None
        detail = (
            await self._repository.customer_detail(actual_customer_id)
            if tab is None
            else await self._repository.customer_detail(
                actual_customer_id,
                tab=tab,
            )
        )
        if tab == "chat" and isinstance(customer_id, CustomerDetailRequest):
            messages, has_older, hidden = await self._repository.customer_messages(
                actual_customer_id,
                before_message_id=customer_id.before_message_id,
                limit=CHAT_PAGE_SIZE,
            )
            detail = {
                **detail,
                "messages": self._chat_rows(messages),
                "has_older_messages": has_older,
                "hidden_cleared_count": hidden,
                "older_before_message_id": messages[0]["id"] if messages else None,
                "is_latest_message_page": customer_id.before_message_id is None,
            }
        if tab == "memory":
            # 只在记忆页签查：这是「重新整理」按钮所在的地方（F14）。
            detail = {
                **detail,
                "context_refresh_job": await self._repository.latest_context_refresh_job(
                    actual_customer_id
                ),
            }
        customer = detail["customer"]
        notes = await self._repository.latest_stay_notes(
            [int(customer.id)],
            today=self._local_date_provider(),
        )
        result = {
            **detail,
            "customer": self._card(
                customer,
                latest_stay_note=notes.get(int(customer.id)),
            ),
            "masked_phone": self._display_phone(customer),
            "active_tab": tab or "overview",
        }
        self._localize_detail(result)
        return result

    async def refresh_context(
        self,
        customer_id: int,
        administrator: Employee,
        *,
        now: datetime,
    ) -> None:
        """按客户冷却后入队，摘要及记忆沿用后台维护与自动晋升规则。

        冷却依据已提交的作业，客户锁覆盖检查到入队，防止跨请求或进程重复触发。
        入队失败随事务回滚，不消耗冷却窗口；本方法不在请求内调用模型。
        """
        self._require_admin(administrator)
        last = await self._repository.latest_context_refresh_at(customer_id)
        if last is not None and now - last < _CONTEXT_REFRESH_COOLDOWN:
            remaining = _CONTEXT_REFRESH_COOLDOWN - (now - last)
            minutes = max(1, int(remaining.total_seconds() // 60) + 1)
            raise CustomerConflictError(
                f"刚刚已经重算过，请 {minutes} 分钟后再试。"
                "后台每小时也会自动更新一次。"
            )
        await self._jobs.enqueue(
            "customer_context_refresh",
            {"customer_id": customer_id},
            dedupe_key=f"customer-context-refresh:{customer_id}:{now.isoformat()}",
        )

    async def set_tags(
        self,
        customer_id: int,
        tag_ids: list[int],
        administrator: Employee,
    ) -> None:
        """先替换本地标签，再按配置和可靠身份决定是否入队同步。"""
        self._require_admin(administrator)
        added, removed, revision = await self._repository.replace_tags(
            customer_id,
            sorted(set(tag_ids)),
            administrator.id,
        )
        if (
            not self._tag_sync_enabled
            or not await self._repository.has_verified_contact_identity(
                customer_id
            )
        ):
            await self._repository.mark_sync_completed(customer_id)
            return
        await self._jobs.enqueue(
            "customer_tag_sync",
            {
                "customer_id": customer_id,
                "add_tag_ids": added,
                "remove_tag_ids": removed,
            },
            dedupe_key=f"customer-tag-sync:{customer_id}:{revision}",
        )

    async def get_merge_detail(
        self,
        suggestion_id: int,
        administrator: Employee,
    ) -> dict[str, Any]:
        """返回合并人工复核信息：编号、名称、电话和关联数量，不含备注或正文。"""
        self._require_admin(administrator)
        detail = await self._repository.merge_detail(suggestion_id)
        return {
            "suggestion": detail["suggestion"],
            "source": self._merge_card(
                detail["source"],
                detail["source_counts"],
                phone=self._display_phone(SimpleNamespace(**detail["source"])),
            ),
            "target": self._merge_card(
                detail["target"],
                detail["target_counts"],
                phone=self._display_phone(SimpleNamespace(**detail["target"])),
            ),
        }

    async def create_manual_merge(
        self,
        source_customer_id: int,
        target_customer_id: int,
        administrator: Employee,
    ) -> int:
        """只允许管理员为两个不同客户创建待复核合并建议。"""
        self._require_admin(administrator)
        if source_customer_id == target_customer_id:
            raise CustomerConflictError("不能将客户档案合并到自身")
        return await self._repository.create_manual_merge_suggestion(
            source_customer_id,
            target_customer_id,
            administrator.id,
        )

    async def release_conversation(
        self, customer_id: int, conversation_id: int, administrator: Employee,
    ) -> None:
        """沿用 CRM 管理员权限，归属检查与交还在仓储锁内一起完成。"""
        self._require_admin(administrator)
        if self._release_repository is None:
            raise CustomerConflictError("会话交还服务尚未配置")
        if not await self._release_repository.release_conversation(
            conversation_id, customer_id=customer_id,
            actor_employee_id=administrator.id, now=datetime.now(UTC),
        ):
            raise CustomerConflictError("会话状态已变化，请刷新后重试")

    async def clear_test_data(self, customer_id: int, administrator: Employee) -> dict[str, int]:
        """管理员清空测试号的聊天与订单（「测试专用号」标签由仓储锁内复核）。"""
        self._require_admin(administrator)
        return await self._repository.clear_test_customer_data(customer_id, administrator.id)

    async def update_note(
        self,
        customer_id: int,
        note: str,
        administrator: Employee,
    ) -> None:
        """清理并保存最多两千字的管理员备注。"""
        self._require_admin(administrator)
        cleaned = note.strip()
        if len(cleaned) > 2000:
            raise CustomerConflictError("客户备注不得超过 2000 个字符")
        await self._repository.update_note(
            customer_id,
            cleaned,
            administrator.id,
        )

    async def update_summary(
        self,
        customer_id: int,
        administrator: Employee,
        *,
        short_summary: str,
        long_summary: str,
        expected_version: int,
    ) -> None:
        """由管理员按读取版本更正摘要，并限制正文长度。"""
        self._require_admin(administrator)
        short_value = short_summary.strip()
        long_value = long_summary.strip()
        if len(short_value) > 4000 or len(long_value) > 8000:
            raise CustomerConflictError("客户摘要内容过长")
        await self._repository.update_summary(
            customer_id=customer_id,
            administrator_id=administrator.id,
            short_summary=short_value,
            long_summary=long_value,
            expected_version=expected_version,
        )

    async def delete_summary(
        self,
        customer_id: int,
        administrator: Employee,
    ) -> None:
        """只允许管理员删除客户摘要。"""
        self._require_admin(administrator)
        await self._repository.delete_summary(
            customer_id,
            administrator.id,
        )

    async def review_memory(
        self,
        customer_id: int,
        memory_id: int,
        administrator: Employee,
        *,
        decision: str,
        expected_version: int,
    ) -> None:
        """只允许管理员批准、拒绝或标记单条客户记忆失效。"""
        self._require_admin(administrator)
        if decision not in {"approve", "reject", "stale"}:
            raise CustomerConflictError("不支持的客户记忆复核操作")
        await self._repository.review_memory(
            customer_id,
            memory_id,
            administrator.id,
            decision,
            expected_version,
        )

    async def review_merge(
        self,
        suggestion_id: int,
        administrator: Employee,
        *,
        accepted: bool,
    ) -> None:
        """只允许管理员确认或拒绝合并建议。"""
        self._require_admin(administrator)
        await self._repository.review_merge(
            suggestion_id,
            administrator.id,
            accepted,
        )

    def _card(
        self,
        customer: Any,
        *,
        latest_stay_note: str | None = None,
        facts: dict[str, Any] | None = None,
    ) -> CustomerCard:
        """从 ORM 或测试对象提取无密文客户卡片。"""
        safe_facts = facts or {}
        return CustomerCard(
            id=int(customer.id),
            display_name=str(customer.display_name),
            note=str(customer.note or ""),
            masked_phone=self._display_phone(customer),
            latest_stay_note=latest_stay_note,
            stay_status=str(safe_facts.get("stay_status", "none")),
            stay_status_label=str(
                safe_facts.get("stay_status_label", "暂无有效订单")
            ),
            property_title=safe_facts.get("property_title"),
            stay_date_label=safe_facts.get("stay_date_label"),
            open_task_count=int(safe_facts.get("open_task_count", 0)),
            has_attention=bool(safe_facts.get("has_attention", False)),
            has_memory_review=bool(
                safe_facts.get("has_memory_review", False)
            ),
            has_merge_review=bool(
                safe_facts.get("has_merge_review", False)
            ),
            tag_names=tuple(safe_facts.get("tag_names", ())),
        )

    @staticmethod
    def _localize_detail(detail: dict[str, Any]) -> None:
        """就地补充中文状态与武汉日期文本，不改动领域原始状态。"""
        order_statuses = {
            "accepted": "已确认",
            "confirmed": "已确认",
            "booked": "已预订",
            "cancelled": "已取消",
        }
        task_types = {
            "cleaning": "保洁",
            "maintenance": "维修",
            "supplies": "补给",
            "special_service": "特殊服务",
            "early_check_in": "提前入住",
            "late_check_out": "延迟退房",
            "manual_contact": "人工联系",
        }
        complaint_statuses = {
            "pending_analysis": "待分析",
            "ready_for_review": "待复核",
            "editing": "编辑中",
            "send_queued": "待发送",
            "delivery_failed": "投递失败",
            "sent": "已发送",
            "returned": "已退回",
            "analysis_failed": "分析失败",
            "cancelled": "已取消",
        }
        memory_statuses = {
            "candidate": "候选",
            "active": "有效",
            "disputed": "有争议",
            "stale": "已失效",
            "superseded": "已替代",
            "rejected": "已拒绝",
        }
        memory_categories = {
            "preference": "偏好",
            "confirmed_fact": "已确认事实",
            "unresolved": "待确认事项",
            "service_history": "服务记录",
        }
        evidence_types = {
            "user_explicit": "客户明确表达",
            "employee_confirmed": "员工确认",
            "model_inference": "模型推断",
        }
        for order in detail.get("orders", []):
            status = CustomerAdminService._value(order.get("status"))
            order["status_label"] = order_statuses.get(status, "其他状态")
            order["date_label"] = CustomerAdminService._date_range_label(
                order.get("check_in_date"),
                order.get("check_out_date"),
            )
        for task in detail.get("tasks", []):
            status = CustomerAdminService._value(task.get("status"))
            task_type = CustomerAdminService._value(task.get("task_type"))
            # 查询通常返回枚举，兼容字符串投影；未知状态不给操作资格，避免误当开放态。
            try:
                status_enum = BusinessTaskStatus(status)
            except ValueError:
                status_enum = None
            task["status_enum"] = status_enum
            task["status_label"] = status_zh(status_enum) if status_enum else "待核实"
            task["type_label"] = task_types.get(task_type, "其他任务")
            task["service_date_label"] = CustomerAdminService._date_label(
                task.get("service_date")
            )
            actions = (
                task_bulk_eligibility(
                    status=status_enum,
                    property_id=task.get("property_id"),
                    service_date=task.get("service_date"),
                    archived_at=task.get("archived_at"),
                )
                if status_enum is not None
                else frozenset()
            )
            task["eligible_actions"] = actions
            task["can_archive"] = "archive" in actions
            task["can_cancel"] = "cancel" in actions
        for complaint in detail.get("complaints", []):
            status = CustomerAdminService._value(complaint.get("status"))
            complaint["status_label"] = complaint_statuses.get(
                status,
                "其他状态",
            )
            complaint["updated_at_label"] = CustomerAdminService._time_label(
                complaint.get("updated_at")
            )
        for conversation in detail.get("conversations", []):
            mode = CustomerAdminService._value(conversation.get("mode"))
            conversation["mode_label"] = (
                "人工接待" if mode == "human_active" else "机器人接待"
            )
            conversation["updated_at_label"] = CustomerAdminService._time_label(
                conversation.get("updated_at")
            )
        for memory in detail.get("memories", []):
            memory.status_label = memory_statuses.get(
                CustomerAdminService._value(memory.status),
                "其他状态",
            )
            memory.category_label = memory_categories.get(
                CustomerAdminService._value(memory.category),
                "其他类别",
            )
            memory.evidence_label = evidence_types.get(
                CustomerAdminService._value(memory.evidence_type),
                "其他证据",
            )
            memory.source_time_label = CustomerAdminService._time_label(
                memory.source_occurred_at
            )

    @staticmethod
    def _chat_rows(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """把消息转成页面可直接渲染的行：发送方、武汉时间、日期分隔、非文字类型与投递失败。

        正文原样交给模板转义显示，不在这里拼 HTML。测试号清空后正文为空的消息
        显示「（内容已清空）」，保留时间线上的位置。
        """
        rows: list[dict[str, Any]] = []
        previous_day = ""
        for message in messages:
            origin = CustomerAdminService._value(message.get("origin"))
            sent_at = message.get("sent_at")
            localized = (
                None
                if sent_at is None
                else (
                    sent_at.replace(tzinfo=UTC)
                    if sent_at.tzinfo is None
                    else sent_at
                ).astimezone(WUHAN_TIMEZONE)
            )
            day = (
                f"{localized.year}年{localized.month}月{localized.day}日"
                if localized is not None
                else "时间未知"
            )
            metadata = message.get("message_metadata") or {}
            message_type = str(message.get("message_type") or "text")
            content = message.get("content")
            if message_type != "text":
                label = _NON_TEXT_LABELS.get(message_type, f"[{message_type}]")
                if metadata.get("image_file_id"):
                    label = "[图片：知识配图或欢迎图片]"
                text = label if not content or content == "[图片]" else f"{label} {content}"
            elif content is None or metadata.get("cleared_by"):
                text = "（内容已清空）"
            else:
                text = str(content)
            rows.append(
                {
                    "id": message.get("id"),
                    "origin": origin,
                    "sender_label": _SENDER_LABELS.get(origin, "其他"),
                    "time_label": localized.strftime("%H:%M:%S") if localized else "",
                    "day_label": day if day != previous_day else "",
                    "text": text,
                    "delivery_failed": str(metadata.get("delivery_status", "")) == "failed",
                }
            )
            previous_day = day
        return rows

    @staticmethod
    def _value(value: Any) -> str:
        """从枚举或标量中提取稳定字符串值。"""
        return str(getattr(value, "value", value or "")).lower()

    @staticmethod
    def _date_label(value: date | None) -> str:
        """将日期转换为中文年月日。"""
        if value is None:
            return "日期未定"
        return f"{value.year}年{value.month}月{value.day}日"

    @staticmethod
    def _date_range_label(start: date | None, end: date | None) -> str:
        """将入住和退房日期转换为紧凑中文区间。"""
        if start is None or end is None:
            return "日期未定"
        end_label = (
            f"{end.year}年{end.month}月{end.day}日"
            if end.year != start.year
            else f"{end.month}月{end.day}日"
        )
        return f"{start.year}年{start.month}月{start.day}日—{end_label}"

    @staticmethod
    def _time_label(value: datetime | None) -> str:
        """将数据库时间统一转换为武汉本地时间。"""
        if value is None:
            return "时间未知"
        localized = (
            value.replace(tzinfo=WUHAN_TIMEZONE)
            if value.tzinfo is None
            else value.astimezone(WUHAN_TIMEZONE)
        )
        return localized.strftime("%Y年%-m月%-d日 %H:%M")

    def _display_phone(self, customer: Any) -> str:
        """返回后台显示的完整手机号：优先明文列，存量记录解密密文；没有时显示「未登记」。

        1.41.0 起显示完整号码（用户决定可记录客人信息，只有登录员工可见）。字段名
        `masked_phone` 沿用，避免牵动模板与路由。
        """
        phone = getattr(customer, "phone", None)
        if phone:
            return str(phone)
        ciphertext = getattr(customer, "phone_ciphertext", None)
        if ciphertext is None:
            return "未登记"
        return self._cipher.decrypt(ciphertext)

    @staticmethod
    def _merge_card(customer: Any, counts: Any, *, phone: str) -> MergeCustomerCard:
        """把安全列投影和计数收窄为专用复核卡片。"""
        return MergeCustomerCard(
            id=int(customer["id"]),
            display_name=str(customer["display_name"]),
            identity_count=int(counts["identities"]),
            conversation_count=int(counts["conversations"]),
            order_count=int(counts["orders"]),
            task_count=int(counts["tasks"]),
            phone=phone,
        )

    @staticmethod
    def _require_admin(administrator: Employee) -> None:
        """拒绝停用员工或普通员工进入 CRM。"""
        if (
            not administrator.is_active
            or administrator.role is not EmployeeRole.ADMIN
        ):
            raise CustomerPermissionError("只有管理员可以管理客户")
