import hashlib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError

from homestay_bot.domain.enums import (
    BusinessTaskType,
    ConversationMode,
    JobStatus,
    KnowledgeReferralStatus,
    Language,
    MessageOrigin,
)
from homestay_bot.domain.models import (
    BookingApproval,
    BusinessTask,
    Conversation,
    Customer,
)
from homestay_bot.domain.schemas import BookingRequest
from homestay_bot.domain.task_lifecycle import IDLE_RELEASE_MINUTES
from homestay_bot.integrations.deepseek_client import (
    AssistantDecision,
    AssistantUnavailableError,
    FacilityIssue,
    TaskSuggestion,
)
from homestay_bot.integrations.tourism import (
    TourismSearchError,
    classify_tourism_query,
    contract_plan_items,
    external_live_clauses,
)
from homestay_bot.services.answer_policy import (
    FACILITY_CONFIRM_REPLY_EN,
    FACILITY_CONFIRM_REPLY_ZH,
    TASK_CONFIRM_REPLY_EN,
    TASK_CONFIRM_REPLY_ZH,
    TASK_REGISTERED_REPLY_EN,
    TASK_REGISTERED_REPLY_ZH,
    TaskResolution,
    agitated_cleared_by_plan,
    bare_confirmation,
    facility_fault_exclusion,
    has_facility_fault_signal,
    is_booking_action_request,
    is_homestay_related,
    is_service_request,
    resolve_handoff_reason,
    resolve_task_request,
)
from homestay_bot.services.context_retention import CustomerModelContext, HandoverBrief
from homestay_bot.services.emergency_service import (
    EmergencyClassification,
    EmergencyService,
    emergency_follow_up_reply,
    is_emergency_follow_up,
)
from homestay_bot.services.faq_candidate_service import FAQ_EXCLUDED_PATTERN
from homestay_bot.services.guest_reply_policy import (
    prepare_facility_advice_reply,
    prepare_guest_reply,
    split_guest_reply,
    unconfirmed_fallback,
)
from homestay_bot.services.guest_verification import GuestVerificationService
from homestay_bot.services.handoff_card import (
    HANDOFF_CARD_JOB_TYPE,
    REFERRAL_PURPOSE,
    HandoffCard,
    referral_task_id,
)
from homestay_bot.services.item_coverage import ReferralCandidate
from homestay_bot.services.knowledge_evidence_policy import object_question_key
from homestay_bot.services.knowledge_service import (
    PropertyCard,
    detect_property_topics,
    normalize_text,
    property_card_snippet,
)
from homestay_bot.services.message_service import (
    GuestMessageBatch,
    IncomingMessage,
    substantive_language,
)
from homestay_bot.services.reply_plan import (
    GuestActionResult,
    ReplyPart,
    compose_reply_parts,
    prepare_planned_reply,
)
from homestay_bot.services.sensitive_text import contains_sensitive_text, sanitize_referral_text
from homestay_bot.services.turn_plan import (
    PlanOutcome,
    failed_plan,
    plan_kinds,
    plan_risks,
    usable_plan,
)
from homestay_bot.worker import DeferredRetryJobError

# 企业微信应用 markdown 消息正文上限 2048 字节（UTF-8）。
_MARKDOWN_LIMIT_BYTES = 2048
# 客人原话、摘要等外部文本里的 markdown 与标签符号换成全角：客人写的
# 「[点我](链接)」「<font>」不能在员工端变成可点链接或伪造颜色。
_MARKDOWN_NEUTRALIZE = str.maketrans({"[": "［", "]": "］", "<": "＜", ">": "＞", "`": "｀"})


def _clip_utf8(value: str, budget: int) -> str:
    """按 UTF-8 字节截断且不切断汉字；超出时补省略号。"""
    encoded = value.encode()
    if len(encoded) <= budget:
        return value
    return encoded[: max(0, budget - 3)].decode("utf-8", errors="ignore") + "…"


def _markdown_safe(value: str) -> str:
    """外部文本进 markdown 前去掉换行与可被解释的符号。"""
    return " ".join(value.split()).translate(_MARKDOWN_NEUTRALIZE)


def format_employee_notification(
    *, reason: str, guest: str, room: str, link: str, original: str,
    replied: str | None = "尚未回复客人", account: str = "微信客服",
    handover: Sequence[str] = (), preferences: Sequence[str] = (),
    footer: str = "",
) -> str:
    """员工通知的企业微信 markdown 正文：先说要做什么，再给接手所需的最少信息。

    2026-09-29 用户审查：原纯文字通知标题写「YuMi 接管」像是机器人接手了，客人原话
    排在第六行，也不告诉员工会自动交还。现在顺序是：标题 → 客人与住宿 → 客人刚说
    → 机器人已回 → 接手要点 → 客人偏好 → 提示 → 对话链接。`account` 保留参数以兼容
    调用方，只有一个客服账号时不再显示。`room` 为空时整行省略。
    `replied=None` 表示这类通知与回复客人无关（如自动交还），不写「机器人已回」行。
    """
    del account  # 只有一个微信客服账号，这一行对员工没有信息量。
    lines = [f"**{_clip_utf8(_markdown_safe(reason), 200)}**"]
    lines.append(_clip_utf8(_markdown_safe(guest), 160))
    if room:
        lines.append(_clip_utf8(_markdown_safe(room), 160))
    tail: list[str] = []
    if handover:
        tail.append("**接手要点**")
        tail.extend(f"> {_clip_utf8(_markdown_safe(item), 240)}" for item in handover[:3])
    if preferences:
        tail.append(
            "**客人偏好**："
            + _clip_utf8("；".join(_markdown_safe(item) for item in preferences[:3]), 240)
        )
    if footer:
        tail.append(f'<font color="comment">{_clip_utf8(_markdown_safe(footer), 200)}</font>')
    tail.append(f"[查看对话]({link})")
    fixed = "\n".join([*lines, *tail]).encode()
    # 剩余字节平分给客人原话和机器人回复，整条永不超过平台上限。
    budget = max(60, (_MARKDOWN_LIMIT_BYTES - len(fixed) - 80) // (1 if replied is None else 2))
    lines.append(f"客人刚说：{_clip_utf8(_markdown_safe(original), budget)}")
    if replied is not None:
        lines.append(f"机器人已回：{_clip_utf8(_markdown_safe(replied or '尚未回复客人'), budget)}")
    text = "\n".join([*lines, *tail])
    return _clip_utf8(text, _MARKDOWN_LIMIT_BYTES)


async def load_notification_names(
    conversation: "Conversation", identity_resolver: "WeComIdentityPort | None"
) -> tuple[str, str]:
    """从企业微信读取（客服账号名，客人名）；失败或没有解析器时回退默认名。"""
    customer_service_name, guest_name = "微信客服", "客人"
    if identity_resolver is None:
        return customer_service_name, guest_name
    try:
        customer_service_name = (
            await identity_resolver.get_kf_account_name(conversation.open_kfid)
            or customer_service_name
        )
        guest_name = (
            await identity_resolver.get_kf_customer_name(
                conversation.open_kfid, conversation.external_userid
            )
            or guest_name
        )
    except Exception as error:
        logger.warning("读取通知名称失败：error_type=%s", type(error).__name__)
    return customer_service_name, guest_name


async def resolve_notification_identity(
    conversation: "Conversation",
    *,
    identity_resolver: "WeComIdentityPort | None",
    customer_notification: "CustomerNotificationPort | None",
    names: tuple[str, str] | None = None,
) -> tuple[str, str]:
    """返回员工通知的（客服账号名，客人那一行），转人工与自动交还共用一套取名。

    客人那一行优先用 CRM 备注（「客人备注：8.14-8.16《春和景明》」），没有备注才用
    企业微信客人名称。1.45.0 自动交还通知自己取名，只显示「微信客服」「微信客户」，
    与转人工通知对不上。`names` 为调用方已缓存的（客服账号名，客人名）。
    只有可安全降级的非数据库故障才兜底为默认名；数据库错误向上传播，由外层事务回滚
    （修复 Spec 2026-10-08 fix2 §2.6(2)，V9-R2：共享会话出错后继续执行会掩盖故障，卡片
    按钮在接入前取数失败时必须不调用平台接入）。不在这里回滚共享会话。
    """
    label = ConversationService._employee_notification_label
    customer_service_name, guest_name = names or await load_notification_names(
        conversation, identity_resolver
    )
    customer_service_name = (
        label(customer_service_name, fallback="微信客服", max_bytes=240) or "微信客服"
    )
    guest_name = label(guest_name, fallback="客人") or "客人"
    customer_note = None
    if customer_notification is not None and conversation.customer_id is not None:
        try:
            customer_note = await customer_notification.get_customer_notification_note(
                conversation.customer_id
            )
        except SQLAlchemyError:
            raise
        except Exception as error:
            # 非数据库的备注读取故障不阻塞人工通知，继续使用客人名称兜底。
            logger.warning(
                "客户通知备注读取失败，使用客人名称兜底：error_type=%s",
                type(error).__name__,
            )
    customer_note = label(customer_note)
    display_identity = f"客人备注：{customer_note}" if customer_note else f"客人：{guest_name}"
    return customer_service_name, display_identity

# 员工通知入队时客人回复还没发出、但紧接着会发（回复内容取决于通知是否入队成功）。
_REPLYING_NOTICE = "正在回复客人（回复内容含本次登记结果）"
def _guest_date_zh(value: object) -> str:
    """把 ISO 日期写成「10月3日」；解析不了原样返回。"""
    try:
        day = date.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return f"{day.month}月{day.day}日"


_GUEST_MESSAGE_DEBOUNCE_SECONDS = 3
# 联网查询要等十几秒，先让客人知道在查。固定话术不调用模型，不增加等待；
# 不传问题原文，出口不会补天气开场白，也不标记人工，不会追加转人工收尾。
_LIVE_SEARCH_ACK = {
    Language.ZH: "我帮您查一下最新信息，稍等片刻。",
    Language.EN: "Let me check the latest information for you. One moment, please.",
}
# 客诉即时通知里的中文原因与风险等级，对应 ComplaintService.classify 的取值。
_COMPLAINT_REASON_LABELS = {
    "refund": "退款或赔偿诉求",
    "complaint": "平台投诉或差评",
    "agitated": "客人情绪激动",
}
_COMPLAINT_RISK_LABELS = {"critical": "严重", "high": "高", "normal": "一般"}
# 紧急类别的中文名，用于员工通知，对应 EmergencyService 的类别代码。
_EMERGENCY_CATEGORY_LABELS = {
    "fire": "火情或烟雾",
    "gas": "燃气气味",
    "electric": "漏电或触电",
    "medical": "身体不适或受伤",
    "violence": "人身安全威胁",
    "access": "无法进门",
}


def describe_handoff_reason(text: str) -> str:
    """把转人工原因代码（price、refund、emergency 类别等）换成员工能读的中文。

    转人工通知和自动交还通知共用；交还通知读的是审计里记下的原始代码。
    """
    labels = {
        **_COMPLAINT_REASON_LABELS, **_EMERGENCY_CATEGORY_LABELS,
        "manual_request_or_media": "客人请求人工协助",
        "assistant_unavailable": "问答服务暂时不可用",
        "early_check_in": "提前入住申请", "price": "价格协商",
        "servicer_reply": "员工正在接待",
    }
    for code, label in labels.items():
        text = re.sub(rf"(?<![a-z_]){re.escape(code)}(?![a-z_])", label, text)
    return text
logger = logging.getLogger(__name__)


class ConversationRepository(Protocol):
    """定义会话编排所需的持久化接口。"""

    async def get_or_create(self, message: IncomingMessage) -> Conversation:
        """查找或创建客人会话。"""

    async def save(self, conversation: Conversation) -> None:
        """保存会话状态。"""

    async def lock_activity(self, conversation_id: int) -> None:
        """锁定会话行，串行化入站活动与静默任务消费。"""


@runtime_checkable
class StayWelcomePort(Protocol):
    """欢迎入住消息的去重记录与房源卡片读取（Spec F1/D2）。"""

    async def stay_welcome_sent(self, conversation_id: int, order_id: int) -> bool:
        """本会话是否已为这张订单发过欢迎消息。"""

    async def record_stay_welcome(
        self, *, conversation_id: int, customer_id: int | None, order_id: int
    ) -> None:
        """记录欢迎消息已随回复入队。"""

    async def get_property_card(self, property_id: int) -> PropertyCard | None:
        """读取房源卡片。"""


@runtime_checkable
class ReplyImagePort(Protocol):
    """读取回复配图：知识条目配图和房源欢迎图片（Spec G2、G3）。"""

    async def knowledge_image_file_ids(self, entry_ids: Iterable[int]) -> list[str]:
        """按条目顺序返回启用条目的配图文件名。"""

    async def welcome_image_file_id(self, property_id: int) -> str | None:
        """返回房源欢迎图片文件名。"""


# 一次回复连文字带图最多发几条（Spec D1）：企业微信客服每次最多回 5 条。
MAX_REPLY_MESSAGES = 5


@runtime_checkable
class StayConfirmationPort(Protocol):
    """把确认持久化留在会话仓储，模型只提供本轮意图。"""

    async def prepare_stay_confirmation(
        self,
        conversation_id: int,
        *,
        source_message_id: str,
        today: date,
        order_id: int | None = None,
    ) -> str:
        """准备经客户归属核实的订单确认提示。"""

    async def confirm_stay(
        self, conversation_id: int, *, prompt_message_id: str, guest_message_id: str, now: datetime
    ) -> bool:
        """原子确认未变化的本次订单。"""

    async def decline_stay(self, conversation_id: int, *, prompt_message_id: str) -> None:
        """撤销仍对应当前提示的待确认记录。"""

    async def get_confirmed_stay(
        self, conversation_id: int, *, today: date, allow_history: bool = False, lock: bool = True
    ) -> dict[str, Any] | None:
        """复核客户归属和订单快照；模型前只读，发出前加锁。"""


class ConversationMessageService(Protocol):
    """定义编排层所需的消息记录接口。"""

    async def record_incoming(self, conversation_id: int, message: IncomingMessage) -> bool:
        """保存入站消息并返回是否为新消息。"""

    async def record_bot(
        self,
        conversation_id: int,
        message_id: str,
        content: str,
        sent_at: datetime | None = None,
        message_type: str = "text",
    ) -> None:
        """保存机器人出站消息。"""

    async def build_context(
        self,
        conversation_id: int,
        limit: int = 20,
        through_external_message_id: str | None = None,
        *,
        merged_guest_content: str | None = None,
        merged_guest_count: int = 1,
    ) -> list[dict[str, str]]:
        """返回有限的客人与机器人历史上下文。"""

    async def build_guest_batch(
        self,
        conversation_id: int,
        through_external_message_id: str,
        *,
        quiet_window_seconds: int = 3,
        max_messages: int = 10,
        max_characters: int = 2000,
    ) -> GuestMessageBatch:
        """返回来源边界前、静默窗口内的连续客人文本。"""

    async def has_newer_guest_message(
        self,
        conversation_id: int,
        external_message_id: str,
    ) -> bool:
        """判断来源消息后是否已经有更新的客人问题。"""

    async def has_newer_conversation_activity(
        self,
        conversation_id: int,
        external_message_id: str,
    ) -> bool:
        """判断来源消息后是否出现客人或员工的新活动。"""

    async def source_cleared(self, external_message_id: str) -> bool:
        """来源消息是否已被测试数据清空。"""


class GuestAssistantPort(Protocol):
    """定义会话层调用客服模型的最小接口。"""

    async def respond(
        self,
        *,
        guest_identifier: str,
        language: Language,
        messages: list[dict[str, str]],
        customer_context: CustomerModelContext | None = None,
        stage_timing_sink: Callable[[str, int], None] | None = None,
        guest_history: Sequence[str] | None = None,
        turn_plan: PlanOutcome | None = None,
    ) -> AssistantDecision:
        """返回经过结构校验的客服决定；stage_timing_sink 只用于耗时观测，
        guest_history 是客人本会话更早的消息，只用于追问沿用话题；
        turn_plan 是合并阶段已产生的计划，摘要一致时复用。"""

    async def plan_turn(self, *, text: str, language: Language) -> PlanOutcome:
        """产生本轮计划；任何失败都返回 failed 结果而不抛异常（Spec P1）。"""

    async def respond_ack(
        self,
        *,
        guest_identifier: str,
        language: Language,
        question: str,
    ) -> str:
        """返回无工具的快速温暖安抚。"""


class WeComMessagingPort(Protocol):
    """定义会话层发送客人消息和员工通知的企业微信接口。"""

    async def send_text(
        self,
        open_kfid: str,
        external_userid: str,
        content: str,
        *,
        message_type: str = "text",
        stale_exempt: bool = False,
    ) -> str | None:
        """发送客人文本并返回消息编号；重复阶段返回空值。

        `stale_exempt` 表示安全与承诺类回复：排队期间来了新消息也必须送达，
        出站过时判定不能跳过它。没有排队的直接发送器可以忽略这个参数。
        """

    async def send_internal_text(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        content: str,
    ) -> None:
        """通知值班员工处理人工会话。"""


@runtime_checkable
class ChainedGuestSenderPort(Protocol):
    """能按顺序链式发送多段客人消息的发送器（生产事务 outbox）。"""

    async def send_text_chain(
        self,
        open_kfid: str,
        external_userid: str,
        parts: list[str],
        *,
        message_type: str = "text",
        stale_exempt: bool = False,
    ) -> str | None:
        """只登记第一段，后续段在前一段发送成功后才入队，保证顺序。"""


@runtime_checkable
class ImageChainSenderPort(Protocol):
    """能在文字之后逐张接发配图的发送器（生产事务 outbox）。"""

    async def send_text_with_images(
        self,
        open_kfid: str,
        external_userid: str,
        parts: list[str],
        images: list[str],
        *,
        message_type: str = "text",
        stale_exempt: bool = False,
    ) -> str | None:
        """只登记第一段文字，其余文字段和图片依次在前一条发送成功后入队。"""


@runtime_checkable
class MarkdownNotifierPort(Protocol):
    """能发 markdown 员工通知的发送器（生产事务 outbox）。"""

    async def send_internal_markdown(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        content: str,
    ) -> None:
        """登记一条 markdown 员工通知。"""


@runtime_checkable
class HandoffCardPort(Protocol):
    """能登记转人工按钮卡片的发送器（生产事务 outbox）。

    卡片由 worker 发送：发送前先按最新对话重新整理接手要点，所以这里不带要点。
    """

    async def send_handoff_card(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        customer_id: int | None,
        card: HandoffCard,
    ) -> None:
        """登记一张转人工卡片。"""


@runtime_checkable
class HandoverBriefPort(Protocol):
    """读取员工接手通知用的客户简报（接手要点、偏好、唯一当前订单）。"""

    async def handover_brief(self, customer_id: int) -> HandoverBrief:
        """返回客户简报。"""


class WeComIdentityPort(Protocol):
    """定义员工通知所需的企业微信展示名称查询接口。"""

    async def get_kf_account_name(self, open_kfid: str) -> str | None:
        """返回微信客服账号名称。"""

    async def get_kf_customer_name(
        self,
        open_kfid: str,
        external_userid: str,
    ) -> str | None:
        """返回微信客服客人昵称。"""


class CustomerNotificationPort(Protocol):
    """定义员工通知所需的 CRM 客人备注接口。"""

    async def get_customer_notification_note(
        self,
        customer_id: int,
    ) -> str | None:
        """优先返回自动入住备注，再回退员工手写备注。"""


class PendingApprovalPort(Protocol):
    """定义客人确认资料后创建待审批单的唯一入口。"""

    async def create_pending(
        self,
        conversation_id: int,
        request: BookingRequest,
        *,
        source_message_id: str | None = None,
    ) -> BookingApproval:
        """只创建待审批单，不执行百居易写入。"""


class FrequentFaqPort(Protocol):
    """定义会话层登记高频 FAQ 候选的最小接口。"""

    async def track(
        self,
        *,
        source_message_id: str,
        question: str,
        occurred_at: datetime,
        decision: AssistantDecision,
    ) -> None:
        """在客人回复后记录一次可能的知识候选。"""


class CustomerProfilePort(Protocol):
    """定义会话进入消息上下文前建立正式客户的接口。"""

    async def ensure_for_message(self, message: IncomingMessage) -> Customer:
        """幂等建立客户并返回正式主档。"""


class CustomerContextPort(Protocol):
    """定义按正式客户读取脱敏摘要的接口。"""

    async def load_model_context(
        self, customer_id: int, *, query: str = ""
    ) -> CustomerModelContext:
        """按当前问题返回不含原文和敏感字段的客户摘要。"""


@runtime_checkable
class TaskStatusPort(Protocol):
    """提供按客户归属限定的近期任务状态。"""

    async def list_recent_task_statuses(
        self, customer_id: int
    ) -> list[dict[str, str | int | None]]:
        """返回包含终态的有限记录。"""


class BusinessTaskPort(Protocol):
    """定义会话层保存 AI 待确认任务的最小入口。"""

    async def record_ai_suggestion(
        self,
        *,
        customer_id: int,
        source_message_id: str,
        task_type: BusinessTaskType,
        description: str,
        property_id: int | None = None,
        service_date: date | None = None,
    ) -> BusinessTask:
        """幂等保存一条结构化任务建议。"""


class ConversationAuditPort(Protocol):
    """定义人工接管动作的安全审计入口。"""

    async def record_handoff(
        self,
        *,
        conversation_id: int,
        customer_id: int | None,
        reason: str,
    ) -> None:
        """只记录内部主键和原因代码。"""

    async def latest_handoff_reason(self, conversation_id: int) -> str | None:
        """返回本会话最近一次接管的原因代码；没有接管记录时返回空值。"""


class EmergencyKnowledgePort(Protocol):
    """读取已启用的审核知识，供紧急情况后续的固定处置答复使用。"""

    async def list_active(self) -> list[Any]:
        """返回全部已启用且已审核的知识条目。"""


class ConversationJobPort(Protocol):
    """定义会话阶段任务的持久化入口。"""

    async def enqueue(
        self,
        job_type: str,
        payload: dict[str, object],
        *,
        available_at: datetime | None = None,
        dedupe_key: str | None = None,
    ) -> object:
        """登记可恢复的后台任务。"""

    async def status_for_dedupe_key(self, dedupe_key: str) -> JobStatus | None:
        """返回指定任务状态，供最终阶段确认快速安抚已经投递。"""


@dataclass(frozen=True)
class GuestReplyReceipt:
    """记录客人出口实际正文和发送端返回的消息编号。"""

    content: str
    message_id: str | None


class ComplaintClassifierPort(Protocol):
    """定义本地客诉识别和固定安抚接口。"""

    def classify(self, text: str) -> Any:
        """识别客诉风险。"""

    def classify_all(self, texts: Sequence[str]) -> Any:
        """按业务优先级合并多个规则候选文本的客诉识别结果。"""

    @staticmethod
    def guest_acknowledgement(language: Language = Language.ZH) -> str:
        """返回客诉固定安抚。"""


class ComplaintReviewPort(Protocol):
    """定义客诉记录所需的最小接口。"""

    async def create_or_get(
        self,
        *,
        conversation_id: int,
        source_message_id: str,
        reason: str,
        risk_level: str,
    ) -> Any:
        """按来源消息幂等创建客诉记录。"""


class KnowledgeReferralPort(Protocol):
    """知识缺口转交在会话层需要的最小接口（修复 Spec 2026-10-08 fix2 §2.6(2)）。"""

    async def suppressed(
        self, normalized_question: str, property_id: int | None, *, now: datetime
    ) -> bool:
        """同一问题与房源是否在关闭后的抑制期内。"""

    async def recent_in_conversation(
        self,
        conversation_id: int,
        normalized_question: str,
        property_id: int | None,
        *,
        since: datetime,
    ) -> Any | None:
        """同一会话、同一问题与房源在冷却期内最近的一条转交。"""

    async def find_by_source(self, source_message_id: str, unit_id: str) -> Any | None:
        """按来源消息与单元编号查已有记录。"""

    async def create(self, **fields: Any) -> Any:
        """新建待处理转交。"""


# 同一会话同一问题与房源 24 小时内只转交一次（Spec §2.6(2)）。
_REFERRAL_COOLDOWN = timedelta(hours=24)
# 客人原话引用的最大字数（Spec §2.6(2)）。关闭为「不入库」后的 30 天抑制（D-G16）由后台
# 关闭时写入，这里只读。
_REFERRAL_LABEL_LIMIT = 30
# 客人可见的转交说明：固定文案，{label} 只引用净化后的客人原话，不含模型文字（D-G14 修订）。
_REFERRAL_CREATED = {
    Language.ZH: "「{label}」：资料里还没有确认，已提交管家核实。",
    Language.EN: "“{label}”: this isn't confirmed in our information yet; "
    "we've passed it to the host to check.",
}
_REFERRAL_WAITING = {
    Language.ZH: "「{label}」：已提交管家核实，请稍候。",
    Language.EN: "“{label}”: already passed to the host to check, please wait.",
}
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_LINK = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


def referral_label(text: str) -> str:
    """客人原话引用：先去链接再净化，压成一行、去控制字符、截断到 30 字（Spec §2.6(2)）。"""
    value = sanitize_referral_text(_LINK.sub("", text))
    value = " ".join(_CONTROL_CHARACTERS.sub(" ", value).split())
    value = value.strip("「」“”\"' ，,。.？?！!")
    if len(value) > _REFERRAL_LABEL_LIMIT:
        value = value[: _REFERRAL_LABEL_LIMIT - 1] + "…"
    return value


@dataclass
class _ReplyTiming:
    """一次正式回复的耗时与结果类别，只用于汇总日志（1.40.2），不参与分支判断。"""

    outcome: str = "replied"
    context_ms: int = 0
    respond_ms: int = 0
    stages: list[tuple[str, int]] = field(default_factory=list)

    def add_stage(self, name: str, ms: int) -> None:
        """按发生顺序记录 respond 内部的一个阶段。"""
        self.stages.append((name, ms))


class ConversationService:
    """按来源、会话状态和风险规则编排机器人与人工处理。"""

    _EMPLOYEE_NOTIFICATION_MAX_BYTES = 2048

    _handoff_pattern = re.compile(
        r"人\s*工\s*客\s*服|转\s*人\s*工|找\s*人\s*工|工作人员接待|"
        r"human\s+agent|live\s+agent|staff\s+member",
        re.IGNORECASE,
    )

    @classmethod
    def requests_handoff(cls, text: str) -> bool:
        """否定只约束紧跟的接管动作，不跨分句取消后续请求。"""
        for match in cls._handoff_pattern.finditer(text):
            if not re.search(
                r"(?:不用|不要|不需要|无需|别|不想|不必|no|don't|do not)"
                r"\s*(?:再|帮我|给我|找|联系|转接|转|need a|want a)?\s*$",
                text[:match.start()], re.I,
            ):
                return True
        return False

    @staticmethod
    def _employee_notification_label(
        value: object,
        *,
        fallback: str | None = None,
        max_bytes: int = 600,
    ) -> str | None:
        """把员工通知中的外部展示值压成单行，并按 UTF-8 字节安全限长。"""

        cleaned = " ".join(str(value or "").split())[:200].strip()
        cleaned = ConversationService._truncate_utf8(cleaned, max_bytes=max_bytes)
        return cleaned or fallback

    @staticmethod
    def _truncate_utf8(value: str, *, max_bytes: int) -> str:
        """在不切断多字节字符的前提下，把文本限制在指定 UTF-8 字节数内。"""

        encoded = value.encode("utf-8")
        if len(encoded) <= max_bytes:
            return value
        return encoded[:max_bytes].decode("utf-8", errors="ignore")

    def __init__(
        self,
        *,
        conversations: ConversationRepository,
        messages: ConversationMessageService,
        assistant: GuestAssistantPort,
        emergency_service: EmergencyService,
        wecom: WeComMessagingPort,
        agent_id: int,
        duty_employee_userids: list[str],
        verification: GuestVerificationService | None = None,
        approvals: PendingApprovalPort | None = None,
        approval_base_url: str = "",
        frequent_faq: FrequentFaqPort | None = None,
        customer_profiles: CustomerProfilePort | None = None,
        customer_context: CustomerContextPort | None = None,
        business_tasks: BusinessTaskPort | None = None,
        audit_events: ConversationAuditPort | None = None,
        jobs: ConversationJobPort | None = None,
        identity_resolver: WeComIdentityPort | None = None,
        customer_notification: CustomerNotificationPort | None = None,
        complaint_service: ComplaintClassifierPort | None = None,
        complaint_reviews: ComplaintReviewPort | None = None,
        emergency_knowledge: EmergencyKnowledgePort | None = None,
        knowledge_referrals: KnowledgeReferralPort | None = None,
        defer_model: bool = False,
        commit_boundary: Callable[[], Awaitable[None]] | None = None,
        savepoint_factory: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
    ) -> None:
        """注入仓储、AI、安全分类器和企业微信发送端口。"""
        self._conversations = conversations
        self._messages = messages
        self._verification = verification
        self._last_guest_reply = ""
        self._notification_task_id: int | None = None
        self._assistant = assistant
        self._emergency = emergency_service
        self._wecom = wecom
        self._agent_id = agent_id
        self._duty_employee_userids = duty_employee_userids
        self._approvals = approvals
        self._approval_base_url = approval_base_url.rstrip("/")
        self._frequent_faq = frequent_faq
        self._customer_profiles = customer_profiles
        self._customer_context = customer_context
        self._business_tasks = business_tasks
        self._audit_events = audit_events
        self._jobs = jobs
        self._identity_resolver = identity_resolver
        self._customer_notification = customer_notification
        self._complaint_service = complaint_service
        self._complaint_reviews = complaint_reviews
        self._emergency_knowledge = emergency_knowledge
        self._knowledge_referrals = knowledge_referrals
        # 本次处理新建或复用的转交编号；后台作业提交前写进来源完成收据（Spec §2.6(2)）。
        self.created_referral_ids: list[int] = []
        self._defer_model = defer_model
        self._commit_boundary = commit_boundary
        self._savepoint_factory = savepoint_factory or nullcontext
        self._notification_names: tuple[str, str] | None = None

    async def handle_message(self, message: IncomingMessage) -> None:
        """处理单条已去重消息，确保人工回复不会形成机器人回环。"""
        conversation = await self._conversations.get_or_create(message)
        await self._conversations.lock_activity(conversation.id)
        if self._customer_profiles is not None:
            customer = await self._customer_profiles.ensure_for_message(message)
            if conversation.customer_id != customer.id:
                # 客户关联必须先于消息落库，避免产生没有正式档案的孤立消息。
                conversation.customer_id = customer.id
                await self._conversations.save(conversation)
        if not await self._messages.record_incoming(conversation.id, message):
            return
        if message.origin is MessageOrigin.SERVICER:
            # 一旦人工客服发言，立即锁定人工模式，防止客人下一条消息又触发机器人。
            # 管家只能在企业微信人工接待中发言：会话此刻就是原生人工会话，按已接入
            # 记录，机器人静默、交还时结束会话。1.58.2 测试号：交还后管家继续打字，
            # 企业微信重新接入会话，机器人仍去回复被拒（95018），交还也没结束会话。
            accept = getattr(self._audit_events, "accept_handoff", None)
            if accept is not None:
                if not await self._in_native_session(conversation):
                    # 接入时间取员工消息的发送时间，不取处理时刻：同一次同步里先后处理
                    # 「员工发言」和「结束聊天」时，结束事件晚于发言、却早于处理时刻，
                    # 用处理时刻会被当成旧事件忽略，客人卡在人工接待（Codex 审查 H1）。
                    await accept(
                        conversation.id, servicer_userid="servicer",
                        now=message.sent_at.astimezone(UTC),
                        reason=(
                            None if conversation.mode is ConversationMode.HUMAN_ACTIVE
                            else "servicer_reply"
                        ),
                    )
                    conversation.mode = ConversationMode.HUMAN_ACTIVE
            elif conversation.mode is not ConversationMode.HUMAN_ACTIVE:
                await self._switch_to_human(
                    conversation,
                    "servicer_reply",
                )
            return
        if message.origin is not MessageOrigin.GUEST:
            return
        if await self._in_native_session(conversation):
            return

        detector = getattr(self._conversations, "detect_language", None)
        language = (
            await detector(conversation.id, conversation.language) if detector is not None
            else self._detect_language(message.content, conversation.language)
        )
        if language is not conversation.language:
            conversation.language = language
            await self._conversations.save(conversation)

        emergency = self._emergency.classify(message.content)
        if emergency.is_possible:
            await self._answer_possible_danger(conversation, message)
            # 已给安全提醒并通知，仍允许模型将含糊情况升级为确定危险。
            await self._process_model_reply(conversation, message)
            return
        if emergency.is_emergency:
            await self._escalate_emergency(conversation, message, emergency)
            return

        if self._verification is not None and message.msgtype == "text":
            verification = await self._verification.handle(conversation, message)
            if verification is not None:
                self._notification_task_id, reply = verification
                await self._send_prepared_guest_reply(conversation, reply)
                classification = (self._complaint_service.classify(message.content)
                                  if self._complaint_service is not None else None)
                reason = (f"complaint:{classification.reason}"
                          if classification and classification.is_complaint
                          else "manual_request_or_media")
                # 提交资料不覆盖已有客诉/紧急接管原因，避免巡检错误自动交还。
                if (conversation.mode is not ConversationMode.HUMAN_ACTIVE
                        or (classification and classification.is_complaint)):
                    await self._switch_to_human(conversation, reason)
                await self._notify_employee(
                    conversation, replace(message, content="核对信息请在后台任务查看"),
                    "订单待人工核实",
                )
                return

        classification = self._classify_complaint(self._policy_questions(message.content))
        if classification is not None:
            if classification.reason == "agitated" and self._jobs is not None:
                # 软判定：只命中情绪词时不在请求里规划，登记合并作业后由后台在释放
                # 活动锁的情况下规划复核（Spec §2.3 V5-R2）。
                await self._enqueue_debounce(message)
                return
            await self._enter_complaint_mode(
                conversation,
                message,
                classification,
            )
            return

        if await self._answer_emergency_follow_up(conversation, message):
            return

        # 人工接管只拦截新的高风险事项；客诉处理期间出现房态、旅游等
        # 独立低风险问题时继续由机器人回答，避免一次投诉永久阻塞客服。
        human_reason = resolve_handoff_reason(message.content)
        if (
            conversation.mode is ConversationMode.HUMAN_ACTIVE
            and human_reason == "agitated"
            and self._jobs is not None
        ):
            await self._enqueue_debounce(message)
            return
        if (
            conversation.mode is ConversationMode.HUMAN_ACTIVE
            and human_reason is not None
        ):
            await self._send_guest_reply(
                conversation,
                ("I have received your request." if conversation.language is Language.EN
                 else "我已收到您的诉求。"),
                requires_human=True,
                high_risk=True,
            )
            await self._notify_employee(
                conversation,
                message,
                "人工接待会话收到新的高风险消息",
            )
            return

        if message.msgtype != "text" or self.requests_handoff(message.content):
            await self._escalate_regular(conversation, message)
            return
        if self._defer_model and self._jobs is not None:
            await self._enqueue_debounce(message)
            return

        if not is_homestay_related(message.content):
            if self._jobs is not None:
                # 无关判定是软判定：交给合并作业规划复核，不在即时请求里等待模型。
                await self._enqueue_debounce(message)
                return
            await self._send_unrelated_reply(conversation)
            return

        await self._process_model_reply(conversation, message)

    async def process_debounced_message(self, message: IncomingMessage) -> bool:
        """静默窗口结束后合并当前批次，再决定安抚和最终处理。

        返回本来源的业务处理是否已在合并阶段终结：直接客诉、紧急、固定边界回复、因更新消息
        放弃等都为 True；排出了最终作业为 False，由最终作业写来源完成收据（V8-R1）。
        """
        conversation = await self._conversations.get_or_create(message)
        await self._conversations.lock_activity(conversation.id)
        if await self._messages.has_newer_conversation_activity(
            conversation.id,
            message.msgid,
        ) or await self._in_native_session(conversation):
            return True
        batch = await self._messages.build_guest_batch(
            conversation.id,
            message.msgid,
            quiet_window_seconds=_GUEST_MESSAGE_DEBOUNCE_SECONDS,
            max_messages=10,
            max_characters=2000,
        )
        if not batch.content or batch.message_count < 1:
            return True
        merged_message = replace(
            message,
            content=batch.content,
            metadata={
                **(message.metadata or {}),
                "merged_guest_count": str(batch.message_count),
            },
        )
        rule_contents = self._policy_questions(merged_message.content)
        emergency = EmergencyClassification(False)
        for rule_content in rule_contents:
            emergency = self._emergency.classify(rule_content)
            if emergency.is_emergency:
                break
        if emergency.is_possible:
            await self._answer_possible_danger(conversation, merged_message)
        if emergency.is_emergency:
            await self._escalate_emergency(conversation, merged_message, emergency)
            return True
        turn_plan: PlanOutcome | None = None
        classification = self._classify_complaint(rule_contents)
        if classification is not None:
            if classification.reason == "agitated":
                # 软判定：只命中情绪词时释放锁规划复核；计划判为非客诉则继续正常回复，
                # 且不通知员工（D9）。规划失败时沿用现行规则进入客诉。
                turn_plan = await self._plan_with_released_lock(conversation, merged_message)
                if turn_plan is None:
                    return True
            if not agitated_cleared_by_plan(turn_plan, merged_message.content):
                # 不再进入主回复就返回：先消费同一份计划里的危险（规划误判 Spec §8.2）。
                ended, safety_prefix = await self._early_plan_hazard(
                    conversation, merged_message, turn_plan
                )
                if ended:
                    return True
                await self._enter_complaint_mode(
                    conversation,
                    merged_message,
                    classification,
                    safety_prefix=safety_prefix,
                )
                return True
        handoff_reason = resolve_handoff_reason(merged_message.content, turn_plan)
        if (
            conversation.mode is ConversationMode.HUMAN_ACTIVE
            and handoff_reason == "agitated"
            and turn_plan is None
        ):
            turn_plan = await self._plan_with_released_lock(conversation, merged_message)
            if turn_plan is None:
                return True
            handoff_reason = resolve_handoff_reason(merged_message.content, turn_plan)
        if conversation.mode is ConversationMode.HUMAN_ACTIVE and handoff_reason is not None:
            # 人工接待的高风险确认同样不再进入主回复：有已核验计划时先消费其中的危险，
            # 例如「插座一直滋滋响还发烫！！！可以便宜点吗」（规划误判 Spec §8.2，H176-R2）。
            ended, safety_prefix = (
                await self._early_plan_hazard(conversation, merged_message, turn_plan)
                if turn_plan is not None else (False, None)
            )
            if ended:
                return True
            acknowledgement = (
                "I have received your request." if conversation.language is Language.EN
                else "我已收到您的诉求。"
            )
            if safety_prefix:
                await self._send_combined_safety_reply(
                    conversation, safety_prefix, acknowledgement, message_type="text"
                )
            else:
                await self._send_guest_reply(
                    conversation,
                    acknowledgement,
                    requires_human=True,
                    high_risk=True,
                )
            await self._notify_employee(
                conversation,
                merged_message,
                "人工接待会话收到新的高风险消息",
            )
            return True
        if await self._answer_emergency_follow_up(conversation, merged_message):
            return True
        if self.requests_handoff(merged_message.content):
            await self._escalate_regular(conversation, merged_message)
            return True
        if not is_homestay_related(merged_message.content):
            if turn_plan is None:
                turn_plan = await self._plan_with_released_lock(conversation, merged_message)
                if turn_plan is None:
                    return True
            if not self._plan_keeps_related(turn_plan, merged_message.content):
                await self._send_unrelated_reply(conversation)
                return True
        return not await self._stage_fast_ack(
            conversation, merged_message, turn_plan=turn_plan
        )

    async def process_recorded_message(self, message: IncomingMessage) -> None:
        """处理已完成入站提交的消息，供后台最终回复任务调用。"""
        conversation = await self._conversations.get_or_create(message)
        if await self._in_native_session(conversation):
            return
        message = await self._resolve_fast_ack_delivery(message)
        turn_plan = usable_plan(
            PlanOutcome.from_payload((message.metadata or {}).get("turn_plan")), message.content
        )
        # 人工接管期间只丢弃当前高风险事项；房态、旅游等独立问题仍应回复，
        # 同时保留人工模式，让正在处理的客诉继续由管家跟进。
        if conversation.mode is ConversationMode.HUMAN_ACTIVE:
            reason = resolve_handoff_reason(message.content, turn_plan)
            if reason == "agitated" and turn_plan is None:
                # 只命中情绪词：释放锁规划复核（Spec §2.6）；计划判为非客诉时继续主回复。
                turn_plan = await self._plan_with_released_lock(conversation, message)
                if turn_plan is None:
                    return
                reason = resolve_handoff_reason(message.content, turn_plan)
                if reason is None and self._commit_boundary is not None:
                    # 继续主回复前先提交，释放复核时重新取得的活动锁；主回复结束后
                    # 由 _discard_stale_final 再次加锁复查（V6-R2）。
                    await self._commit_boundary()
            if reason is not None:
                return
        if await self._messages.has_newer_conversation_activity(
            conversation.id,
            message.msgid,
        ):
            return
        await self._process_model_reply(
            conversation,
            message,
            discard_if_stale=True,
            turn_plan=turn_plan,
        )

    async def _resolve_fast_ack_delivery(
        self,
        message: IncomingMessage,
    ) -> IncomingMessage:
        """确认快速安抚已被企业微信接受；仍在发送时延迟最终任务。"""

        metadata = message.metadata or {}
        outbox_id = str(metadata.get("fast_ack_outbox_id", ""))
        if not outbox_id or self._jobs is None:
            return message
        status = await self._jobs.status_for_dedupe_key(outbox_id)
        if status in {JobStatus.PENDING, JobStatus.RUNNING}:
            raise DeferredRetryJobError("快速安抚仍在发送中")
        if status is not JobStatus.COMPLETED:
            # 未找到或发送失败时，最终回复必须承担客人兜底，不能按摘要抑制。
            mutable_metadata = dict(metadata)
            mutable_metadata.pop("fast_ack_sha256", None)
            return replace(message, metadata=mutable_metadata)
        return message

    async def _answer_emergency_follow_up(
        self,
        conversation: Conversation,
        message: IncomingMessage,
    ) -> bool:
        """紧急情况进行中，求助类后续消息给固定处置答复并再次通知员工；已处理时返回真。

        进行中指会话处于人工模式、最近一次接管原因是 emergency:*，员工回复或交还前一直
        有效。答复来自「紧急处置」审核知识或该类别的固定安全提示，不调用模型、不联网：
        1.40.0 之前「我们现在该怎么办」会被送去联网，回了活动推荐。独立问题照常回答。
        """
        if (
            conversation.mode is not ConversationMode.HUMAN_ACTIVE
            or self._audit_events is None
            or not is_emergency_follow_up(message.content)
        ):
            return False
        reason = await self._audit_events.latest_handoff_reason(conversation.id) or ""
        if not reason.startswith("emergency:"):
            return False
        category = reason.split(":", 1)[1]
        entries = (
            await self._emergency_knowledge.list_active()
            if self._emergency_knowledge is not None
            else []
        )
        # 沿用本轮已确认住宿或唯一有效订单，不能从客人自报房号推断。
        stay = None
        if isinstance(self._conversations, StayConfirmationPort):
            stay = await self._conversations.get_confirmed_stay(
                conversation.id, today=datetime.now(ZoneInfo("Asia/Shanghai")).date(), lock=False
            )
        if not stay and self._customer_context is not None and conversation.customer_id:
            context = await self._customer_context.load_model_context(
                conversation.customer_id, query=message.content,
            )
            stay = self._resolve_stay_from_order(context, None)
        reply = emergency_follow_up_reply(
            category, conversation.language, entries, property_id=(stay or {}).get("property_id")
        )
        # 固定文本已经过审核或写死在代码里，不再经过按句筛选的出口，以免处置步骤被删。
        await self._send_prepared_guest_reply(conversation, reply, stale_exempt=True)
        await self._notify_employee(
            conversation,
            message,
            f"紧急情况后续：{_EMERGENCY_CATEGORY_LABELS.get(category, '安全情况')}，客人追问",
        )
        return True

    async def _enter_complaint_mode(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        classification: Any,
        *,
        safety_prefix: str | None = None,
    ) -> None:
        """切换人工并登记客诉分析任务，客人只收到固定安抚。

        `safety_prefix` 为规划补出的可能危险避险正文时，与客诉确认组合成一次回复（规划误判
        Spec §8.2、§8.5 C8-2）：确认语先按原有高危策略处理，再拼上本地固定前缀，最后一次
        发出；高危策略会删去前缀里的追问，所以前缀不再经过它。消息类型仍为 complaint_ack，
        沿用过时豁免。
        """
        await self._switch_to_human(
            conversation,
            f"complaint:{classification.reason or 'complaint'}",
        )
        if self._complaint_service is not None:
            acknowledgement = self._complaint_service.guest_acknowledgement(conversation.language)
            if safety_prefix:
                await self._send_combined_safety_reply(
                    conversation, safety_prefix, acknowledgement, message_type="complaint_ack"
                )
            else:
                await self._send_guest_reply(
                    conversation,
                    acknowledgement,
                    message_type="complaint_ack",
                    requires_human=True,
                    high_risk=True,
                )
        # 客人刚收到「会立即联系管家」：员工通知不能等后台模型分析成功才发，模型不可用
        # 时那会是员工唯一的入口。分析卡片仍由 complaint_review_generate 成功后补发。
        await self._notify_employee(
            conversation,
            message,
            f"客诉待处理：{_COMPLAINT_REASON_LABELS.get(classification.reason, '客人投诉')}"
            f"（风险：{_COMPLAINT_RISK_LABELS.get(classification.risk_level, '高')}），"
            "分析卡片生成后另发",
        )
        if self._complaint_reviews is None:
            return
        review = await self._complaint_reviews.create_or_get(
            conversation_id=conversation.id,
            source_message_id=message.msgid,
            reason=classification.reason or "complaint",
            risk_level=classification.risk_level,
        )
        if self._jobs is not None:
            await self._jobs.enqueue(
                "complaint_review_generate",
                {
                    "review_id": int(review.id),
                    "conversation_id": conversation.id,
                    "source_message_id": message.msgid,
                },
                dedupe_key=f"complaint:{message.msgid}",
            )

    async def _handle_facility_issue(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        advice: list[str] | None,
        *,
        extra_reply: str = "",
        plan_outcome: PlanOutcome | None = None,
    ) -> None:
        """先登记住宿问题任务和员工通知，再发送由建议清单组装的回复。

        `advice` 为 None 表示模型不可用或未给出清单，回复策略会使用固定兜底。
        `plan_outcome` 是本轮计划（含主回复失败时随异常带回的计划，已核对来源摘要）：
        统一任务写入口判定为当前故障才建任务并用「已提交」收尾；规划失败或无计划时
        只给安全提示并请客人确认后再登记（D14），不发「已提交」。
        """
        resolution = resolve_task_request(plan_outcome, message.content)
        if not resolution.register:
            await self._notify_withdrawn(conversation, message, resolution)
            closing = ""
            if resolution.ask_confirm or not resolution.planned:
                closing = (
                    FACILITY_CONFIRM_REPLY_EN
                    if conversation.language is Language.EN
                    else FACILITY_CONFIRM_REPLY_ZH
                )
            reply = prepare_facility_advice_reply(
                advice, conversation.language, action_reply=closing,
                safety_tip=resolution.safety_tip,
            )
            if extra_reply:
                reply = f"{extra_reply}\n\n{reply}"
            await self._send_prepared_guest_reply(conversation, reply)
            return
        decision = AssistantDecision(
            reply_text="", language=conversation.language, intent="facility_issue", confidence=1,
            facility_issue=FacilityIssue(scope="homestay_facility"),
            task_suggestion=TaskSuggestion(
                task_type=BusinessTaskType.MAINTENANCE,
                description=message.content[:500],
            ),
        )
        action_reply = await self._record_task_suggestion(
            conversation, message, decision, plan_outcome=plan_outcome
        )
        # 复用请求登记的 savepoint 和失败口径，通知失败时不能沿用成功收尾。
        reply = prepare_facility_advice_reply(
            advice, conversation.language,
            action_reply=(
                None if decision.action_result and decision.action_result.notification_queued
                else action_reply
            ),
            safety_tip=resolution.safety_tip,
        )
        if extra_reply:
            reply = f"{extra_reply}\n\n{reply}"
        await self._send_prepared_guest_reply(conversation, reply)

    @staticmethod
    def _asks_live_info(content: str, turn_plan: PlanOutcome | None) -> bool:
        """是否值得先发「正在查询」：与主回复同一本店事实／店外信息合同（Spec §12 F12-3）。

        有可用计划时，只有落在店外信息事项内的实时小句才算；普通路径在首响时往往还没有
        计划，此时维持整句词面判断，最终答案仍由主回复按合同决定。
        """
        items = contract_plan_items(turn_plan, content)
        if items is None:
            return classify_tourism_query([{"role": "user", "content": content}]) == "live"
        return bool(external_live_clauses(content, items))

    async def _stage_fast_ack(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        *,
        turn_plan: PlanOutcome | None = None,
    ) -> bool:
        """按需发送快速安抚并登记最终处理任务，再提交让 worker 立即可见；返回是否已排出。"""
        jobs = self._jobs
        if jobs is None:
            return False
        fast_ack_sha256: str | None = None
        sent_ack: GuestReplyReceipt | None = None
        if has_facility_fault_signal(message.content):
            pass
        elif self._asks_live_info(message.content, turn_plan):
            # 1.39.13 测试号验收：联网问题分别等了约 30 秒和 21 秒，期间没有任何回复。
            sent_ack = await self._send_guest_reply(
                conversation,
                _LIVE_SEARCH_ACK.get(conversation.language, _LIVE_SEARCH_ACK[Language.ZH]),
                message_type="ack",
            )
        if sent_ack is not None:
            # 最终阶段只携带摘要，避免在任务载荷中复制一份安抚正文。
            fast_ack_sha256 = hashlib.sha256(sent_ack.content.encode("utf-8")).hexdigest()
        payload: dict[str, object] = {
            "phase": "final",
            "msgid": message.msgid,
            "open_kfid": message.open_kfid,
            "external_userid": message.external_userid,
            "origin": message.origin.value,
            "msgtype": message.msgtype,
            "content": message.content,
            "sent_at": message.sent_at.isoformat(),
        }
        merged_guest_count = str((message.metadata or {}).get("merged_guest_count", ""))
        if merged_guest_count.isdigit() and int(merged_guest_count) > 1:
            payload["merged_guest_count"] = int(merged_guest_count)
        if turn_plan is not None:
            # 合并阶段已产生的计划随最终回复任务传递，后台按来源摘要复用（Spec §2.3）。
            payload["turn_plan"] = turn_plan.to_payload()
        if fast_ack_sha256 is not None and sent_ack is not None and sent_ack.message_id is not None:
            payload["fast_ack_sha256"] = fast_ack_sha256
            if sent_ack.message_id and sent_ack.message_id.startswith("outbox:"):
                payload["fast_ack_outbox_id"] = sent_ack.message_id
        await jobs.enqueue(
            "wecom_process_message",
            payload,
            dedupe_key=f"final:{message.msgid}",
        )
        if self._commit_boundary is not None:
            await self._commit_boundary()
        return True

    async def _enqueue_debounce(self, message: IncomingMessage) -> None:
        """为普通客人文本登记三秒后的静默检查，不提前生成安抚。"""
        jobs = self._jobs
        if jobs is None:
            return
        await jobs.enqueue(
            "wecom_process_message",
            {
                "phase": "debounce",
                "msgid": message.msgid,
                "open_kfid": message.open_kfid,
                "external_userid": message.external_userid,
                "origin": message.origin.value,
                "msgtype": message.msgtype,
                "content": message.content,
                "sent_at": message.sent_at.isoformat(),
            },
            available_at=datetime.now(UTC) + timedelta(seconds=_GUEST_MESSAGE_DEBOUNCE_SECONDS),
            dedupe_key=f"debounce:{message.msgid}",
        )
        if self._commit_boundary is not None:
            await self._commit_boundary()

    @staticmethod
    def _plan_hazard(
        content: str, plan: PlanOutcome | None, emergency: EmergencyService
    ) -> tuple[str, str | None] | None:
        """已核验计划里需要补处置的危险（不发送、无副作用）：返回（等级, 类别）或空。

        与原 `_apply_plan_risk` 的判定逐字相同，两种去重条件分别保留（Spec §8.5 C8-1）：
        - 当前危险只在词面已判紧急时不处置；词面只判可能危险而计划是当前危险时仍升级为
          完整处置（「插座好像漏电了！！！」），返回 ("current", 类别)；
        - 可能危险在词面已判可能危险或紧急时不重复提醒，否则返回 ("possible", None)。
        `plan` 须已由调用方核对来源摘要；为空时不处置。门禁 `reply_regression` 复用同一判定。
        """
        risks = plan_risks(plan)
        if not risks - {"none", "complaint"}:
            return None
        lexical = emergency.classify(content)
        hazard = next(
            (risk.split(":", 1)[1] for risk in sorted(risks) if risk.startswith("current_hazard:")),
            None,
        )
        if hazard is not None and not lexical.is_emergency:
            return ("current", hazard)
        if "possible_hazard" in risks and not (lexical.is_possible or lexical.is_emergency):
            return ("possible", None)
        return None

    async def _apply_plan_risk(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        plan: PlanOutcome | None,
    ) -> bool:
        """消费已核验计划里的危险标签，主回复成功与失败两个出口共用；返回真表示本轮已结束。

        危险语义补漏只升不降（Spec §2.6）：计划判为当前危险而词面未判紧急时完整分类处置并
        接管；判为可能危险而词面未判危险时先给避险提醒，本轮继续。`plan` 须已由调用方
        核对来源摘要，摘要不一致或规划失败时传空，不处置。判定见 `_plan_hazard`。
        """
        found = self._plan_hazard(message.content, plan, self._emergency)
        if found is None:
            return False
        level, category = found
        if level == "current" and category is not None:
            await self._escalate_emergency(
                conversation, message, EmergencyClassification(True, category)
            )
            return True
        await self._answer_possible_danger(conversation, message)
        return False

    async def _early_plan_hazard(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        turn_plan: PlanOutcome | None,
    ) -> tuple[bool, str | None]:
        """软预规划后、不再进入主回复就返回的分支先消费计划危险（规划误判 Spec §8.2）。

        返回（本轮是否已结束, 安全前缀）。当前危险时完整紧急处置并接管，本轮结束；可能危险
        时通知员工，并返回固定避险正文，由调用方与原有确认组合成**一次**客人回复，避免两条
        独立出站任务在重试时越序（H176-R1）。只消费来源摘要一致的计划，规划失败或对不上
        正文时不处置。仍会进入主回复的放行分支不调用这里，沿用原有消费点，避免重复提醒。
        """
        plan = usable_plan(turn_plan, message.content)
        found = self._plan_hazard(message.content, plan, self._emergency) if plan else None
        if found is None:
            return False, None
        level, category = found
        if level == "current" and category is not None:
            await self._escalate_emergency(
                conversation, message, EmergencyClassification(True, category)
            )
            return True, None
        await self._notify_employee(conversation, message, "可能的安全情况")
        return False, self._possible_danger_text(conversation.language)

    def _classify_complaint(self, texts: Sequence[str]) -> Any | None:
        """对全部规则文本做客诉分类，返回应处理的结果；没有客诉时返回空。

        按 `ComplaintService.classify_all` 的业务优先级合并全部变体的原因、风险与退款标记
        （修复 Spec §2.2，F4）；只有全部命中都是情绪词时才返回 agitated，交给软判定复核。
        即时与合并入口共用。
        """
        if self._complaint_service is None:
            return None
        result = self._complaint_service.classify_all(texts)
        return result if result.is_complaint else None

    async def _plan_with_released_lock(
        self,
        conversation: Conversation,
        message: IncomingMessage,
    ) -> PlanOutcome | None:
        """软判定复核的唯一规划入口：先提交释放活动锁，规划后重新加锁并按过时纪律复查。

        返回 None 表示等待期间会话模式、原生人工或最新活动已变化，调用方必须丢弃本轮；
        规划失败返回 failed 结果，调用方沿用现行保守规则。作业仍为 RUNNING，进程中断后
        由 recover_stale 重放；客诉、任务与出站的去重键保证重放不重复副作用（Spec §2.3）。
        没有提交边界或助手不支持规划时不规划，沿用现行规则（已知上限）。
        """
        planner = getattr(self._assistant, "plan_turn", None)
        if planner is None or self._commit_boundary is None:
            return failed_plan(message.content, "planning_unavailable")
        mode = conversation.mode
        await self._commit_boundary()
        outcome: PlanOutcome = await planner(text=message.content, language=conversation.language)
        # 重新加锁会刷新会话行；与 _discard_stale_final 同一判据复查。
        await self._conversations.lock_activity(conversation.id)
        if (
            conversation.mode is not mode
            or await self._in_native_session(conversation)
            or await self._messages.source_cleared(message.msgid)
            or await self._messages.has_newer_conversation_activity(conversation.id, message.msgid)
        ):
            logger.info("软判定规划结果已过时，丢弃本轮：conversation_id=%s", conversation.id)
            return None
        return outcome

    @staticmethod
    def _plan_keeps_related(turn_plan: PlanOutcome | None, text: str) -> bool:
        """无关判定复核：计划成功且有任何非无关项时继续正常流程；规划失败沿用现行规则。"""
        plan = usable_plan(turn_plan, text)
        return plan is not None and bool(plan_kinds(plan) - {"unrelated"})

    @staticmethod
    def _unrelated_text(language: Language) -> str:
        """非民宿问题的固定边界说明；调试台离线镜像（`final_reply`）引用同一份文字。"""
        return (
            "I can help with your stay and travel in Wuhan, but cannot answer this topic."
            if language is Language.EN
            else "我主要协助民宿入住或武汉旅行相关问题，这类问题暂时无法回答。"
        )

    async def _send_unrelated_reply(self, conversation: Conversation) -> None:
        """发送固定的非民宿问题边界说明。"""
        await self._send_guest_reply(conversation, self._unrelated_text(conversation.language))

    @staticmethod
    def _should_send_fast_ack(question: str) -> bool:
        """只为需要后台处理的服务请求发送安抚，普通查询直接等待最终答案。"""
        supply = r"矿泉水|饮用水|纸巾|被子|枕头|床单|毛巾|拖鞋|牙刷|耗材"
        patterns = (
            rf"(?:补|送|拿|更换|换|加).{{0,8}}(?:{supply})",
            rf"(?:{supply}).{{0,8}}(?:补|送|拿|更换|换|加)",
            r"保洁|打扫|收房|收垃圾|调麻将机|生日布置|求婚布置",
            r"提前入住|延迟退房|特殊服务",
            r"help.{0,20}(?:water|towel|blanket)|housekeeping",
        )
        return any(
            re.search(pattern, policy_question, re.IGNORECASE)
            for policy_question in ConversationService._policy_questions(question)
            for pattern in patterns
        )

    @staticmethod
    def _policy_questions(question: str) -> tuple[str, ...]:
        """生成确定性规则候选文本，不改变交给模型和员工的原始合并正文。"""
        flattened = " ".join(question.split())
        compact = re.sub(r"\s+", "", question)
        return tuple(dict.fromkeys((question, flattened, compact)))

    async def _process_model_reply(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        *,
        discard_if_stale: bool = False,
        turn_plan: PlanOutcome | None = None,
    ) -> None:
        """执行耗时模型和业务副作用，并输出一行主链耗时汇总（1.40.2）。

        外层只计时和记日志：主体逻辑原样不动，异常原样抛出。汇总行记结果类别、
        会话编号、msgid 与各段毫秒数，用来决定并行检索、合并等待是否值得优化。
        """
        timing = _ReplyTiming()
        started = monotonic()
        try:
            await self._process_model_reply_body(
                conversation,
                message,
                discard_if_stale=discard_if_stale,
                timing=timing,
                turn_plan=turn_plan,
            )
        except BaseException as error:
            timing.outcome = f"error:{type(error).__name__}"
            raise
        finally:
            total_ms = max(0, round((monotonic() - started) * 1000))
            sent_at = message.sent_at if message.sent_at.tzinfo else message.sent_at.replace(
                tzinfo=UTC
            )
            since_sent_ms = max(0, round((datetime.now(UTC) - sent_at).total_seconds() * 1000))
            logger.info(
                "主链耗时：outcome=%s conversation_id=%s msgid=%s total_ms=%s since_sent_ms=%s "
                "context_ms=%s respond_ms=%s post_ms=%s merged=%s stages=%s",
                timing.outcome,
                conversation.id,
                message.msgid,
                total_ms,
                since_sent_ms,
                timing.context_ms,
                timing.respond_ms,
                max(0, total_ms - timing.context_ms - timing.respond_ms),
                (message.metadata or {}).get("merged_guest_count", "1"),
                ",".join(f"{name}:{ms}" for name, ms in timing.stages),
            )

    async def _process_model_reply_body(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        *,
        discard_if_stale: bool,
        timing: "_ReplyTiming",
        turn_plan: PlanOutcome | None = None,
    ) -> None:
        """执行耗时模型和业务副作用；快速安抚已在前一事务发送。

        timing 只收集耗时与结果类别，不参与任何分支判断。turn_plan 为合并阶段已产生
        的计划，交给 respond 复用；之后设施、任务、接管与危险补漏都读决定里的同一份计划。
        """

        stay_repository = (
            self._conversations if isinstance(self._conversations, StayConfirmationPort) else None
        )
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        pending = dict(conversation.stay_confirmation or {})
        confirmed = None
        # 没有客人确认的住宿时，按名下唯一当前订单识别的住宿（Spec F1）。
        resolved: dict[str, object] | None = None
        progress_reply = ""
        try:
            context_started = monotonic()
            model_context = None
            if self._customer_context is not None and conversation.customer_id is not None:
                model_context = await self._customer_context.load_model_context(
                    conversation.customer_id,
                    query=message.content,
                )
            if (
                conversation.customer_id is not None
                and isinstance(self._customer_context, TaskStatusPort)
                and re.search(
                    r"进度|处理好了吗|完成了吗|送到了吗|申请.{0,8}(?:怎么样|有消息)"
                    r"|request status|any update",
                    message.content,
                    re.I,
                )
            ):
                rows = await self._customer_context.list_recent_task_statuses(
                    conversation.customer_id
                )
                # 多个请求不猜指代，列出可核验编号和状态，不让模型宣称完成。
                statuses = {
                    "pending_confirmation": "待管家确认",
                    "pending_assignment": "待分派",
                    "in_progress": "处理中",
                    "pending_inspection": "待检查",
                    "completed": "已完成",
                    "cancelled": "已取消",
                    "expired": "已失效",
                }
                if conversation.language is Language.EN:
                    statuses = dict(zip(statuses, [
                        "awaiting host confirmation", "awaiting assignment", "in progress",
                        "awaiting inspection", "completed", "cancelled", "expired",
                    ], strict=True))
                progress_reply = (
                    "\n".join(
                        (f"Request {row['task_id']}: {statuses.get(str(row['status']), 'unknown')} "
                         f"(updated: {row['updated_at']})."
                         if conversation.language is Language.EN else
                         f"请求 {row['task_id']}：{statuses.get(str(row['status']), '状态待核实')}"
                         f"（记录更新时间：{row['updated_at']}）。")
                        for row in rows
                    )
                    if rows
                    else ("No request records found." if conversation.language is Language.EN
                          else "暂未找到您的请求记录。")
                )
                model_context = replace(model_context or CustomerModelContext(), open_tasks=rows)
            if stay_repository is not None:
                confirmed = await stay_repository.get_confirmed_stay(
                    conversation.id,
                    today=today,
                    lock=False,
                )
                if confirmed is None and pending.get("status") == "confirmed":
                    pending = {}
                model_context = replace(
                    model_context or CustomerModelContext(),
                    stay_confirmation=pending or None,
                    confirmed_stay=confirmed,
                )
            resolved = self._resolve_stay_from_order(model_context, confirmed)
            if resolved is not None and model_context is not None:
                model_context = replace(model_context, resolved_stay=resolved)
            merged_guest_count_text = str((message.metadata or {}).get("merged_guest_count", "1"))
            merged_guest_count = (
                int(merged_guest_count_text) if merged_guest_count_text.isdigit() else 1
            )
            context_messages = await self._messages.build_context(
                conversation.id,
                limit=3,
                through_external_message_id=message.msgid,
                merged_guest_content=(
                    message.content if merged_guest_count > 1 else None
                ),
                merged_guest_count=merged_guest_count,
            )
            timing.context_ms = max(0, round((monotonic() - context_started) * 1000))
            respond_started = monotonic()
            try:
                respond_options: dict[str, Any] = {}
                if turn_plan is not None:
                    respond_options["turn_plan"] = turn_plan
                decision = await self._assistant.respond(
                    guest_identifier=message.external_userid,
                    language=conversation.language,
                    messages=context_messages,
                    customer_context=model_context,
                    stage_timing_sink=timing.add_stage,
                    guest_history=await self._earlier_guest_messages(conversation, message),
                    **respond_options,
                )
            finally:
                timing.respond_ms = max(0, round((monotonic() - respond_started) * 1000))
        except TourismSearchError as error:
            if discard_if_stale and await self._discard_stale_final(
                conversation,
                message,
            ):
                timing.outcome = "stale_discarded"
                return
            timing.outcome = "tourism_failure"
            await self._escalate_tourism_failure(conversation, message, error)
            return
        except AssistantUnavailableError as error:
            if discard_if_stale and await self._discard_stale_final(
                conversation,
                message,
            ):
                timing.outcome = "stale_discarded"
                return
            # 规划成功、主回复失败时异常带回本轮计划；摘要不一致按无计划处理（V6-R1）。
            failed_plan_outcome = usable_plan(error.plan_outcome, message.content)
            # 计划里的危险与成功出口同样处置，不能因主回复失败退成通用失败话术（B24-R1）。
            if await self._apply_plan_risk(conversation, message, failed_plan_outcome):
                timing.outcome = "emergency"
                return
            failure_resolution = resolve_task_request(failed_plan_outcome, message.content)
            if failure_resolution.ask_confirm and bare_confirmation(message.content):
                await self._send_prepared_guest_reply(
                    conversation, TASK_CONFIRM_REPLY_EN if conversation.language is Language.EN
                    else TASK_CONFIRM_REPLY_ZH,
                )
                return
            if (
                resolve_handoff_reason(message.content, failed_plan_outcome) is None
                and self._is_facility_issue(message.content, None)
                and (failed_plan_outcome is None or failure_resolution.safety_tip)
            ):
                timing.outcome = "facility"
                await self._handle_facility_issue(
                    conversation,
                    message,
                    None,
                    plan_outcome=failed_plan_outcome,
                )
                return
            timing.outcome = "assistant_unavailable"
            await self._escalate_assistant_failure(conversation, message)
            return
        if (
            decision.task_suggestion
            or decision.handoff_reason
            or decision.facility_issue
            or decision.staff_confirmation_required
            or is_service_request(message.content)
            or is_booking_action_request(message.content)
        ):
            await self._load_notification_names(conversation)
        if discard_if_stale and await self._discard_stale_final(
            conversation,
            message,
        ):
            timing.outcome = "stale_discarded"
            return
        if decision.handoff_reason in {
            "emergency:fire",
            "emergency:gas",
            "emergency:electric",
            "emergency:medical",
            "emergency:violence",
        }:
            await self._escalate_emergency(
                conversation,
                message,
                EmergencyClassification(True, decision.handoff_reason.split(":", 1)[1]),
            )
            return
        plan = usable_plan(decision.turn_plan, message.content)
        if await self._apply_plan_risk(conversation, message, plan):
            timing.outcome = "emergency"
            return
        confirmation_reply = ""
        current_stay: dict[str, Any] | None = None
        if stay_repository is not None:
            # 不把过时肯定回复套用到新提示；订单变化时不用旧事实发送个性化答复。
            current = await stay_repository.get_confirmed_stay(conversation.id, today=today)
            current_stay = current
            if confirmed is not None and current != confirmed:
                confirmation_reply = await stay_repository.prepare_stay_confirmation(
                    conversation.id,
                    source_message_id=message.msgid,
                    today=today,
                )
                await self._send_guest_reply(conversation, confirmation_reply)
                return
            intent = decision.stay_confirmation_intent
            prompt_id = str(pending.get("prompt_message_id", ""))
            if intent == "confirm" and pending.get("status") == "pending":
                accepted = await stay_repository.confirm_stay(
                    conversation.id,
                    prompt_message_id=prompt_id,
                    guest_message_id=message.msgid,
                    now=datetime.now(UTC),
                )
                confirmation_reply = (
                    ("Your stay dates and room are confirmed." if accepted
                      else "Your stay details have changed. Please confirm again.")
                     if conversation.language is Language.EN else
                     ("本次入住日期和房间已确认。" if accepted
                      else "入住资料发生变化，请重新确认。")
                )
                if accepted:
                    # 客人刚确认住宿，本轮就能发欢迎消息，不必等下一条。
                    current_stay = await stay_repository.get_confirmed_stay(
                        conversation.id, today=today
                    )
                if not accepted:
                    confirmation_reply += await stay_repository.prepare_stay_confirmation(
                        conversation.id,
                        source_message_id=message.msgid,
                        today=today,
                    )
            elif intent == "decline" and prompt_id:
                await stay_repository.decline_stay(conversation.id, prompt_message_id=prompt_id)
                confirmation_reply = (
                    "Please tell us which dates or room need checking with the host."
                    if conversation.language is Language.EN else
                    "请说明需要核对的日期或房间，管家核实后再确认。"
                )
            elif intent == "select" and decision.stay_order_id is not None:
                confirmation_reply = await stay_repository.prepare_stay_confirmation(
                    conversation.id,
                    source_message_id=message.msgid,
                    today=today,
                    order_id=decision.stay_order_id,
                )
            elif (
                current is None
                and not pending
                # 已按唯一订单识别出房间，不再多问一轮确认（Spec F1）。
                and resolved is None
                and (
                    (model_context is not None and model_context.active_orders)
                    or re.search(
                        r"我的房间号|我住的是|^办理入住$|入住确认|my room number|confirm my stay",
                        message.content, re.I,
                    )
                )
            ):
                confirmation_reply = await stay_repository.prepare_stay_confirmation(
                    conversation.id,
                    source_message_id=message.msgid,
                    today=today,
                )
        local_handoff_reason = resolve_handoff_reason(message.content, decision.turn_plan)
        if (
            local_handoff_reason is None
            and decision.handoff_reason is None
            and self._is_facility_issue(message.content, decision)
            # 计划判定没有当前故障（已修好、否定、过去发生）时不进设施流程（Spec §2.5）。
            and (plan is None or resolve_task_request(plan, message.content).safety_tip)
        ):
            timing.outcome = "facility"
            await self._handle_facility_issue(
                conversation,
                message,
                decision.facility_advice,
                plan_outcome=plan,
                extra_reply="\n\n".join(
                    filter(
                        None,
                        (
                            compose_reply_parts(decision.reply_parts),
                            confirmation_reply,
                            progress_reply,
                        ),
                    )
                ),
            )
            return
        # 先登记请求和通知，再根据实际结果组织收尾，模型不能生成成功承诺。
        # 有真实住宿确认对象时仅反馈核对结果，不附加服务请求追问。
        if confirmation_reply and bare_confirmation(message.content):
            action_reply = ""
        else:
            action_reply = await self._record_task_suggestion(
                conversation, message, decision, plan_outcome=plan
            )
        high_risk = bool(local_handoff_reason or decision.handoff_reason)
        handoff_reason = local_handoff_reason or decision.handoff_reason
        if handoff_reason:
            # 先切人工模式，员工通知等回复发出后再生成：通知要写明机器人实际回了什么
            # （1.43.0 测试号：通知先于回复生成，写着「尚未回复客人」，4 秒后机器人才回复）。
            await self._switch_to_human(conversation, handoff_reason)
        reply_parts = list(decision.reply_parts)
        referral_lines: list[str] = []
        if not high_risk:
            referred, referral_lines = await self._refer_gaps(
                conversation, message, decision.referral_candidates, reply_parts, plan
            )
            # 被转交的缺口去掉未确认分项，改为在出口过滤之后追加固定说明（防过滤删除）。
            reply_parts = [part for part in reply_parts if part.gap_unit not in referred]
        prepared_reply = (
            prepare_planned_reply(
                reply_parts, fallback=decision.reply_text,
                language=conversation.language, question=message.content, high_risk=high_risk,
            )
            # 分项全部被转交时不能退回模型整段正文。
            if reply_parts or not referral_lines
            else ""
        )
        if action_reply and bare_confirmation(message.content) and not high_risk:
            # 无对象时只问清需求，不能同时发出模型猜测的登记结果。
            prepared_reply = ""
        if action_reply and prepared_reply.strip() == unconfirmed_fallback(conversation.language):
            # 模型正文全是执行承诺、被出口过滤成中性兜底时，本轮回复就是实际动作结果，
            # 不在登记结果前加「这项信息暂时无法确认」（修复 Spec §2.4，SR-毛巾）。
            prepared_reply = ""
        if progress_reply:
            prepared_reply = f"{prepared_reply}\n\n{progress_reply}"
        if confirmation_reply:
            prepared_reply = f"{prepared_reply}\n\n{confirmation_reply}"
        if action_reply:
            prepared_reply = f"{prepared_reply}\n\n{action_reply}"
        if referral_lines:
            # 与 action_reply 同一位置、同一方式：出口过滤之后追加，文案固定。
            prepared_reply = prepared_reply + "\n\n" + "\n".join(referral_lines)
        prepared_reply = prepared_reply.lstrip("\n")
        fast_ack_sha256 = str((message.metadata or {}).get("fast_ack_sha256", ""))
        prepared_sha256 = hashlib.sha256(prepared_reply.encode("utf-8")).hexdigest()
        unchanged_ack = (
            not action_reply
            and not confirmation_reply
            and not progress_reply
            and not referral_lines
            and hashlib.sha256(decision.reply_text.encode("utf-8")).hexdigest() == fast_ack_sha256
        )
        welcome_stay = None if high_risk else (current_stay or resolved)
        welcome = await self._stay_welcome_text(
            conversation, welcome_stay, answered_parts=decision.reply_parts
        )
        if welcome:
            prepared_reply = f"{welcome}\n\n{prepared_reply}"
            prepared_sha256 = hashlib.sha256(prepared_reply.encode("utf-8")).hexdigest()
            unchanged_ack = False
        images = (
            []
            if high_risk
            else await self._reply_images(decision, welcome_stay if welcome else None)
        )
        if fast_ack_sha256 != prepared_sha256 and not unchanged_ack:
            await self._send_prepared_guest_reply(
                conversation, prepared_reply, stale_exempt=high_risk, images=images
            )
            if welcome and welcome_stay is not None:
                await self._record_stay_welcome(conversation, welcome_stay)
        else:
            # 快速确认已经发过同样的正文，通知照实写这段已发内容。
            self._last_guest_reply = prepared_reply
        if handoff_reason:
            await self._notify_employee(conversation, message, f"YuMi 接管：{handoff_reason}")
        if not referral_lines:
            # 本轮有转交时不再做整轮级高频 FAQ 统计：缺口已走转交闭环（Spec §2.6(2)）。
            await self._track_frequent_faq(message, decision)

    async def _refer_gaps(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        candidates: Sequence[ReferralCandidate],
        reply_parts: Sequence[ReplyPart],
        plan: PlanOutcome | None,
    ) -> tuple[set[str], list[str]]:
        """把模型选中、本地确认的资料缺口转交管家核实（修复 Spec 2026-10-08 fix2 §2.6(2)）。

        返回（被转交、需从分项中去掉的单元编号，追加在出口过滤之后的固定说明）。调用方已
        确认本轮不是高风险或转人工；这里再要求计划成功且风险为 none、会话为机器人模式，
        单元确实以未确认分项出现（只有实际未覆盖的缺口能转交，不变量 1）。每个单元在保存点
        内创建记录并登记卡片，失败只回滚该单元，客人仍收到现行未确认。会话活动锁由外层持有，
        同一会话内的冷却判断与创建串行。
        """
        repository = self._knowledge_referrals
        jobs = self._jobs
        if (
            repository is None
            or jobs is None
            or not candidates
            or plan is None
            or plan_risks(plan) - {"none"}
            or conversation.mode is not ConversationMode.BOT_ACTIVE
        ):
            return set(), []
        missing_units = {
            part.gap_unit for part in reply_parts if part.status == "missing" and part.gap_unit
        }
        now = datetime.now(UTC)
        language = conversation.language
        referred: set[str] = set()
        lines: list[str] = []
        for candidate in candidates:
            unit = candidate.unit
            if unit.unit_id not in missing_units or unit.unit_id in referred:
                continue
            texts = (unit.text, candidate.canonical_question, candidate.category)
            if any(FAQ_EXCLUDED_PATTERN.search(value) for value in texts[:2]) or any(
                contains_sensitive_text(value) for value in texts
            ):
                continue
            normalized = (
                object_question_key(candidate.canonical_question)
                or object_question_key(unit.text)
            )[:300]
            label = referral_label(unit.text)
            if not normalized or not label:
                continue
            template = _REFERRAL_CREATED
            try:
                async with self._savepoint_factory():
                    referral = await repository.find_by_source(message.msgid, unit.unit_id)
                    if referral is None:
                        if await repository.suppressed(normalized, unit.property_id, now=now):
                            continue
                        recent = await repository.recent_in_conversation(
                            conversation.id, normalized, unit.property_id,
                            since=now - _REFERRAL_COOLDOWN,
                        )
                        if recent is not None:
                            # 冷却期内不新建、不发卡片；仍待处理时告诉客人已在核实，
                            # 已整理或已结束时回现行未确认。
                            if recent.status not in {
                                KnowledgeReferralStatus.PENDING,
                                KnowledgeReferralStatus.DRAFTING,
                            }:
                                continue
                            referred.add(unit.unit_id)
                            lines.append(_REFERRAL_WAITING[language].format(label=label))
                            continue
                        referral = await repository.create(
                            conversation_id=conversation.id,
                            source_message_id=message.msgid,
                            unit_id=unit.unit_id,
                            plan_item_id=unit.item_id,
                            question=sanitize_referral_text(unit.text),
                            canonical_question=candidate.canonical_question,
                            normalized_question=normalized,
                            category=candidate.category,
                            property_id=unit.property_id,
                            status=KnowledgeReferralStatus.PENDING,
                        )
                    # 卡片载荷只有用途、编号与收件人；worker 发送时按编号读记录组卡（V6-R1）。
                    await jobs.enqueue(
                        HANDOFF_CARD_JOB_TYPE,
                        {
                            "purpose": REFERRAL_PURPOSE,
                            "referral_id": referral.id,
                            "agent_id": self._agent_id,
                            "employee_userids": list(self._duty_employee_userids),
                            "task_id": referral_task_id(referral.id),
                        },
                        dedupe_key=f"referral-card:{referral.id}",
                    )
            except Exception as error:
                logger.warning(
                    "知识缺口转交失败，回现行未确认：error_type=%s", type(error).__name__
                )
                continue
            referred.add(unit.unit_id)
            lines.append(template[language].format(label=label))
            if referral.id not in self.created_referral_ids:
                self.created_referral_ids.append(referral.id)
        return referred, lines

    @staticmethod
    def _is_facility_issue(
        question: str,
        decision: AssistantDecision | None,
    ) -> bool:
        """判断本轮是否走民宿设施或住宿环境问题流程。"""
        if facility_fault_exclusion(question) is not None:
            return False
        if decision is None:
            return has_facility_fault_signal(question)
        issue = decision.facility_issue
        if issue is not None:
            # 结构化归属负责开放语义；私人物品与外部场所不建民宿维修任务。
            return issue.scope not in {"private", "external"}
        # 模型字段缺失时，明确的本地故障信号仍进入流程并使用确定性兜底。
        return has_facility_fault_signal(question)

    async def _discard_stale_final(
        self,
        conversation: Conversation,
        message: IncomingMessage,
    ) -> bool:
        """模型完成后锁定会话并复查活动，锁由外层事务保持到提交。

        等待模型期间来源若已被测试数据清空，同样丢弃本轮：不登记转交、卡片、任务、客诉派生
        或客人出站（修复 Spec 2026-10-08 fix2 §2.6(2)，V9-R1）。判据读数据库当前列值。
        等待期间管家接入原生人工会话也丢弃（原生接管复核，Spec §2.4(1)）：只看新消息会漏掉
        不写员工消息的接入。
        """
        await self._conversations.lock_activity(conversation.id)
        if await self._messages.source_cleared(message.msgid):
            return True
        if await self._in_native_session(conversation):
            return True
        return await self._messages.has_newer_conversation_activity(
            conversation.id,
            message.msgid,
        )

    async def _notify_withdrawn(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        resolution: TaskResolution,
    ) -> None:
        """客人撤回服务时通知管家（D11）；不自动取消已有任务，通知失败不影响客人回复。"""
        if not resolution.withdrawn:
            return
        try:
            async with self._savepoint_factory():
                await self._notify_employee(
                    conversation,
                    message,
                    "客人撤回申请：" + "、".join(resolution.withdrawn) + "（未自动取消已有任务）",
                )
        except Exception as error:
            logger.warning("撤回通知入队失败：error_type=%s", type(error).__name__)

    async def _record_task_suggestion(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        decision: AssistantDecision,
        *,
        plan_outcome: PlanOutcome | None = None,
    ) -> str:
        """先幂等登记请求，隔离失败事务；仅从实际结果生成客人收尾。

        是否登记只由统一任务写入口 `resolve_task_request` 决定（Spec §2.5）：词面信号与
        模型建议都不能单独授权。规划失败而词面命中时只回确认话术、不通知管家（D13）。
        """
        decision.action_result = GuestActionResult()
        if decision.facility_issue and decision.facility_issue.scope in {"private", "external"}:
            return ""
        english = conversation.language is Language.EN
        resolution = resolve_task_request(plan_outcome, message.content)
        await self._notify_withdrawn(conversation, message, resolution)
        if not resolution.register:
            if resolution.ask_confirm:
                return TASK_CONFIRM_REPLY_EN if english else TASK_CONFIRM_REPLY_ZH
            return ""
        suggestion = decision.task_suggestion
        if suggestion is None:
            suggestion = TaskSuggestion(
                task_type=BusinessTaskType.SPECIAL_SERVICE,
                description=message.content[:500],
            )
        # ponytail: 一条来源消息只有一个任务键；多事项合并，需独立分派时再拆任务模型。
        task_type = resolution.task_type or suggestion.task_type
        description = TaskSuggestion.redact_sensitive_description(message.content)[:500]
        failure = (
            "Your request could not be registered. Please contact the host directly."
            if english
            else "您的请求暂时未能登记，请直接联系管家确认。"
        )
        if self._business_tasks is None or conversation.customer_id is None:
            return failure
        # 房间和日期不能由模型猜测；未确认的请求保持待确认状态。
        confirmed = {}
        if isinstance(self._conversations, StayConfirmationPort):
            confirmed = (
                await self._conversations.get_confirmed_stay(
                    conversation.id,
                    today=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
                )
                or {}
            )
        property_id = (
            confirmed.get("property_id") if confirmed.get("status") == "confirmed" else None
        )
        try:
            async with self._savepoint_factory():
                task = await self._business_tasks.record_ai_suggestion(
                    customer_id=conversation.customer_id,
                    source_message_id=message.msgid,
                    task_type=task_type,
                    description=description,
                    property_id=property_id,
                    service_date=None,
                )
        except Exception as error:
            logger.warning("请求登记失败：error_type=%s", type(error).__name__)
            return failure
        self._notification_task_id = task.id
        decision.action_result = GuestActionResult(task_id=task.id, registered=True)
        try:
            async with self._savepoint_factory():
                await self._notify_employee(
                    conversation,
                    message,
                    f"新任务待确认：ID {task.id}，类型 {task.task_type.value}",
                    # 客人回复要写明登记和通知结果，只能在通知入队后发出。
                    replied=_REPLYING_NOTICE,
                )
        except Exception as error:
            logger.warning("请求通知入队失败：error_type=%s", type(error).__name__)
            return (
                "Your request is registered, but the staff notification failed. "
                "Please contact the host."
                if english
                else "您的请求已登记，但管家通知未成功，请直接联系管家。"
            )
        decision.action_result.notification_queued = True
        return TASK_REGISTERED_REPLY_EN if english else TASK_REGISTERED_REPLY_ZH

    async def _track_frequent_faq(
        self,
        message: IncomingMessage,
        decision: AssistantDecision,
    ) -> None:
        """隔离候选统计异常，确保客人回复和会话状态不受影响。"""
        if self._frequent_faq is None:
            return
        try:
            await self._frequent_faq.track(
                source_message_id=message.msgid,
                question=message.content,
                occurred_at=message.sent_at,
                decision=decision,
            )
        except Exception as error:
            # 不记录问题正文和外部联系人，只保留异常类型用于诊断。
            logger.warning(
                "高频 FAQ 统计失败，已保留客人回复：error_type=%s",
                type(error).__name__,
            )

    async def _earlier_guest_messages(
        self, conversation: Conversation, message: IncomingMessage
    ) -> list[str]:
        """这位客人本会话里本轮之前的全部文本消息，供追问沿用话题（Spec F3）。

        用户决定往前看所有消息；话题识别在本地完成，不发给模型、不增加 token。
        上限 200 条只防极端长会话拖慢查询，找到最近的话题就会停下。
        """
        history = await self._messages.build_context(
            conversation.id,
            limit=200,
            through_external_message_id=message.msgid,
        )
        guest = [item["content"] for item in history if item.get("role") == "user"]
        return guest[:-1]

    @staticmethod
    def _resolve_stay_from_order(
        model_context: CustomerModelContext | None,
        confirmed: dict[str, Any] | None,
    ) -> dict[str, object] | None:
        """没有客人确认的住宿时，按名下唯一一张当前有效订单识别本次住宿（Spec F1）。

        订单只会经管理员合并客户后挂到微信客人名下（`merge_locked` 要求管理员），
        关联由员工确认过，所以可以直接使用；名下有多张当前订单时不猜，仍请客人确认。
        `active_orders` 已按 `is_current_stay` 过滤掉取消、退房和过期订单。
        """
        if confirmed is not None or model_context is None:
            return None
        if len(model_context.active_orders) != 1:
            return None
        order = model_context.active_orders[0]
        if order.get("property_id") is None or order.get("order_id") is None:
            return None
        return {
            "source": "order",
            "order_id": order["order_id"],
            "property_id": order["property_id"],
            "property_title": order.get("property_title"),
            "check_in_date": order.get("check_in_date"),
            "check_out_date": order.get("check_out_date"),
        }

    async def _stay_welcome_text(
        self,
        conversation: Conversation,
        stay: dict[str, Any] | None,
        *,
        answered_parts: Sequence[ReplyPart] = (),
    ) -> str:
        """识别出房间后，每张订单第一次回复时附上欢迎入住消息（Spec D2）。

        内容：房名、入住与退房日期，以及房源卡片里的房型、地址楼层、停车等信息。
        本轮回答已经用审核知识讲了某个话题时，卡片里同话题那一行不再写，免得同一条
        消息里说两遍（2026-09-29：问停车时停车信息在欢迎和回答里各出现一次）。
        已发过、没有订单编号或仓储不支持时返回空。门锁密码不在房源卡片里。
        """
        if not stay or not isinstance(self._audit_events, StayWelcomePort):
            return ""
        order_id = stay.get("order_id")
        property_id = stay.get("property_id")
        if not isinstance(order_id, int) or not isinstance(property_id, int):
            return ""
        if await self._audit_events.stay_welcome_sent(conversation.id, order_id):
            return ""
        card = await self._audit_events.get_property_card(property_id)
        english = conversation.language is Language.EN
        title = (card.title if card else None) or stay.get("property_title") or ""
        dates = ""
        start, end = stay.get("check_in_date"), stay.get("check_out_date")
        if start and end:
            dates = (f"Your stay: check in {start}, check out {end}." if english
                     else f"本次住宿：{_guest_date_zh(start)}入住，{_guest_date_zh(end)}退房。")
        lines = [f"Welcome to {title}!" if english else f"欢迎入住{title}！"]
        if dates:
            lines.append(dates)
        snippet = property_card_snippet(card, conversation.language) if card else None
        if snippet is not None:
            answered = [
                topic
                for part in answered_parts
                if part.status == "grounded"
                and any(evidence.source_kind == "knowledge" for evidence in part.evidence)
                for topic in detect_property_topics(part.question)
            ]
            # 卡片第一行是房名，欢迎语已经写过。只按「停车：」这类行首标签比对话题，
            # 不看正文，地址行顺带提到停车场不会被误删。
            lines.extend(
                line
                for line in snippet.answer.split("\n")[1:]
                if not any(
                    topic.aliases.search(normalize_text(line.split("：", 1)[0]))
                    for topic in answered
                )
            )
        return "\n".join(lines)

    async def _record_stay_welcome(
        self, conversation: Conversation, stay: dict[str, Any]
    ) -> None:
        """欢迎消息随回复入队后记一笔，保证同一张订单只发一次。"""
        order_id = stay.get("order_id")
        if isinstance(order_id, int) and isinstance(self._audit_events, StayWelcomePort):
            await self._audit_events.record_stay_welcome(
                conversation_id=conversation.id,
                customer_id=conversation.customer_id,
                order_id=order_id,
            )

    async def _reply_images(
        self,
        decision: AssistantDecision,
        welcome_stay: dict[str, Any] | None,
    ) -> list[str]:
        """挑出本轮要随文字发的图：欢迎图片在前，知识配图在后（Spec G2、G3）。

        只认作为固定回答发出的审核知识（grounded 分项里的知识证据），模型自由作答
        不附图，保证图和文字对得上。房源卡片的来源编号是负数，不附图。
        """
        if not isinstance(self._audit_events, ReplyImagePort):
            return []
        images: list[str] = []
        property_id = (welcome_stay or {}).get("property_id")
        if isinstance(property_id, int):
            welcome_image = await self._audit_events.welcome_image_file_id(property_id)
            if welcome_image:
                images.append(welcome_image)
        entry_ids = [
            int(evidence.source_id)
            for part in decision.reply_parts
            if part.status == "grounded"
            for evidence in part.evidence
            if evidence.source_kind == "knowledge" and evidence.source_id.isdecimal()
        ]
        if entry_ids:
            images.extend(await self._audit_events.knowledge_image_file_ids(entry_ids))
        return list(dict.fromkeys(images))

    async def _activate_human(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        reason: str,
        *,
        audit_reason: str | None = None,
    ) -> None:
        """切换人工模式并发送内部原因摘要。"""
        await self._switch_to_human(
            conversation,
            audit_reason or reason,
        )
        await self._notify_employee(conversation, message, reason)

    async def _in_native_session(self, conversation: Conversation) -> bool:
        """管家已接入企业微信原生人工会话时返回真：机器人不再回复，也不调用模型。

        这时平台拒绝机器人发消息（95018），客人消息管家在企业微信里实时看得到；
        接入前排队的回复在发送出口另有同一判据拦截。
        """
        if conversation.mode is not ConversationMode.HUMAN_ACTIVE:
            return False
        checker = getattr(self._audit_events, "native_session_active", None)
        return bool(checker is not None and await checker(conversation.id))

    async def _protected_reason(self, conversation: Conversation) -> str:
        """只在当前人工周期保留巡检豁免，员工交还后重新开始。"""
        if conversation.mode is ConversationMode.HUMAN_ACTIVE and self._audit_events:
            reason = await self._audit_events.latest_handoff_reason(conversation.id) or ""
            if reason.startswith(("emergency:", "complaint:")) or reason in {
                "refund", "complaint", "agitated",
            }:
                return reason
        return ""

    async def _switch_to_human(
        self,
        conversation: Conversation,
        reason: str,
    ) -> None:
        """保存人工模式，并记录不含聊天正文的接管审计。"""
        protected = await self._protected_reason(conversation)
        # 后续媒体或催促仍发员工卡，但不能覆盖紧急类别或解除客诉保护。
        if protected and not reason.startswith("emergency:"):
            reason = protected
        conversation.mode = ConversationMode.HUMAN_ACTIVE
        await self._conversations.save(conversation)
        if self._audit_events is not None:
            await self._audit_events.record_handoff(
                conversation_id=conversation.id,
                customer_id=conversation.customer_id,
                reason=reason,
            )

    @staticmethod
    def _detect_language(text: str, fallback: Language) -> Language:
        """无持久化测试替身仅判断有效文本；生产由消息历史控制切换。"""
        return substantive_language(text) or fallback

    async def _send_combined_safety_reply(
        self,
        conversation: Conversation,
        safety_prefix: str,
        acknowledgement: str,
        *,
        message_type: str,
    ) -> GuestReplyReceipt:
        """可能危险避险正文与确认语组合成一次客人回复（规划误判 Spec §8.5 C8-2）。

        确认语按原有高危策略处理（与单独发送时一致），本地固定的避险前缀不经过它，保留追问；
        一次调用发送，超长时沿用分段接力，不会出现确认语越过安全正文先发出。显式过时豁免，
        来源清空与原生接管仍由出站层优先拦截。
        """
        prepared = prepare_guest_reply(
            acknowledgement,
            language=conversation.language,
            requires_human=True,
            high_risk=True,
        )
        return await self._send_prepared_guest_reply(
            conversation,
            f"{safety_prefix}\n\n{prepared}",
            message_type=message_type,
            stale_exempt=True,
        )

    async def _send_guest_reply(
        self,
        conversation: Conversation,
        content: str,
        *,
        message_type: str = "text",
        requires_human: bool = False,
        question: str = "",
        high_risk: bool = False,
    ) -> GuestReplyReceipt:
        """经过统一风格与安全策略后发送，并返回真实客人可见正文。"""
        content = prepare_guest_reply(
            content,
            language=conversation.language,
            requires_human=requires_human,
            question=question,
            high_risk=high_risk,
        )
        return await self._send_prepared_guest_reply(
            conversation,
            content,
            message_type=message_type,
            # 以高风险口径发出的正是紧急安全提示、客诉首响和转人工确认：客人连发
            # 「燃气味好重」「我们现在该怎么办」时，第一条的撤离提示曾因排队期间来了
            # 第二条而被整条跳过。普通问答仍按过时处理，新消息会重新生成答案。
            stale_exempt=high_risk,
        )

    async def _send_prepared_guest_reply(
        self,
        conversation: Conversation,
        content: str,
        *,
        message_type: str = "text",
        stale_exempt: bool = False,
        images: list[str] | None = None,
    ) -> GuestReplyReceipt:
        """发送已经过统一客人侧策略处理的文本，并记录真实消息编号。

        超过企业微信单条上限的回复拆成多条：生产 outbox 链式入队，保证逐段有序；
        直接发送的发送器按顺序逐条发出。带配图时文字发完再逐张发图，只有生产
        outbox 支持；其他发送器只发文字。
        """
        self._last_guest_reply = content
        parts = split_guest_reply(content, conversation.language)
        if images and isinstance(self._wecom, ImageChainSenderPort):
            allowed = images[: max(0, MAX_REPLY_MESSAGES - len(parts))]
            if len(allowed) < len(images):
                # 超出条数上限只少发图，不报错（Spec D1）。
                logger.info(
                    "回复配图超出条数上限：text_parts=%s images=%s dropped=%s",
                    len(parts),
                    len(images),
                    len(images) - len(allowed),
                )
            if allowed:
                first_id = await self._wecom.send_text_with_images(
                    conversation.open_kfid,
                    conversation.external_userid,
                    parts,
                    allowed,
                    message_type=message_type,
                    stale_exempt=stale_exempt,
                )
                full_content = content if len(parts) == 1 else "\n\n".join(parts)
                return GuestReplyReceipt(content=full_content, message_id=first_id)
        if len(parts) > 1:
            return await self._send_guest_reply_parts(
                conversation,
                parts,
                message_type=message_type,
                stale_exempt=stale_exempt,
            )
        message_id = await self._wecom.send_text(
            conversation.open_kfid,
            conversation.external_userid,
            content,
            message_type=message_type,
            stale_exempt=stale_exempt,
        )
        if message_id is None or message_id.startswith("outbox:"):
            return GuestReplyReceipt(content=content, message_id=message_id)
        if message_type == "text":
            await self._messages.record_bot(conversation.id, message_id, content)
        else:
            await self._messages.record_bot(
                conversation.id,
                message_id,
                content,
                message_type=message_type,
            )
        return GuestReplyReceipt(content=content, message_id=message_id)

    async def _send_guest_reply_parts(
        self,
        conversation: Conversation,
        parts: list[str],
        *,
        message_type: str,
        stale_exempt: bool = False,
    ) -> GuestReplyReceipt:
        """按顺序发出多段回复，回执记录第一段的编号与完整正文。"""
        full_content = "\n\n".join(parts)
        if isinstance(self._wecom, ChainedGuestSenderPort):
            first_id = await self._wecom.send_text_chain(
                conversation.open_kfid,
                conversation.external_userid,
                parts,
                message_type=message_type,
                stale_exempt=stale_exempt,
            )
            return GuestReplyReceipt(content=full_content, message_id=first_id)
        first_id = None
        for part in parts:
            message_id = await self._wecom.send_text(
                conversation.open_kfid,
                conversation.external_userid,
                part,
                message_type=message_type,
                stale_exempt=stale_exempt,
            )
            if first_id is None:
                first_id = message_id
            if message_id is None or message_id.startswith("outbox:"):
                continue
            await self._messages.record_bot(
                conversation.id,
                message_id,
                part,
                message_type=message_type,
            )
        return GuestReplyReceipt(content=full_content, message_id=first_id)

    @staticmethod
    def _possible_danger_text(language: Language) -> str:
        """可能危险时的固定避险正文（含追问），只由本地代码提供。"""
        return (
            "Please avoid the suspected hazard for now. What is happening at the moment?"
            if language is Language.EN
            else "请先避开可能有危险的位置。现在具体是什么情况？"
        )

    async def _answer_possible_danger(
        self, conversation: Conversation, message: IncomingMessage,
    ) -> None:
        """不明确的安全情况先提醒和通知；不发撤离模板，不自动接管。"""
        reply = self._possible_danger_text(conversation.language)
        await self._send_prepared_guest_reply(conversation, reply, stale_exempt=True)
        await self._notify_employee(conversation, message, "可能的安全情况")

    async def _escalate_emergency(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        emergency: EmergencyClassification,
    ) -> None:
        """发送固定安全提示、切人工并通知值班员工。"""
        reply = self._emergency.safety_reply(emergency, conversation.language)
        await self._send_guest_reply(
            conversation,
            reply,
            requires_human=True,
            high_risk=True,
        )
        await self._activate_human(
            conversation,
            message,
            f"紧急事件：{emergency.category}",
            audit_reason=f"emergency:{emergency.category}",
        )

    @staticmethod
    def _regular_handoff_text(language: Language) -> str:
        """普通接管（媒体、主动要人工）的固定确认语；调试台离线镜像引用同一份文字。"""
        return "Thanks for letting us know." if language is Language.EN else "我已收到您的诉求。"

    async def _escalate_regular(self, conversation: Conversation, message: IncomingMessage) -> None:
        """对媒体、投诉和客人主动要求人工等情况执行普通接管。"""
        await self._send_guest_reply(
            conversation,
            self._regular_handoff_text(conversation.language),
            requires_human=True,
            high_risk=True,
        )
        await self._activate_human(
            conversation,
            message,
            "普通人工接管",
            audit_reason="manual_request_or_media",
        )

    async def _escalate_tourism_failure(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        error: TourismSearchError,
    ) -> None:
        """明确告知公开查询失败，不创建人工任务或后续补发承诺。"""
        reply = (
            "Sorry, I couldn’t finish the live search just now."
            if conversation.language is Language.EN
            else "抱歉，实时信息刚才没能查完整。"
        )
        await self._send_guest_reply(
            conversation,
            reply,
            requires_human=False,
        )

    async def _escalate_assistant_failure(
        self,
        conversation: Conversation,
        message: IncomingMessage,
    ) -> None:
        """告知普通模型暂不可用，再切人工并通知值班员工。"""
        reply = (
            "Sorry, I couldn’t finish checking this just now."
            if conversation.language is Language.EN
            else "抱歉，刚才查询没有顺利完成。"
        )
        await self._send_guest_reply(
            conversation,
            reply,
            requires_human=True,
        )
        await self._activate_human(
            conversation,
            message,
            "模型服务暂时不可用",
            audit_reason="assistant_unavailable",
        )

    async def _load_notification_names(self, conversation: Conversation) -> None:
        """在任务及订单写锁之前读取外部展示名称，本轮通知直接复用。"""
        if self._notification_names is not None:
            return
        self._notification_names = await load_notification_names(
            conversation, self._identity_resolver
        )

    async def _notify_employee(
        self,
        conversation: Conversation,
        message: IncomingMessage,
        reason: str,
        *,
        replied: str | None = None,
    ) -> None:
        """向值班员工发送不包含接口密钥的会话摘要。

        `replied` 为空时写本轮实际发给客人的正文；回复必须等通知结果才能发出时，
        由调用方传 `_REPLYING_NOTICE`，不能写成「尚未回复客人」误导员工。
        """
        if self._notification_names is None:
            await self._load_notification_names(conversation)
        # 员工端优先看到 CRM 备注；没有任何备注时再显示企业微信客人名称。
        customer_service_name, display_identity = await resolve_notification_identity(
            conversation,
            identity_resolver=None,
            customer_notification=self._customer_notification,
            names=self._notification_names,
        )
        reason_label = (
            self._employee_notification_label(
                reason,
                fallback="新任务待确认",
                max_bytes=300,
            )
            or "新任务待确认"
        )
        reason_label = describe_handoff_reason(reason_label)
        # 「YuMi 接管」读起来像机器人接手了，实际是请员工接手（2026-09-29 用户审查）。
        reason_label = re.sub(r"^YuMi 接管[:：]\s*", "需要人工跟进：", reason_label)
        reason_label = reason_label.replace("普通人工接管", "需要人工跟进：客人要求人工")
        brief = HandoverBrief()
        if conversation.customer_id is not None and isinstance(
            self._customer_context, HandoverBriefPort
        ):
            brief = await self._customer_context.handover_brief(conversation.customer_id)
        stay: dict[str, Any] | None = None
        if isinstance(self._conversations, StayConfirmationPort):
            stay = await self._conversations.get_confirmed_stay(
                conversation.id, today=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
                lock=False,
            )
        # 没有客人确认的住宿时用名下唯一当前订单；此前只认确认过的，备注写着订单
        # 下一行却是「房间与入住日期：尚未确认」，前后矛盾。两者都没有就不写这一行。
        stay = stay or brief.stay
        location = ""
        if stay:
            room_name = stay.get("room_number") or stay.get("property_title") or "待核实"
            location = (f"{room_name} · {_guest_date_zh(stay.get('check_in_date'))}入住，"
                        f"{_guest_date_zh(stay.get('check_out_date'))}退房")
        footer = (
            f"{IDLE_RELEASE_MINUTES} 分钟内会话里没有管家回复，将交还机器人继续接待。"
            if conversation.mode is ConversationMode.HUMAN_ACTIVE
            and not await self._protected_reason(conversation)
            else ""
        )
        base = self._approval_base_url.rstrip("/")
        # 没有任务时直接进客户的对话记录页签并滚到最新消息，员工接手前能先看完上下文。
        link = (f"{base}/employee/tasks/{self._notification_task_id}"
                if self._notification_task_id else
                f"{base}/employee/customers/{conversation.customer_id}?tab=chat#chat-latest")
        if isinstance(self._wecom, HandoffCardPort):
            # 2026-09-29 用户决定：转人工由管家点「接入人工」确认；卡片要让管家一眼看懂
            # 客人要什么，只说「转人工」的原话没有信息量，不再单列。
            original = " ".join(message.content.split())
            if not self._handoff_pattern.sub("", original).strip(" ，。,.!！?？~～"):
                original = ""
            await self._wecom.send_handoff_card(
                agent_id=self._agent_id, employee_userids=self._duty_employee_userids,
                customer_id=conversation.customer_id,
                card=HandoffCard(
                    conversation_id=conversation.id, reason=reason_label,
                    guest=display_identity, link=link,
                    link_label="查看任务" if self._notification_task_id else "看对话记录",
                    room=location, original=original,
                    replied=self._last_guest_reply if replied is None else replied,
                    footer=(
                        f"{IDLE_RELEASE_MINUTES} 分钟内没有管家接入，将交还机器人继续接待。"
                        if footer else ""
                    ),
                ),
            )
            return
        content = format_employee_notification(
            reason=reason_label, account=customer_service_name, guest=display_identity,
            room=location, link=link, original=" ".join(message.content.split()),
            replied=self._last_guest_reply if replied is None else replied,
            handover=brief.handover, preferences=brief.preferences, footer=footer,
        )
        send = (
            self._wecom.send_internal_markdown
            if isinstance(self._wecom, MarkdownNotifierPort)
            else self._wecom.send_internal_text
        )
        await send(
            agent_id=self._agent_id, employee_userids=self._duty_employee_userids,
            content=content,
        )
