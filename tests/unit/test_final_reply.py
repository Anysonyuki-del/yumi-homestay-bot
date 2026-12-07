"""离线出口镜像（门禁与调试台共用）必须与真实会话服务发给客人的正文一致。

`compose_final_reply` 在用例内延迟导入：调试台对照用例不依赖它，能直接在修复前的代码上
运行，证明对照能抓住原缺陷。

调试台曾自写一份出口：设施报修丢掉模型建议和登记收尾，客人预览只剩承诺过滤后的一句。
这里把同一份模型决策分别交给真实 `ConversationService`（替身只替换存储与企业微信）和
`compose_final_reply`，逐条比对客人收到的消息，覆盖设施、请求登记、确认、私人物品、
紧急与可能危险等分支；任一出口改了分支或收尾而另一边没跟上，这里就会失败。

模型之前的客诉、转人工、无关问题分流同样对照：生产装配带后台作业（先 `handle_message`，
再 `process_debounced_message` 合并复核），调试台曾直接调模型，客人气泡与生产完全不同。
"""

from datetime import date
from typing import Any

import pytest

from homestay_bot.domain.enums import BusinessTaskType, Language
from homestay_bot.integrations.deepseek_client import (
    AssistantDecision,
    FacilityIssue,
    TaskSuggestion,
)
from homestay_bot.services.admin_debug_service import (
    AdminDebugRateLimiter,
    AdminDebugService,
    DebugPreviewCommand,
)
from homestay_bot.services.complaint_service import ComplaintService
from homestay_bot.services.turn_plan import PlanOutcome, failed_plan
from tests.plan_helpers import plan_for
from tests.unit.test_admin_debug_service import AuditStub, PropertyStub, RegistryStub
from tests.unit.test_conversation_service import (
    AssistantStub,
    BusinessTaskStub,
    CustomerProfileStub,
    DeferredJobStub,
    MessageServiceStub,
    build_service,
    incoming,
)


class RecordingAssistant(AssistantStub):
    """记录会话服务实际拿到的决策（含适配器附上的计划），供离线镜像使用同一输入。"""

    def __init__(self, **kwargs: Any) -> None:
        """沿用固定决策替身，并保存最后一次返回值。"""
        super().__init__(**kwargs)
        self.returned: AssistantDecision | None = None

    async def respond(self, **kwargs: Any) -> AssistantDecision:
        """返回与父类相同的决策并记下。"""
        self.returned = await super().respond(**kwargs)
        return self.returned


_AC = "房间空调制冷效果不好，麻烦安排看一下。"
_WATER = "麻烦给我补两瓶矿泉水"


def _decision(reply: str, **fields: Any) -> AssistantDecision:
    """构造中文模型决策；未给的结构化字段保持空。"""
    return AssistantDecision(
        reply_text=reply, language=Language.ZH, intent="unknown", confidence=0.95, **fields
    )


_FACILITY = {
    "facility_issue": FacilityIssue(scope="homestay_facility"),
    "facility_advice": ["先把空调调到制冷模式并关好门窗", "请不要自己拆动开关"],
    "task_suggestion": TaskSuggestion(
        task_type=BusinessTaskType.MAINTENANCE, description="空调制冷差"
    ),
}

# （编号, 客人原文, 计划, 模型决策）。计划写法见 tests/plan_helpers.plan_for。
CASES: list[tuple[str, str, Any, AssistantDecision]] = [
    (
        "facility-registered",
        _AC,
        lambda text: plan_for(text, ("facility_fault", text)),
        _decision("收到，马上为您安排师傅上门查看空调。请不要自己拆动开关。", **_FACILITY),
    ),
    (
        "facility-no-advice",
        _AC,
        lambda text: plan_for(text, ("facility_fault", text)),
        _decision(
            "好的，我这边帮您安排维修。",
            facility_issue=FacilityIssue(scope="homestay_facility"),
        ),
    ),
    (
        "facility-plan-failed",
        _AC,
        None,
        _decision("收到，马上为您安排师傅上门查看空调。请不要自己拆动开关。", **_FACILITY),
    ),
    (
        "service-registered-all-promises",
        _WATER,
        "service_request",
        _decision("好的，马上给您送过去。"),
    ),
    (
        "service-plan-failed-asks-confirm",
        _WATER,
        None,
        _decision("好的，马上给您送过去。"),
    ),
    (
        "information-only",
        "几点可以办理入住？",
        "static_fact",
        _decision("下午三点后可以入住。"),
    ),
    (
        "private-item",
        "我自己带的充电宝坏了，麻烦安排看一下",
        None,
        _decision(
            "这是您的私人物品，建议联系品牌售后。",
            facility_issue=FacilityIssue(scope="private"),
        ),
    ),
    (
        "model-emergency",
        "房间里有股很重的味道",
        None,
        _decision("请立即离开房间。", handoff_reason="emergency:gas"),
    ),
    (
        "plan-possible-hazard",
        "插座附近有点焦糊味",
        lambda text: plan_for(text, ("facility_fault", text, {"risk": "possible_hazard"})),
        _decision("收到，请先停止使用该插座。", **{**_FACILITY, "facility_advice": [
            "请先停止使用该插座",
        ]}),
    ),
]


async def _production_messages(
    case_id: str, question: str, plan: Any, decision: AssistantDecision
) -> tuple[list[str], AssistantDecision]:
    """跑一遍真实会话服务，返回客人收到的消息和它实际拿到的决策。"""
    assistant = RecordingAssistant(plan=plan, decision=decision)
    service, _, _, wecom = build_service(
        assistant=assistant,
        customer_profiles=CustomerProfileStub(),
        business_tasks=BusinessTaskStub(),
    )
    await service.handle_message(incoming(content=question, msgid=f"final-{case_id}"))
    # 本地紧急分流在模型之前结束时没有决策，离线入口收到模型结果后也须给出同一条安全回复。
    return list(wecom.guest_messages), assistant.returned or decision


class _FixedDebugAssistant:
    """调试台替身：原样返回会话服务拿到的同一份决策；规划与生产替身同一份声明。"""

    def __init__(self, decision: AssistantDecision, plan: Any = None) -> None:
        """保存决策与计划声明，并统计主模型调用次数。"""
        self.decision = decision
        self.plan = plan
        self.respond_calls = 0

    def _plan(self, text: str) -> PlanOutcome | None:
        """按计划声明生成本轮计划；未声明时为空。"""
        if self.plan is None:
            return None
        return self.plan(text) if callable(self.plan) else plan_for(text, (self.plan, text))

    async def plan_turn(self, *, text: str, language: Language) -> PlanOutcome:
        """与 `AssistantStub.plan_turn` 同一口径：未声明计划时规划失败。"""
        return self._plan(text) or failed_plan(text, "timeout")

    async def respond(self, **kwargs: Any) -> AssistantDecision:
        """像真实适配器一样附上本轮计划：复用传入的计划，没有时自己规划。"""
        self.respond_calls += 1
        messages = kwargs.get("messages") or [{"content": ""}]
        turn_plan = kwargs.get("turn_plan") or self._plan(messages[-1]["content"])
        if turn_plan is None:
            return self.decision
        return self.decision.model_copy(update={"turn_plan": turn_plan})


async def _debug_preview(
    question: str, decision: AssistantDecision, assistant: _FixedDebugAssistant | None = None
) -> Any:
    """用固定决策跑一次调试台预览（空白新客，不选房源）。"""
    service = AdminDebugService(
        registry=RegistryStub(assistant or _FixedDebugAssistant(decision)),  # type: ignore[arg-type]
        properties=PropertyStub(),
        audits=AuditStub(),
        limiter=AdminDebugRateLimiter(),
        local_date_provider=lambda: date(2026, 12, 8),
    )
    return await service.preview(
        DebugPreviewCommand(actor_employee_id=1, admin_id=1, question=question)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "question", "plan", "decision"), CASES, ids=[case[0] for case in CASES]
)
async def test_debug_preview_bubbles_match_conversation_service(
    case_id: str,
    question: str,
    plan: Any,
    decision: AssistantDecision,
) -> None:
    """调试台预览气泡必须与真实会话服务发给客人的消息逐条相同（登记按成功收尾预览）。"""
    sent, seen = await _production_messages(case_id, question, plan, decision)
    result = await _debug_preview(question, seen)
    assert list(result.guest_messages) == sent


@pytest.mark.asyncio
async def test_debug_diagnostics_follow_plan_and_registration_not_free_model_label() -> None:
    """意图取已核验计划，模拟动作按真实登记口径，不与模型自由标签或登记结论互相矛盾。"""
    _, seen = await _production_messages(
        "diag", _AC, lambda text: plan_for(text, ("facility_fault", text)),
        _decision("收到。", **_FACILITY).model_copy(update={"intent": "repair_request"}),
    )
    result = await _debug_preview(_AC, seen)
    assert result.intent == "unknown"  # 审计仍只记白名单码
    assert result.intent_label == "设施故障"
    assert result.task_suggestion_type_label == "维修"
    assert "登记维修请求" in (result.simulated_action or "")

    _, failed = await _production_messages(
        "diag-failed", _AC, None, _decision("收到。", **_FACILITY)
    )
    unplanned = await _debug_preview(_AC, failed)
    # 规划失败时生产不登记、请客人确认：模拟动作不能再说登记。
    assert "登记维修" not in (unplanned.simulated_action or "")
    assert "确认" in (unplanned.simulated_action or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "question", "plan", "decision"), CASES, ids=[case[0] for case in CASES]
)
async def test_offline_final_matches_conversation_service(
    case_id: str,
    question: str,
    plan: Any,
    decision: AssistantDecision,
) -> None:
    """同一决策下，离线镜像的消息序列与真实会话服务发给客人的逐条相同。"""
    sent, seen = await _production_messages(case_id, question, plan, decision)
    assert isinstance(seen.turn_plan, PlanOutcome | None)
    from homestay_bot.services.final_reply import compose_final_reply

    composed = compose_final_reply(seen, question, Language.ZH)
    expected = [composed.prefix, composed.final] if composed.prefix else [composed.final]
    assert sent == expected


@pytest.mark.asyncio
async def test_facility_preview_keeps_advice_and_local_closing_instead_of_model_text() -> None:
    """截图用例：模型确认句含「安排」被承诺过滤删掉后，正文仍须有确认、建议与登记收尾。"""
    from homestay_bot.services.final_reply import compose_final_reply

    decision = _decision(
        "收到，马上为您安排师傅上门查看空调。请不要自己拆动开关。",
        turn_plan=plan_for(_AC, ("facility_fault", _AC)),
        **_FACILITY,
    )
    composed = compose_final_reply(decision, _AC, Language.ZH)
    assert composed.route == "facility"
    assert composed.resolution.register
    # 这是对整类缺陷的约束：会登记时，客人正文必须以本地登记收尾结束，而不是模型残句。
    assert composed.final.startswith("收到，")
    assert "先把空调调到制冷模式并关好门窗" in composed.final
    assert composed.final.endswith("我已提交管家人工处理，请您稍等。")


async def _commit() -> None:
    """提交边界替身：生产在软判定规划前后提交释放活动锁，这里无事可做。"""


async def _production_pipeline_messages(
    case_id: str, question: str, plan: Any, decision: AssistantDecision
) -> tuple[list[str], int]:
    """按生产装配跑一条消息：即时处理 → 合并作业 → 最终作业，返回客人消息与主模型调用次数。

    最终作业的消息由生产同一函数 `_deferred_message_from_payload` 从载荷恢复，计划随载荷带过去。
    """
    from homestay_bot.application import _deferred_message_from_payload

    jobs = DeferredJobStub()
    assistant = AssistantStub(plan=plan, decision=decision)
    service, _, _, wecom = build_service(
        assistant=assistant,
        messages=MessageServiceStub(),
        customer_profiles=CustomerProfileStub(),
        business_tasks=BusinessTaskStub(),
        jobs=jobs,
        complaint_service=ComplaintService(),
        defer_model=True,
        commit_boundary=_commit,
    )
    message = incoming(content=question, msgid=f"pre-{case_id}")
    await service.handle_message(message)
    if any(payload.get("phase") == "debounce" for _, payload, _, _ in jobs.jobs):
        await service.process_debounced_message(message)
    for _, payload, _, _ in list(jobs.jobs):
        if payload.get("phase") == "final":
            await service.process_recorded_message(_deferred_message_from_payload(payload))
    return list(wecom.guest_messages), assistant.calls


def _hazard_with_complaint(text: str, hazard: str) -> PlanOutcome:
    """两项计划：前半句是带危险的设施故障，后半句标为客诉（情绪词不会被清除）。"""
    middle = len(text) // 2
    return plan_for(
        text,
        ("facility_fault", text[:middle], {"risk": hazard}),
        ("chitchat", text[middle:], {"risk": "complaint"}),
    )


# （编号, 客人原文, 计划声明）。模型决策写成会被采纳的普通回复：调试台若绕过模型前分流
# 直接调模型，气泡就会变成这句而不是生产的固定话术。
PRE_MODEL_CASES: list[tuple[str, str, Any]] = [
    ("complaint-refund", "我要投诉，退款", None),
    # 只命中情绪词是软判定：生产先规划复核，规划失败仍按客诉处理。
    ("complaint-agitated-plan-failed", "气死我了，怎么这么慢", None),
    ("handoff", "转人工", None),
    # 词面无关也是软判定：计划确认无关后才发边界说明。
    ("unrelated", "帮我写编程作业", "unrelated"),
    ("lexical-emergency", "煤气泄漏了", None),
    # 原文就是可能危险：生产先发避险提醒，再直接进主回复。
    ("lexical-possible", "房间里有点焦味", None),
    # 原文被空白拆开，合并阶段去空白的变体才命中：确认紧急发安全回复，可能危险先提醒再继续。
    ("variant-emergency", "漏 电了", None),
    ("variant-emergency-over-agitated", "气死我了，漏 电了", None),
    ("variant-possible", "烟 味很重", None),
    # 只命中情绪词时生产不在即时阶段看原文转人工：先规划，计划仍是客诉就先消费计划危险。
    (
        "agitated-handoff-plan-current-hazard",
        "插座一直滋滋响还发烫！！！转人工",
        lambda text: _hazard_with_complaint(text, "current_hazard:electric"),
    ),
    # 变体可能危险的提醒先单独发出，之后计划当前危险的安全回复排在它后面。
    (
        "variant-possible-then-plan-current-hazard",
        "气死我了，烟 味很重",
        lambda text: _hazard_with_complaint(text, "current_hazard:fire"),
    ),
    # 约束：硬客诉与原文转人工在即时阶段结束，变体紧急不得抢在它们前面。
    ("hard-complaint-before-variant-emergency", "漏 电了，我要退款", None),
    ("handoff-before-variant-emergency", "转人工，漏 电了", None),
]
_PRE_MODEL_DECISION = _decision("好的，这就为您处理退款和安排。")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "question", "plan"), PRE_MODEL_CASES, ids=[case[0] for case in PRE_MODEL_CASES]
)
async def test_debug_preview_pre_model_routes_match_production(
    case_id: str, question: str, plan: Any
) -> None:
    """模型前分流：调试台给客人的消息与生产完全一致，主模型调用次数也与生产相同。"""
    sent, production_calls = await _production_pipeline_messages(
        case_id, question, plan, _PRE_MODEL_DECISION
    )
    assert sent, "生产应发出客人消息"
    assistant = _FixedDebugAssistant(_PRE_MODEL_DECISION, plan)
    result = await _debug_preview(question, assistant.decision, assistant)
    assert list(result.guest_messages) == sent
    assert assistant.respond_calls == production_calls
