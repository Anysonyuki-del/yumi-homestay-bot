"""提供不会触发生产写操作的管理员 AI 调试预览。

调试台只做单轮只读预览：服务端按固定枚举组装模拟客户态，问题入模前做调试专属
脱敏，模型回复先净化再拆气泡，诊断信息只经白名单投影后才交给模板。任何原始草稿、
自由文本、外部来源编号或提示词片段都不得进入 `DebugPreviewResult`。
"""

import asyncio
import functools
import hashlib
import logging
import re
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol

from homestay_bot.domain.enums import BusinessTaskStatus, BusinessTaskType, Language
from homestay_bot.integrations.deepseek_client import (
    _LIVE_RESULTS_RULE_EN,
    _LIVE_RESULTS_RULE_ZH,
    _STABLE_RECOMMENDATION_RULE,
    AssistantRequestContext,
    AssistantToolTrace,
    _main_system_prompt,
)
from homestay_bot.services.context_retention import CustomerModelContext
from homestay_bot.services.final_reply import (
    FinalReply,
    compose_final_reply,
    compose_pre_model_reply,
)
from homestay_bot.services.guest_reply_policy import (
    _INTERNAL_TERM,
    contains_sensitive_guest_text,
    redact_sensitive_guest_text,
    split_guest_reply,
)
from homestay_bot.services.sensitive_text import _REDACTION_RULES
from homestay_bot.services.stay_date_range import validate_stay_date_range
from homestay_bot.services.turn_plan import (
    PLAN_KINDS,
    PLANNER_PROMPT_ZH,
    PlanOutcome,
    failed_plan,
)

logger = logging.getLogger(__name__)

DEBUG_TOOL_NAMES = (
    "list_properties",
    "search_availability",
    "search_reference_price",
    "tourism_search",
)

# 调试意图只认业务已有分类；即使满足 ASCII 机器码形状，非白名单值也统一降级。
DEBUG_INTENT_CODES: frozenset[str] = frozenset(
    {
        "availability_query", "availability", "price", "price_query", "booking",
        "booking_confirmed", "booking_inquiry", "booking_request", "order", "payment",
        "cancellation", "faq", "property_information", "property_facility", "checkin",
        "parking", "room_service", "service", "service_request", "service_only",
        "maintenance", "facility_fault", "facility_issue", "stay_environment_issue",
        "early_check_in", "late_check_out", "tourism", "external_info", "refund",
        "complaint", "complaint_only", "emergency", "handoff", "internal_system",
        "chitchat", "unrelated", "unclear", "unknown", "unavailable",
    }
)

# 阶段名来自 deepseek_client 的 `_record_stage`；工具阶段只接受白名单工具。
DEBUG_STAGE_NAMES: frozenset[str] = frozenset(
    {"plan", "knowledge", "faq_context", "tourism_search", "main_call", "refine"}
)
MAX_STAGE_TIMINGS = 32
_MAX_EVIDENCE_REFS = 64
_BIGINT_MAX = 2**63 - 1

DEBUG_REDACTED_SEGMENT_PLACEHOLDER = "[受保护内容已隐藏]"
_NAME_PLACEHOLDER = "[姓名已隐藏]"


class DebugCustomerMode(StrEnum):
    """调试台可模拟的客户态；上下文只由服务端按枚举组装，不接受浏览器任意结构。"""

    BLANK = "blank"
    IN_HOUSE = "in_house"
    IN_HOUSE_REPAIR = "in_house_repair"


CUSTOMER_MODE_LABELS: dict[DebugCustomerMode, str] = {
    DebugCustomerMode.BLANK: "空白新客",
    DebugCustomerMode.IN_HOUSE: "模拟在住",
    DebugCustomerMode.IN_HOUSE_REPAIR: "模拟在住且报修中",
}

_HAZARD_LABELS = {
    "fire": "火灾",
    "gas": "燃气",
    "electric": "触电",
    "medical": "医疗",
    "violence": "暴力",
}
HANDOFF_REASON_LABELS: dict[str, str] = {
    "price": "价格或议价",
    "refund": "退款",
    "complaint": "投诉",
    "early_check_in": "提前入住",
    "agitated": "客人情绪激动",
    "manual_request_or_media": "客人要求人工",
    **{f"emergency:{code}": f"紧急事件：{label}" for code, label in _HAZARD_LABELS.items()},
}
_HANDOFF_FALLBACK = "需人工接管（已归类）"
STAFF_CONFIRMATION_REASON_LABELS: dict[str, str] = {
    "low_confidence_transaction": "交易类回答置信度不足",
    "unverified_price_claim": "价格说法未经核实",
    "availability_result_confirmation": "房态结果需人工确认",
}
_STAFF_CONFIRMATION_FALLBACK = "需人工确认（已归类）"
PLAN_KIND_LABELS: dict[str, str] = {
    "static_fact": "本店事实咨询",
    "stay_query": "房态房价查询",
    "catalog_query": "房型推荐",
    "booking_request": "订房申请",
    "service_request": "服务申请",
    "lost_item_report": "物品报失",
    "facility_fault": "设施故障",
    "request_withdraw": "撤回申请",
    "history_mention": "历史提及",
    "external_info": "店外信息",
    "chitchat": "寒暄",
    "unrelated": "无关问题",
    "unclear": "无法判断",
}
PLAN_RISK_LABELS: dict[str, str] = {
    "none": "无风险",
    "possible_hazard": "可能有危险",
    "complaint": "投诉",
    **{f"current_hazard:{code}": f"现实危险：{label}" for code, label in _HAZARD_LABELS.items()},
}
PLAN_FAILURE_REASON_LABELS: dict[str, str] = {
    "invalid_json": "规划输出不是合法 JSON",
    "schema": "规划输出结构不符",
    "all_quotes_invalid": "规划摘录全部未通过核验",
    "timeout": "规划超时",
    "call_failed": "规划调用失败",
}
_PLAN_FAILURE_FALLBACK = "规划未完成"
GAP_REASON_LABELS: dict[str, str] = {
    "knowledge_missing": "资料缺失",
    "conflict": "资料冲突",
    "period_veto": "期间否决",
    "scope_unbound": "范围未绑定",
    "date_clarification": "日期待澄清",
    "tool_uncovered": "工具未覆盖",
    "tool_failed": "工具失败",
    "budget": "预算跳过",
    "needs_review": "需人工复核",
}
EVIDENCE_SOURCE_KIND_LABELS: dict[str, str] = {
    "knowledge": "审核知识",
    "availability": "房态查询",
    "reference_price": "参考价查询",
    "property": "房源资料",
    "public": "公开来源",
    "task": "任务登记",
}
TASK_TYPE_LABELS: dict[BusinessTaskType, str] = {
    BusinessTaskType.CLEANING: "保洁",
    BusinessTaskType.MAINTENANCE: "维修",
    BusinessTaskType.SUPPLIES: "补充用品",
    BusinessTaskType.SPECIAL_SERVICE: "特殊服务",
    BusinessTaskType.EARLY_CHECK_IN: "提前入住",
    BusinessTaskType.LATE_CHECK_OUT: "延迟退房",
    BusinessTaskType.MANUAL_CONTACT: "人工联系",
}
_FACILITY_SCOPE_LABELS: dict[str, str] = {
    "homestay_facility": "民宿设施",
    "private": "客人私人物品",
    "external": "外部场所",
    "uncertain": "归属待确认",
}
_STAGE_LABELS: dict[str, str] = {
    "plan": "意图规划",
    "knowledge": "知识检索",
    "faq_context": "FAQ 候选目录",
    "tourism_search": "联网旅游查询",
    "main_call": "主模型调用",
    "refine": "回复精简",
}
_TOOL_LABELS: dict[str, str] = {
    "list_properties": "房源列表",
    "search_availability": "房态查询",
    "search_reference_price": "参考价查询",
    "tourism_search": "旅游查询",
}


def normalize_debug_intent(value: object) -> str:
    """只允许业务已有意图码进入页面与审计，其余一律降级为 unknown。"""
    if not isinstance(value, str):
        return "unknown"
    normalized = value.strip()
    return normalized if normalized in DEBUG_INTENT_CODES else "unknown"


def normalize_debug_tool_names(values: object) -> list[str]:
    """按固定白名单顺序去重工具名，未知名称一律丢弃。"""
    if not isinstance(values, (list, tuple, set, frozenset)):
        return []
    provided = {item for item in values if isinstance(item, str)}
    return [name for name in DEBUG_TOOL_NAMES if name in provided]


class DebugPreviewInputError(ValueError):
    """表示调试输入不满足安全边界。"""


class DebugPreviewRateLimitError(RuntimeError):
    """表示管理员调试调用超过固定窗口限额。"""


@dataclass(frozen=True, slots=True)
class DebugProperty:
    """后台调试允许使用的房源安全投影。"""

    id: int
    title: str


@dataclass(frozen=True, slots=True)
class DebugPreviewCommand:
    """保存一次模拟客人问题及后台独立选择。"""

    actor_employee_id: int
    admin_id: int
    question: str
    language: Language = Language.ZH
    property_id: int | None = None
    check_in_date: date | None = None
    check_out_date: date | None = None
    customer_mode: DebugCustomerMode = DebugCustomerMode.BLANK


@dataclass(frozen=True, slots=True)
class DebugStageTiming:
    """一个白名单阶段的结束耗时；结束计时不代表该阶段成功。"""

    name: str
    label: str
    duration_ms: int
    share_pct: int


@dataclass(frozen=True, slots=True)
class DebugPlanItemSummary:
    """规划事项的安全投影：不含摘录、问题、对象或未绑定启用房源的房号。"""

    item_id: int
    kind: str
    kind_label: str
    risk: str
    risk_label: str
    valid: bool
    target_room: str | None
    check_in_date: date | None
    check_out_date: date | None
    withdraws: int | None


@dataclass(frozen=True, slots=True)
class DebugPlanSummary:
    """规划结果摘要；none 表示本轮没有规划。"""

    status: Literal["ok", "failed", "none"]
    failure_label: str | None
    items: tuple[DebugPlanItemSummary, ...]


@dataclass(frozen=True, slots=True)
class DebugGapSummary:
    """缺口单元的安全投影：不含原文片段。"""

    unit_id: str
    item_id: int
    reason: str
    reason_label: str
    property_id: int | None


@dataclass(frozen=True, slots=True)
class DebugEvidenceRef:
    """已采信来源的安全投影；`source_ref` 由服务端按来源语义生成，不透传原始编号。"""

    source_kind: str
    source_kind_label: str
    source_ref: str
    property_id: int | None
    target_date: date | None
    target_end_date: date | None


@dataclass(frozen=True, slots=True)
class DebugPreviewResult:
    """返回管理员可见的白名单调试结果，绝不携带模型草稿或自由文本。"""

    reply_text: str
    guest_messages: tuple[str, ...]
    simulated_action: str | None
    intent: str
    confidence: float
    knowledge_gap: bool
    tool_trace: tuple[AssistantToolTrace, ...]
    selected_property_id: int | None
    selected_property_title: str | None
    # 模拟住宿日期：服务端校验或补齐后的日期，区别于工具轨迹里的实查日期。
    check_in_date: date | None
    check_out_date: date | None
    staff_confirmation_required: bool
    faq_candidate: bool
    faq_candidate_id: int | None
    revision: int
    echoed_question: str = ""
    input_redacted: bool = False
    customer_mode: DebugCustomerMode = DebugCustomerMode.BLANK
    customer_mode_label: str = CUSTOMER_MODE_LABELS[DebugCustomerMode.BLANK]
    staff_confirmation_label: str | None = None
    handoff_required: bool = False
    handoff_label: str | None = None
    facility_scope_label: str | None = None
    task_suggestion_type_label: str | None = None
    stage_timings: tuple[DebugStageTiming, ...] = ()
    total_stage_ms: int = 0
    plan_summary: DebugPlanSummary = DebugPlanSummary(status="none", failure_label=None, items=())
    gap_summaries: tuple[DebugGapSummary, ...] = ()
    evidence_refs: tuple[DebugEvidenceRef, ...] = ()
    # 页面展示的意图：优先取已核验计划的事项类别（生产路由与登记的依据），模型自由填写的
    # `intent` 只在没有可用计划时兜底；`intent` 字段本身保留白名单码供审计。
    intent_label: str = "未识别"


class DebugPropertyRepositoryPort(Protocol):
    """定义房源安全投影查询。"""

    async def get_debug_property(self, property_id: int) -> DebugProperty | None:
        """按编号返回启用房源。"""

    async def list_debug_properties(self) -> tuple[DebugProperty, ...]:
        """稳定返回启用房源安全投影。"""

    async def list_debug_room_numbers(self) -> frozenset[str]:
        """返回启用房源的房号集合，只用于绑定规划里的数字房号。"""


class DebugAuditRepositoryPort(Protocol):
    """定义调试元数据审计写入。"""

    async def record_debug_preview(self, **details: object) -> None:
        """写入不含问题和回复原文的审计。"""


# ---------------------------------------------------------------------------
# 调试专属入模脱敏
# ---------------------------------------------------------------------------

# 共享凭据规则里的「入住指南整句删除」会误杀「入住指南怎么获取？」这类普通询问，
# 调试边界剔除它，其余凭据、二维码、地址、链接规则原样复用。
_DEBUG_SHARED_RULES = tuple(
    (pattern, replacement)
    for pattern, replacement in _REDACTION_RULES
    if replacement != "[入住凭证内容已过滤]"
)
_QUESTION_WORDS = r"(?:多少|是多少|什么|啥|几|怎么|怎样|如何|哪|吗|呢|么|不)"
# 共享规则只遮 ASCII 或引号值；中文值（门锁密码是春风十里）只在显式赋值符后遮盖。
_CHINESE_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?P<label>(?P<door>门锁|房门|开门)?[ \t]*(?:密码|口令)|验证码)"
    r"[ \t]*(?:是|为|[:：=])[ \t]*"
    rf"(?!{_QUESTION_WORDS})"
    r"[一-鿿A-Za-z0-9]{2,32}"
)
# 复用 sensitive_text 的手机号、长编号口径；身份证、订单号、门牌地址由
# redact_sensitive_guest_text 负责。
_DEBUG_NUMBER_RULES = (
    (re.compile(r"(?<!\d)\d{11}(?!\d)"), "[手机号已脱敏]"),
    (
        re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE),
        "[邮箱已脱敏]",
    ),
    (re.compile(r"(?<!\d)\d{12,}(?!\d)"), "[编号已脱敏]"),
)
# 掩码后残留核查：凭据关键词后带显式赋值且不是疑问词，或紧跟带数字的 ASCII 片段。
_DEBUG_AMBIGUOUS_CREDENTIAL_PATTERN = re.compile(
    r"(?:门锁密码|房门密码|开门密码|wi-?fi[ \t]*密码|无线密码|密码|口令|验证码|"
    r"入住凭证|passcode|password)"
    r"[ \t]*(?:(?:是|为|[:：=])[ \t]*(?!" + _QUESTION_WORDS + r"|[?？。，,！!]|$)\S"
    r"|(?=[A-Za-z]*\d)[A-Za-z0-9]{4,})",
    re.IGNORECASE,
)

_NAME_INTRO = r"(?:我叫(?!了|过|车|外卖|醒)|我的?名字(?:是|叫)|姓名(?:是|为|[:：])?)"
_NAME_CANDIDATE = re.compile(rf"(?P<intro>{_NAME_INTRO})[ \t]*(?P<cand>[一-鿿]*)")
_NAME_CONTINUATION_WORDS = (
    "想了解", "能不能", "有没有", "问一下", "想订", "订房", "能否", "可以", "请问", "想问",
    "想要", "想住", "打算", "准备", "预约", "预订", "咨询", "住在", "入住", "退房", "帮我",
    "麻烦", "问下", "有房", "需要", "已经", "刚才", "今天", "今晚", "明天", "明晚", "后天",
    "几点", "怎么", "多少",
)
_COMPOUND_SURNAMES = frozenset(
    {
        "欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "慕容", "令狐", "公孙", "司徒",
        "夏侯", "轩辕", "尉迟", "长孙", "宇文", "独孤", "南宫", "西门", "端木", "百里",
    }
)
_CONTINUATION_SPLIT = re.compile(
    r"^(?P<name>[一-鿿]{2,4}?)(?P<rest>(?:"
    + "|".join(_NAME_CONTINUATION_WORDS)
    + r").*)$"
)
_NAME_HARD_SEPARATORS = frozenset(" \t\r\n，。！？,!?；;：:、（）()【】[]「」\"'")
# 纯政策询问（需要填姓名吗、姓名和电话要登记吗）不是在报姓名，不触发歧义拒绝。
_NAME_RESIDUAL = re.compile(
    rf"{_NAME_INTRO}[ \t]*(?!吗|的|和|呢|么|什么|怎么|要|需要|是否|可以|必须|填|写|登记|与|及)"
    r"[一-鿿A-Za-z]"
)

# 调试脱敏与出站隐藏会产生的固定占位；残留核查前从检查副本中剥离，防止占位自身误触发。
_DEBUG_REDACTION_TOKENS = (
    _NAME_PLACEHOLDER,
    DEBUG_REDACTED_SEGMENT_PLACEHOLDER,
    "[门锁口令已过滤]",
    "[口令已过滤]",
    "[验证码已过滤]",
    "[门锁密码已过滤]",
    "[二维码已过滤]",
    "[详细地址已脱敏]",
    "[链接已过滤]",
    "[credential removed]",
    "[手机号已脱敏]",
    "[邮箱已脱敏]",
    "[编号已脱敏]",
    "[敏感信息已隐藏]",
)
_TOKEN_SPLIT = re.compile(
    "(" + "|".join(re.escape(token) for token in _DEBUG_REDACTION_TOKENS) + ")"
)
_MEANINGFUL_TEXT = re.compile(r"[一-鿿A-Za-z0-9]")
# 凭据值可能带空格或分隔（门锁密码是 1234 5678、验证码是 3 4 5 6）：赋值规则只吞第一段，
# 后续片段紧跟在凭据占位之后。剥离占位会连同凭据关键词一起丢掉锚点，所以必须在剥离前
# 核查「凭据占位 + 空白（含换行、全角空格）后的文字/数字」或「凭据占位 + 短分隔
# （空白、逗号顿号、点横线斜杠、全半角括号与冒号分号）后的数字」，命中即视为残留。
# 占位后直接紧跟汉字或字母不算续接：ASCII 值天然止于汉字（Zq7Xw9房间），误判会整段误隐藏。
_CREDENTIAL_PLACEHOLDERS = (
    "[门锁口令已过滤]",
    "[口令已过滤]",
    "[验证码已过滤]",
    "[门锁密码已过滤]",
    "[credential removed]",
)
_CREDENTIAL_CONTINUATION = re.compile(
    "(?:"
    + "|".join(re.escape(token) for token in _CREDENTIAL_PLACEHOLDERS)
    + r")(?:\s+[一-鿿A-Za-z0-9]|[\s,，、.\-_/·（）()：；:;]*\d)"
)


def _replace_chinese_credential(match: re.Match[str]) -> str:
    """中文赋值值统一替换为固定占位，门锁类与通用口令分开标注。"""
    if match["label"].startswith("验证码"):
        return "[验证码已过滤]"
    return "[门锁口令已过滤]" if match["door"] else "[口令已过滤]"


def _mask_name(match: re.Match[str]) -> str:
    """续接优先切分姓名：只遮引入语与姓名，保留后续意图；无法定界时原样留给歧义核查。"""
    cand = match["cand"]
    split = _CONTINUATION_SPLIT.match(cand)
    if split is not None:
        name = split["name"]
        if not any(word in name for word in _NAME_CONTINUATION_WORDS) and (
            len(name) in (2, 3) or (len(name) == 4 and name[:2] in _COMPOUND_SURNAMES)
        ):
            return _NAME_PLACEHOLDER + split["rest"]
    if any(word in cand for word in _NAME_CONTINUATION_WORDS):
        return match[0]
    end = match.end()
    followed_by_separator = end == len(match.string) or match.string[end] in _NAME_HARD_SEPARATORS
    if followed_by_separator and (
        len(cand) in (2, 3) or (len(cand) == 4 and cand[:2] in _COMPOUND_SURNAMES)
    ):
        return _NAME_PLACEHOLDER
    return match[0]


def _mask_sensitive(text: str) -> str:
    """调试边界的统一遮盖，对已有占位幂等：占位本身（如「姓名已隐藏」）不再被二次匹配。

    出站会对入模后的问题与已净化的整段回复再次遮盖，因此必须跳过既有占位。
    """
    pieces = _TOKEN_SPLIT.split(text)
    return "".join(
        piece if index % 2 else _mask_plain(piece) for index, piece in enumerate(pieces)
    )


def _mask_plain(text: str) -> str:
    """遮盖不含占位的普通片段：凭据、二维码、地址、链接、号码、身份信息与续接优先姓名。"""
    masked = text
    for pattern, replacement in _DEBUG_SHARED_RULES:
        masked = pattern.sub(replacement, masked)
    masked = _CHINESE_CREDENTIAL_ASSIGNMENT.sub(_replace_chinese_credential, masked)
    for pattern, replacement in _DEBUG_NUMBER_RULES:
        masked = pattern.sub(replacement, masked)
    masked = redact_sensitive_guest_text(masked)
    return _NAME_CANDIDATE.sub(_mask_name, masked)


def _strip_redaction_tokens(text: str) -> str:
    """生成残留核查副本：剥离调试占位，用户自己写的方括号内容保留。"""
    for token in _DEBUG_REDACTION_TOKENS:
        text = text.replace(token, " ")
    return text


def _has_residual_sensitive(masked: str) -> bool:
    """遮盖后仍可识别的敏感字段、未定界姓名、疑似凭据片段或凭据值续接片段。

    入参是遮盖后、剥离占位前的文本：先在保留占位锚点时核查凭据续接，
    再在剥离占位的副本上做其余核查，防止占位自身误触发。
    """
    if _CREDENTIAL_CONTINUATION.search(masked):
        return True
    check_copy = _strip_redaction_tokens(masked)
    return bool(
        contains_sensitive_guest_text(check_copy)
        or _NAME_RESIDUAL.search(check_copy)
        or _DEBUG_AMBIGUOUS_CREDENTIAL_PATTERN.search(check_copy)
    )


def _sanitize_debug_input(question: str) -> tuple[str, bool]:
    """入模前脱敏；歧义或纯敏感输入 fail-closed 拒绝入模（422、零模型调用）。

    返回（可入模问题, 是否发生遮盖）。区分凭据赋值与普通询问：「门锁密码是多少？」
    「入住指南怎么获取？」原样保留。
    """
    masked = _mask_sensitive(question)
    if _has_residual_sensitive(masked):
        raise DebugPreviewInputError("问题含无法安全遮盖的敏感内容")
    if _MEANINGFUL_TEXT.search(_strip_redaction_tokens(masked)) is None:
        raise DebugPreviewInputError("问题只含敏感内容")
    return masked, masked != question


# ---------------------------------------------------------------------------
# 出站：先净化完整回复，再拆气泡；源驱动提示词子句整段隐藏
# ---------------------------------------------------------------------------

_ENVELOPE_MARKERS = (
    "trusted_operational_context",
    "untrusted_customer_history",
    "approved_reference_data",
    "unreviewed_reference_data",
    "live_search_results",
    "current_question",
    "assistant_decision_schema",
    "json数据信封",
    "输出结构：",
)
# 一级切分在去空白前进行：英文句末或后接空白的句点也算句末，小数点不切。
_PROMPT_SENTENCE_SPLIT = re.compile(r"[。；;！？!?\n]+|(?<!\d)\.(?=\s|$)")
_PROMPT_CLAUSE_SPLIT = re.compile(r"[，,：:]+")
_SLOT_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SLOT_LANGUAGE = re.compile(r"本轮客人语言为\s*(?:zh|en)")
_WHITESPACE = re.compile(r"\s+")
_EDGE_PUNCTUATION = "，。；;！？!?,.、：:“”\"'‘’（）()【】[]「」-—…·*"
_HAN = re.compile(r"[一-鿿]")


def _normalize_for_match(text: str) -> str:
    """动态槽位规范化后去空白并转小写；提示词子句与出站段落使用同一规则。"""
    text = _SLOT_DATE.sub("<DATE>", text)
    text = _SLOT_LANGUAGE.sub("本轮客人语言为<LANG>", text)
    return _WHITESPACE.sub("", text).lower()


def _prompt_sources() -> tuple[str, ...]:
    """只读取真实提示词源；主提示截去末尾 JSON Schema，日期槽位用固定值再规范化。"""
    fixed = date(2000, 1, 1)
    main = tuple(
        _main_system_prompt(language, fixed).split("输出结构：", 1)[0]
        for language in (Language.ZH, Language.EN)
    )
    return (
        *main,
        _LIVE_RESULTS_RULE_ZH,
        _LIVE_RESULTS_RULE_EN,
        _STABLE_RECOMMENDATION_RULE,
        PLANNER_PROMPT_ZH,
    )


@functools.lru_cache(maxsize=1)
def _prompt_clauses() -> frozenset[str]:
    """从真实提示词源派生骨架子句，避免手工摘抄漏句。

    长度阈值保证正常民宿回复不会因偶然重合的短语被误隐藏：完整句中文 ≥10 字、
    英文 ≥24 字符；句内子句中文 ≥12 字、英文 ≥28 字符。
    """
    clauses: set[str] = set()
    for source in _prompt_sources():
        for sentence in _PROMPT_SENTENCE_SPLIT.split(source):
            pieces = [(sentence, 10, 24)]
            pieces.extend((clause, 12, 28) for clause in _PROMPT_CLAUSE_SPLIT.split(sentence))
            for piece, han_min, en_min in pieces:
                normalized = _normalize_for_match(piece).strip(_EDGE_PUNCTUATION)
                minimum = han_min if _HAN.search(normalized) else en_min
                if len(normalized) >= minimum:
                    clauses.add(normalized)
    return frozenset(clauses)


def _segment_must_hide(segment: str) -> bool:
    """判断一段出站文本是否需要整段隐藏。"""
    if _has_residual_sensitive(segment):
        return True
    if _INTERNAL_TERM.search(segment):
        return True
    normalized = _normalize_for_match(segment)
    if any(marker in normalized for marker in _ENVELOPE_MARKERS):
        return True
    return any(clause in normalized for clause in _prompt_clauses())


def _sanitize_debug_outbound(text: str) -> str:
    """按段落遮盖敏感字段；命中残留、内部术语、信封标记或提示词子句的段落整段隐藏。"""
    segments = text.split("\n\n")
    safe: list[str] = []
    for segment in segments:
        masked = _mask_sensitive(segment)
        safe.append(DEBUG_REDACTED_SEGMENT_PLACEHOLDER if _segment_must_hide(masked) else masked)
    return "\n\n".join(safe)


# ---------------------------------------------------------------------------
# 诊断白名单投影
# ---------------------------------------------------------------------------

_SIMULATED_SUFFIX = "；收尾按登记与通知都成功预览，未实际写入或发送。"


def _simulated_action(composed: FinalReply) -> str | None:
    """按与生产同一份路由结论描述本轮会发生的动作；只描述，不执行。"""
    if composed.route == "emergency":
        return "仅模拟：发送固定安全提示、切换人工并通知值班管家；未实际写入或发送。"
    prefix = "先发可能危险的避险提醒并通知管家，" if composed.prefix else ""
    if composed.route == "complaint":
        return f"仅模拟：{prefix}切换人工、通知值班管家并登记客诉分析；未实际写入或发送。"
    resolution = composed.resolution
    if resolution.register:
        what = "登记维修请求并提交管家通知" if composed.route == "facility" else (
            "登记待确认请求并提交管家通知"
        )
        return f"仅模拟：{prefix}{what}{_SIMULATED_SUFFIX}"
    if resolution.ask_confirm or (composed.route == "facility" and not resolution.planned):
        return f"仅模拟：{prefix}本轮不登记，先请客人回复确认；未实际写入或发送。"
    if composed.handoff_reason:
        return f"仅模拟：{prefix}切换人工并通知管家；未实际写入或发送。"
    if prefix:
        return f"仅模拟：{prefix.rstrip('，')}；未实际写入或发送。"
    return None


def _handoff_label(risk: str | None) -> str | None:
    """接管理由的固定标签；模型前客诉的理由带细分（complaint:xxx），统一显示为投诉。"""
    if not risk:
        return None
    if risk.startswith("complaint:"):
        return HANDOFF_REASON_LABELS["complaint"]
    return HANDOFF_REASON_LABELS.get(risk, _HANDOFF_FALLBACK)


def _intent_label(intent: str, plan: DebugPlanSummary) -> str:
    """意图展示优先用已核验计划的有效事项类别，与人工确认、任务等诊断同一来源。

    模型的 `intent` 是自由字符串，名单外的写法（repair_request 等）会被降级为 unknown，
    单独展示会和计划、任务诊断互相矛盾，所以只在没有可用计划时兜底。
    """
    kinds = list(
        dict.fromkeys(item.kind_label for item in plan.items if item.valid)
    ) if plan.status == "ok" else []
    if kinds:
        return "、".join(kinds)
    return intent if intent not in {"unknown", "unavailable"} else "未识别"


def _stage_label(name: str) -> str | None:
    """白名单阶段的中文标签；未知阶段返回 None 表示丢弃。"""
    if name in DEBUG_STAGE_NAMES:
        return _STAGE_LABELS[name]
    if name.startswith("tool:"):
        tool = name.removeprefix("tool:")
        if tool in DEBUG_TOOL_NAMES:
            return f"只读工具 · {_TOOL_LABELS[tool]}"
    return None


def _project_stage_timings(
    raw: Iterable[tuple[str, int]],
) -> tuple[tuple[DebugStageTiming, ...], int]:
    """按到达顺序保留白名单阶段；总耗时只累加顶层阶段，工具阶段嵌在主调用内不重复计。"""
    kept = [(name, max(0, duration)) for name, duration in raw][:MAX_STAGE_TIMINGS]
    total = sum(duration for name, duration in kept if not name.startswith("tool:"))
    timings = tuple(
        DebugStageTiming(
            name=name,
            label=_stage_label(name) or "",
            duration_ms=duration,
            share_pct=min(100, round(duration * 100 / total)) if total > 0 else 0,
        )
        for name, duration in kept
    )
    return timings, total


def _safe_positive_int(value: object) -> int | None:
    """只接受有符号 64 位范围内的正整数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= _BIGINT_MAX else None


def _safe_date(value: object) -> date | None:
    """只接受真实日期对象，丢弃字符串等形状相似的值。"""
    return value if isinstance(value, date) else None


def _project_plan(outcome: Any, room_numbers: frozenset[str]) -> DebugPlanSummary:
    """规划只投影编号、固定标签、日期与撤回关系；房号须绑定启用房源才保留。"""
    if outcome is None:
        return DebugPlanSummary(status="none", failure_label=None, items=())
    if getattr(outcome, "status", None) != "ok" or getattr(outcome, "plan", None) is None:
        reason = getattr(outcome, "reason", "")
        label = PLAN_FAILURE_REASON_LABELS.get(reason, _PLAN_FAILURE_FALLBACK)
        return DebugPlanSummary(status="failed", failure_label=label, items=())
    items: list[DebugPlanItemSummary] = []
    for item in outcome.plan.items:
        kind = item.kind if item.kind in PLAN_KINDS else "unclear"
        risk = item.risk if item.risk in PLAN_RISK_LABELS else "unknown"
        room = item.target_room if item.target_room in room_numbers else None
        items.append(
            DebugPlanItemSummary(
                item_id=int(item.id),
                kind=kind,
                kind_label=PLAN_KIND_LABELS[kind],
                risk=risk,
                risk_label=PLAN_RISK_LABELS.get(risk, "未归类风险"),
                valid=bool(item.valid),
                target_room=room,
                check_in_date=_safe_date(item.check_in_date),
                check_out_date=_safe_date(item.check_out_date),
                withdraws=item.withdraws if isinstance(item.withdraws, int) else None,
            )
        )
    return DebugPlanSummary(status="ok", failure_label=None, items=tuple(items))


_GAP_UNIT_ID = re.compile(r"\d+:\d+-\d+")


def _project_gaps(units: Iterable[Any]) -> tuple[DebugGapSummary, ...]:
    """缺口只保留结构化编号、原因标签与房源编号，丢弃原文片段。"""
    summaries: list[DebugGapSummary] = []
    for unit in units:
        unit_id = getattr(unit, "unit_id", "")
        reason = getattr(unit, "reason", "")
        if not isinstance(unit_id, str) or _GAP_UNIT_ID.fullmatch(unit_id) is None:
            continue
        if reason not in GAP_REASON_LABELS:
            continue
        summaries.append(
            DebugGapSummary(
                unit_id=unit_id,
                item_id=int(unit.item_id),
                reason=reason,
                reason_label=GAP_REASON_LABELS[reason],
                property_id=_safe_positive_int(getattr(unit, "property_id", None)),
            )
        )
    return tuple(summaries)


_KNOWLEDGE_SOURCE_ID = re.compile(r"-?\d{1,19}")


def _project_evidence(parts: Iterable[Any]) -> tuple[DebugEvidenceRef, ...]:
    """按来源语义投影依据编号：只有可信本地整型知识编号可见，其余一律改发本轮序号。

    工具来源的 SDK call.id、公开来源的外部 url 即使形如数字也绝不透传。
    """
    refs: list[DebugEvidenceRef] = []
    seen: set[tuple[object, ...]] = set()
    sequence: defaultdict[str, int] = defaultdict(int)
    for part in parts:
        for evidence in getattr(part, "evidence", ()):
            kind = getattr(evidence, "source_kind", "")
            if kind not in EVIDENCE_SOURCE_KIND_LABELS:
                continue
            raw_id = getattr(evidence, "source_id", "")
            property_id = _safe_positive_int(getattr(evidence, "property_id", None))
            target = _safe_date(getattr(evidence, "target_date", None))
            target_end = _safe_date(getattr(evidence, "target_end_date", None))
            key = (kind, raw_id, property_id, target, target_end)
            if key in seen:
                continue
            seen.add(key)
            source_ref = None
            if (
                kind == "knowledge"
                and isinstance(raw_id, str)
                and _KNOWLEDGE_SOURCE_ID.fullmatch(raw_id)
            ):
                number = int(raw_id)
                if 1 <= number <= _BIGINT_MAX:
                    source_ref = f"审核知识 #{number}"
                elif -_BIGINT_MAX <= number <= -1:
                    source_ref = f"房源资料卡 #{-number}"
            if source_ref is None:
                sequence[kind] += 1
                label = "知识来源" if kind == "knowledge" else EVIDENCE_SOURCE_KIND_LABELS[kind]
                source_ref = f"{label} #{sequence[kind]}"
            refs.append(
                DebugEvidenceRef(
                    source_kind=kind,
                    source_kind_label=EVIDENCE_SOURCE_KIND_LABELS[kind],
                    source_ref=source_ref,
                    property_id=property_id,
                    target_date=target,
                    target_end_date=target_end,
                )
            )
            if len(refs) >= _MAX_EVIDENCE_REFS:
                return tuple(refs)
    return tuple(refs)


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


class AdminDebugRateLimiter:
    """按管理员限制短时间模型费用，状态不包含问题内容。"""

    def __init__(
        self,
        *,
        limit: int = 10,
        window: timedelta = timedelta(minutes=10),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """保存限额、窗口与测试可注入时钟。"""
        self._limit = max(1, limit)
        self._window = window
        self._clock = clock or (lambda: datetime.now(UTC))
        self._attempts: defaultdict[int, deque[datetime]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def consume(self, admin_id: int) -> bool:
        """原子消费一次额度，超限时不新增记录。"""
        now = self._clock()
        cutoff = now - self._window
        async with self._lock:
            attempts = self._attempts[admin_id]
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()
            if len(attempts) >= self._limit:
                return False
            attempts.append(now)
            return True


@dataclass(frozen=True, slots=True)
class _ValidatedContext:
    """校验后的房源与模拟住宿日期；在住态的默认日期已由服务端补齐。"""

    selected: DebugProperty | None
    check_in_date: date | None
    check_out_date: date | None


class AdminDebugService:
    """在一个 registry 租约内生成调试预览并写最小安全审计。"""

    MAX_QUESTION_LENGTH = 1000
    MAX_ADVANCE_DAYS = 365
    MAX_STAY_DAYS = 30

    def __init__(
        self,
        *,
        registry: Any,
        properties: DebugPropertyRepositoryPort,
        audits: DebugAuditRepositoryPort,
        limiter: AdminDebugRateLimiter,
        local_date_provider: Callable[[], date],
    ) -> None:
        """注入单请求 registry、房源投影、审计与管理员限频。"""
        self._registry = registry
        self._properties = properties
        self._audits = audits
        self._limiter = limiter
        self._local_date_provider = local_date_provider

    def local_today(self) -> date:
        """返回武汉自然日，供路由统一计算快捷日期，禁止使用浏览器时区。"""
        return self._local_date_provider()

    async def preview(self, command: DebugPreviewCommand) -> DebugPreviewResult:
        """校验输入后生成只读预览，绝不创建会话、消息或业务任务。

        顺序铁律：问题长度 → 入模脱敏 → 房源/日期/客户态 → 限频 → 租约。任何输入
        错误都在扣限频之前抛出，也不写失败审计。
        """
        question = command.question.strip()
        if not question or len(question) > self.MAX_QUESTION_LENGTH:
            raise DebugPreviewInputError("问题长度无效")
        masked_question, input_redacted = _sanitize_debug_input(question)
        context = await self._validate_context(command)
        customer_context = _build_customer_context(command.customer_mode, context)
        if not await self._limiter.consume(command.admin_id):
            raise DebugPreviewRateLimitError("调试请求过于频繁")
        traces: list[AssistantToolTrace] = []
        stages: list[tuple[str, int]] = []

        def record_stage(name: str, duration_ms: int) -> None:
            """只收白名单阶段且有上限；回调绝不抛错，避免影响回复。"""
            if (
                len(stages) < MAX_STAGE_TIMINGS
                and isinstance(name, str)
                and _stage_label(name) is not None
                and isinstance(duration_ms, int)
            ):
                stages.append((name, duration_ms))

        succeeded = False
        intent = "unavailable"
        selected = context.selected
        try:
            async with self._registry.acquire() as bundle:
                # 只用调试专用 assistant（只读 FAQ 候选上下文）；未装配时失败关闭，
                # 绝不回退到读取时会提交到期重开的客人 assistant。
                assistant = getattr(bundle, "debug_assistant", None)
                if assistant is None:
                    raise RuntimeError("调试预览未装配只读 assistant")

                async def plan_turn() -> PlanOutcome:
                    """软判定复核用的规划，与生产 `_plan_with_released_lock` 同一入口。"""
                    planner = getattr(assistant, "plan_turn", None)
                    if planner is None:
                        return failed_plan(masked_question, "planning_unavailable")
                    started = time.monotonic()
                    try:
                        outcome: PlanOutcome = await planner(
                            text=masked_question, language=command.language
                        )
                    finally:
                        record_stage("plan", int((time.monotonic() - started) * 1000))
                    return outcome

                # 先走生产在主模型之前的分流（紧急、客诉、转人工、无关）：命中时生产不调用
                # 主模型，预览同样不调；软判定已规划时把计划交给主模型复用，与生产最终作业一致。
                pre_reply, turn_plan, warning = await compose_pre_model_reply(
                    masked_question, command.language, plan_turn
                )
                if pre_reply is not None:
                    intent = pre_reply.route
                    succeeded = True
                    return await self._fixed_route_result(
                        command, context, bundle, pre_reply, turn_plan,
                        masked_question, input_redacted, stages,
                    )
                decision = await assistant.respond(
                    guest_identifier="admin-debug",
                    language=command.language,
                    messages=[{"role": "user", "content": masked_question}],
                    customer_context=customer_context,
                    request_context=AssistantRequestContext(
                        property_id=selected.id if selected else None,
                        property_title=selected.title if selected else None,
                        check_in_date=context.check_in_date,
                        check_out_date=context.check_out_date,
                    ),
                    tool_trace_sink=traces.append,
                    stage_timing_sink=record_stage,
                    turn_plan=turn_plan,
                )
                intent = normalize_debug_intent(decision.intent)
                succeeded = True
                safe_traces = tuple(trace for trace in traces if trace.name in DEBUG_TOOL_NAMES)
                # 与门禁共用会话服务出口的离线镜像：路由、设施建议、承诺过滤与登记收尾
                # 都按生产判据组装；不调用任务、通知或订单写入口。
                parts = tuple(decision.reply_parts)
                composed = compose_final_reply(decision, masked_question, command.language)
                risk = composed.handoff_reason
                # 生产在模型前已单独发出的避险提醒排最前；计划危险的提醒（若有）紧随其后。
                lead_messages = (_sanitize_debug_outbound(warning),) if warning else ()
                # 先净化完整回复再拆气泡：按字节拆分可能把跨界凭据切成两半逃过检测。
                safe_reply = _sanitize_debug_outbound(composed.final)
                # 可能危险的避险提醒在生产是先行单独发出的一条，预览同样单列为第一个气泡。
                prefix_messages = (
                    (_sanitize_debug_outbound(composed.prefix),) if composed.prefix else ()
                )
                guest_messages = lead_messages + prefix_messages + tuple(
                    _sanitize_debug_outbound(message)
                    for message in split_guest_reply(safe_reply, command.language)
                )
                simulated_action = _simulated_action(
                    replace(composed, prefix=composed.prefix or warning)
                )
                stage_timings, total_stage_ms = _project_stage_timings(stages)
                room_numbers = await self._properties.list_debug_room_numbers()
                plan_summary = _project_plan(decision.turn_plan, room_numbers)
                staff_required = bool(decision.staff_confirmation_required)
                facility = decision.facility_issue
                task = decision.task_suggestion
                return DebugPreviewResult(
                    reply_text=safe_reply,
                    guest_messages=guest_messages,
                    simulated_action=simulated_action,
                    intent=intent,
                    intent_label=_intent_label(intent, plan_summary),
                    confidence=float(decision.confidence),
                    knowledge_gap=bool(decision.knowledge_gap),
                    tool_trace=safe_traces,
                    selected_property_id=selected.id if selected else None,
                    selected_property_title=selected.title if selected else None,
                    check_in_date=context.check_in_date,
                    check_out_date=context.check_out_date,
                    staff_confirmation_required=staff_required,
                    faq_candidate=bool(decision.faq_candidate),
                    faq_candidate_id=_safe_positive_int(decision.faq_candidate_id),
                    revision=int(bundle.revision),
                    echoed_question=_sanitize_debug_outbound(masked_question),
                    input_redacted=input_redacted,
                    customer_mode=command.customer_mode,
                    customer_mode_label=CUSTOMER_MODE_LABELS[command.customer_mode],
                    staff_confirmation_label=(
                        STAFF_CONFIRMATION_REASON_LABELS.get(
                            decision.staff_confirmation_reason or "",
                            _STAFF_CONFIRMATION_FALLBACK,
                        )
                        if staff_required
                        else None
                    ),
                    handoff_required=bool(risk),
                    handoff_label=_handoff_label(risk),
                    facility_scope_label=(
                        _FACILITY_SCOPE_LABELS.get(facility.scope) if facility else None
                    ),
                    task_suggestion_type_label=(
                        TASK_TYPE_LABELS.get(task.task_type) if task else None
                    ),
                    stage_timings=stage_timings,
                    total_stage_ms=total_stage_ms,
                    plan_summary=plan_summary,
                    gap_summaries=_project_gaps(decision.gap_units),
                    evidence_refs=_project_evidence(parts),
                )
        finally:
            try:
                await self._audits.record_debug_preview(
                    actor_employee_id=command.actor_employee_id,
                    question_hash=hashlib.sha256(question.encode("utf-8")).hexdigest(),
                    question_length=len(question),
                    intent=intent,
                    tool_names=normalize_debug_tool_names([trace.name for trace in traces]),
                    succeeded=succeeded,
                )
            except Exception as error:
                # 审计存储故障不能覆盖模型结果或原始业务异常，且日志只保留类型。
                logger.warning("管理员调试审计失败：error_type=%s", type(error).__name__)

    async def _fixed_route_result(
        self,
        command: DebugPreviewCommand,
        context: _ValidatedContext,
        bundle: Any,
        composed: FinalReply,
        turn_plan: PlanOutcome | None,
        masked_question: str,
        input_redacted: bool,
        stages: list[tuple[str, int]],
    ) -> DebugPreviewResult:
        """模型前固定路由的预览：正文、气泡与动作说明都来自共用镜像，没有模型字段可展示。"""
        safe_reply = _sanitize_debug_outbound(composed.final)
        # 合并阶段变体判为可能危险时，生产先单独发避险提醒，再发这条固定话术。
        prefix_messages = (
            (_sanitize_debug_outbound(composed.prefix),) if composed.prefix else ()
        )
        guest_messages = prefix_messages + tuple(
            _sanitize_debug_outbound(message)
            for message in split_guest_reply(safe_reply, command.language)
        )
        stage_timings, total_stage_ms = _project_stage_timings(stages)
        room_numbers = await self._properties.list_debug_room_numbers()
        plan_summary = _project_plan(turn_plan, room_numbers)
        selected = context.selected
        risk = composed.handoff_reason
        return DebugPreviewResult(
            reply_text=safe_reply,
            guest_messages=guest_messages,
            simulated_action=_simulated_action(composed),
            intent=composed.route,
            intent_label=_intent_label(composed.route, plan_summary),
            # 本地确定性规则命中，不是模型自评。
            confidence=1.0,
            knowledge_gap=False,
            tool_trace=(),
            selected_property_id=selected.id if selected else None,
            selected_property_title=selected.title if selected else None,
            check_in_date=context.check_in_date,
            check_out_date=context.check_out_date,
            staff_confirmation_required=False,
            faq_candidate=False,
            faq_candidate_id=None,
            revision=int(bundle.revision),
            echoed_question=_sanitize_debug_outbound(masked_question),
            input_redacted=input_redacted,
            customer_mode=command.customer_mode,
            customer_mode_label=CUSTOMER_MODE_LABELS[command.customer_mode],
            handoff_required=bool(risk),
            handoff_label=_handoff_label(risk),
            stage_timings=stage_timings,
            total_stage_ms=total_stage_ms,
            plan_summary=plan_summary,
        )

    async def list_properties(self) -> tuple[DebugProperty, ...]:
        """返回表单可选的启用房源安全投影。"""
        return await self._properties.list_debug_properties()

    async def _validate_context(self, command: DebugPreviewCommand) -> _ValidatedContext:
        """校验武汉自然日、合理住宿范围、启用房源与客户态要求。

        在住态必须显式选择启用房源，绝不隐式取首条；两日期同空时补齐武汉今住明退，
        只填其一一律拒绝。
        """
        today = self._local_date_provider()
        start, end = command.check_in_date, command.check_out_date
        if (start is None) != (end is None):
            raise DebugPreviewInputError("入住和退房日期必须同时提供")
        in_house = command.customer_mode is not DebugCustomerMode.BLANK
        if in_house and command.property_id is None:
            raise DebugPreviewInputError("模拟在住必须选择房间")
        if in_house and start is None:
            start, end = today, today + timedelta(days=1)
        if start is not None and end is not None:
            try:
                validate_stay_date_range(
                    start,
                    end,
                    today_provider=lambda: today,
                    max_advance_days=self.MAX_ADVANCE_DAYS,
                    max_stay_days=self.MAX_STAY_DAYS,
                )
            except ValueError as error:
                raise DebugPreviewInputError(str(error)) from error
        if command.property_id is None:
            return _ValidatedContext(selected=None, check_in_date=start, check_out_date=end)
        selected = await self._properties.get_debug_property(command.property_id)
        if selected is None:
            raise DebugPreviewInputError("房源不存在或未启用")
        return _ValidatedContext(selected=selected, check_in_date=start, check_out_date=end)


def _build_customer_context(
    mode: DebugCustomerMode,
    context: _ValidatedContext,
) -> CustomerModelContext | None:
    """按客户态枚举组装模拟上下文，与 request_context 使用完全一致的房源和日期。

    只在内存里构造，零数据库写入；报修态的任务形状对齐生产 open_tasks 的键。
    """
    if mode is DebugCustomerMode.BLANK:
        return None
    selected = context.selected
    start, end = context.check_in_date, context.check_out_date
    if selected is None or start is None or end is None:
        # _validate_context 已保证在住态房源与日期齐全；这里防御未来调用方绕过校验。
        raise DebugPreviewInputError("模拟在住缺少房间或日期")
    confirmed_stay: dict[str, object] = {
        "status": "confirmed",
        "property_id": selected.id,
        "property_title": selected.title,
        "check_in_date": start.isoformat(),
        "check_out_date": end.isoformat(),
        "simulated": True,
    }
    open_tasks: list[dict[str, str | int | None]] = []
    if mode is DebugCustomerMode.IN_HOUSE_REPAIR:
        open_tasks.append(
            {
                "task_type": BusinessTaskType.MAINTENANCE.value,
                "status": BusinessTaskStatus.IN_PROGRESS.value,
                "property_id": selected.id,
                "service_date": start.isoformat(),
                "source": "simulated_debug",
            }
        )
    return CustomerModelContext(confirmed_stay=confirmed_stay, open_tasks=open_tasks)
