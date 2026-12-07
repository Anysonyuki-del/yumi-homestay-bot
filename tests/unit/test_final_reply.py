"""离线出口镜像（门禁与调试台共用）必须与真实会话服务发给客人的正文一致。

`compose_final_reply` 在用例内延迟导入：调试台对照用例不依赖它，能直接在修复前的代码上
运行，证明对照能抓住原缺陷。

调试台曾自写一份出口：设施报修丢掉模型建议和登记收尾，客人预览只剩承诺过滤后的一句。
这里把同一份模型决策分别交给真实 `ConversationService`（替身只替换存储与企业微信）和
`compose_final_reply`，逐条比对客人收到的消息，覆盖设施、请求登记、确认、私人物品、
紧急与可能危险等分支；任一出口改了分支或收尾而另一边没跟上，这里就会失败。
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
from homestay_bot.services.turn_plan import PlanOutcome
from tests.plan_helpers import plan_for
from tests.unit.test_admin_debug_service import AuditStub, PropertyStub, RegistryStub
from tests.unit.test_conversation_service import (
    AssistantStub,
    BusinessTaskStub,
    CustomerProfileStub,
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
    """调试台替身：原样返回会话服务拿到的同一份决策。"""

    def __init__(self, decision: AssistantDecision) -> None:
        """保存决策。"""
        self.decision = decision

    async def respond(self, **kwargs: Any) -> AssistantDecision:
        """忽略入参，返回固定决策。"""
        return self.decision


async def _debug_preview(question: str, decision: AssistantDecision) -> Any:
    """用固定决策跑一次调试台预览（空白新客，不选房源）。"""
    service = AdminDebugService(
        registry=RegistryStub(_FixedDebugAssistant(decision)),  # type: ignore[arg-type]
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
