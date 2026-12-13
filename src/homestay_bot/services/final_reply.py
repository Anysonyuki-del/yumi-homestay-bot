"""离线复现会话服务在模型决策之后的路由与客人正文组装，不登记、不通知、不发送。

`ConversationService` 的真实出口夹着登记、通知、切人工等副作用，没法直接复用；真实模型
门禁（`tools.reply_regression`）和后台调试台（`admin_debug_service`）以前各写一份近似，
调试台那份漏了设施分支和登记收尾，生产会回「收到，建议……我已提交管家人工处理」的报修，
预览却只剩模型正文里被承诺过滤剩下的一句。两处改为共用本函数，判据都取自会话服务
同一组函数（`resolve_task_request`、`resolve_handoff_reason`、`_is_facility_issue`、
`_plan_hazard`），离线入口之间不再各自漂移。

`compose_pre_model_reply` 是模型之前那段分流（紧急、客诉、转人工、无关）的同类镜像：
调试台曾跳过它直接调模型，「我要投诉，退款」「转人工」在预览里得到模型正文，生产却发
固定话术。固定话术取自会话服务的同一份文字（`_regular_handoff_text`、`_unrelated_text`、
`ComplaintService.guest_acknowledgement`）。门禁仍用自己的 `pre_route`，它只判路由。

ponytail: 这里是生产出口的离线镜像，不是生产实现本身；会话服务 `_process_model_reply_body`
改了分支顺序或收尾规则时要同步这里。`tests/unit/test_final_reply.py` 用同一组决策核对
路由与收尾；若再出现漂移，升级为让会话服务也调用本函数，再把副作用回填进去。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from homestay_bot.domain.enums import Language
from homestay_bot.integrations.deepseek_client import AssistantDecision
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
    is_homestay_related,
    resolve_handoff_reason,
    resolve_task_request,
)
from homestay_bot.services.complaint_service import ComplaintService
from homestay_bot.services.emergency_service import EmergencyClassification, EmergencyService
from homestay_bot.services.guest_reply_policy import (
    prepare_facility_advice_reply,
    prepare_guest_reply,
    unconfirmed_fallback,
)
from homestay_bot.services.reply_plan import compose_reply_parts, prepare_planned_reply
from homestay_bot.services.turn_plan import PlanOutcome, usable_plan

# 模型升级的紧急类别；与会话服务处置紧急事件的集合一致。
EMERGENCY_HANDOFF_REASONS = frozenset(
    {
        "emergency:fire",
        "emergency:gas",
        "emergency:electric",
        "emergency:medical",
        "emergency:violence",
    }
)


@dataclass(frozen=True, slots=True)
class FinalReply:
    """一轮离线组装的结果：路由、客人可见正文、先行提醒与统一任务写入口的结论。

    `prefix` 是生产在主回复之前单独发出的一条（计划判为可能危险时的避险提醒），
    为空表示没有；`final` 不含它，调用方按自己的展示方式决定合并还是分条。
    """

    route: Literal["emergency", "facility", "model", "complaint", "handoff", "unrelated"]
    final: str
    resolution: TaskResolution
    handoff_reason: str | None
    prefix: str = ""


async def compose_pre_model_reply(
    question: str,
    language: Language,
    plan_turn: Callable[[], Awaitable[PlanOutcome]],
) -> tuple[FinalReply | None, PlanOutcome | None, str]:
    """离线复现生产在调用主模型之前的确定性分流，返回（固定回复, 本轮计划, 先行提醒）。

    生产装配带后台作业，分两段：`ConversationService.handle_message` 先看原文——可能危险
    先发避险提醒、直接进主回复；确认紧急发安全回复；硬客诉与原文转人工就地处理；其余交给
    `process_debounced_message` 合并后再判：对 `_policy_questions` 每个变体再做紧急分类
    （「漏 电了」去空白后才命中），情绪词客诉和词面无关是软判定，先规划复核
    （`_plan_with_released_lock`）。这里按同一顺序、同一判据与同一份固定话术组装，最多调用
    一次 `plan_turn`。

    先行提醒是生产在这一轮最先单独发出的避险正文：命中固定回复时已放进其 `prefix`；回复为空
    （交给主模型）时由第三项返回，调用方排在主回复各条之前。计划（若已规划）应原样交给主模型
    复用，与生产最终作业一致。不覆盖紧急后续、人工接待中的会话、资料核实与非文本消息——
    调试台是单条文本、新会话，这些出口走不到。
    """
    from homestay_bot.services.conversation_service import ConversationService

    emergency = EmergencyService()

    def _emergency(category: str, prefix: str = "") -> FinalReply:
        """紧急事件只发固定安全回复（会话服务 `_escalate_emergency`）。"""
        return FinalReply(
            route="emergency",
            final=emergency.safety_reply(EmergencyClassification(True, category), language),
            resolution=TaskResolution(),
            handoff_reason=f"emergency:{category}",
            prefix=prefix,
        )

    def _human(
        route: Literal["complaint", "handoff"], text: str, reason: str, prefix: str = ""
    ) -> FinalReply:
        """客诉首响与普通接管都以高风险口径发出（会话服务 `_send_guest_reply`）。"""
        return FinalReply(
            route=route,
            final=prepare_guest_reply(
                text, language=language, requires_human=True, high_risk=True
            ),
            resolution=TaskResolution(),
            handoff_reason=reason,
            prefix=prefix,
        )

    # ---- 即时阶段（handle_message）：只看原文。
    lexical = emergency.classify(question)
    if lexical.is_possible:
        # 生产先发避险提醒再直接进主回复，不经过客诉、转人工和无关分流。
        return None, None, ConversationService._possible_danger_text(language)
    if lexical.is_emergency and lexical.category is not None:
        return _emergency(lexical.category), None, ""
    rule_texts = ConversationService._policy_questions(question)
    complaint = ComplaintService.classify_all(rule_texts)
    hard_complaint = complaint.is_complaint and complaint.reason != "agitated"
    if hard_complaint:
        reason = f"complaint:{complaint.reason or 'complaint'}"
        acknowledgement = ComplaintService.guest_acknowledgement(language)
        return _human("complaint", acknowledgement, reason), None, ""
    handoff_text = ConversationService._regular_handoff_text(language)
    # 只命中情绪词时生产直接登记合并作业，不在即时阶段看原文转人工；转人工要等规划清掉
    # 情绪词之后才在合并阶段判断。
    if not complaint.is_complaint and ConversationService.requests_handoff(question):
        return _human("handoff", handoff_text, "manual_request_or_media"), None, ""

    # ---- 合并阶段（process_debounced_message）：对全部规则变体再判紧急，与生产同一循环——
    # 命中确认紧急即停，否则保留最后一个变体的结论。可能危险时生产先单独发避险提醒、本轮
    # 继续，所以之后任何出口（含计划当前危险的安全回复）都排在这条提醒之后。
    variant = EmergencyClassification(False)
    for text in rule_texts:
        variant = emergency.classify(text)
        if variant.is_emergency:
            break
    warning = ConversationService._possible_danger_text(language) if variant.is_possible else ""
    if variant.is_emergency and variant.category is not None:
        return _emergency(variant.category), None, ""
    turn_plan: PlanOutcome | None = None
    if complaint.is_complaint:
        # 走到这里只剩情绪词软判定：先规划复核，计划清除后继续正常流程。
        turn_plan = await plan_turn()
        if not agitated_cleared_by_plan(turn_plan, question):
            reason = f"complaint:{complaint.reason or 'complaint'}"
            # 不再进入主回复的出口先消费计划里的危险（会话服务 `_early_plan_hazard`）。
            plan = usable_plan(turn_plan, question)
            found = ConversationService._plan_hazard(question, plan, emergency) if plan else None
            if found is not None and found[0] == "current" and found[1] is not None:
                return _emergency(found[1], warning), turn_plan, ""
            reply = _human(
                "complaint", ComplaintService.guest_acknowledgement(language), reason, warning
            )
            if found is not None:
                # 可能危险：本地避险正文不经高危策略，与确认语合成一次回复
                # （会话服务 `_send_combined_safety_reply`）。
                safety = ConversationService._possible_danger_text(language)
                reply = FinalReply(
                    route="complaint",
                    final=f"{safety}\n\n{reply.final}",
                    resolution=reply.resolution,
                    handoff_reason=reason,
                    prefix=warning,
                )
            return reply, turn_plan, ""
    if ConversationService.requests_handoff(question):
        return (
            _human("handoff", handoff_text, "manual_request_or_media", warning),
            turn_plan,
            "",
        )
    if not is_homestay_related(question):
        if turn_plan is None:
            turn_plan = await plan_turn()
        if not ConversationService._plan_keeps_related(turn_plan, question):
            return (
                FinalReply(
                    route="unrelated",
                    final=prepare_guest_reply(
                        ConversationService._unrelated_text(language),
                        language=language,
                        requires_human=False,
                    ),
                    resolution=TaskResolution(),
                    handoff_reason=None,
                    prefix=warning,
                ),
                turn_plan,
                "",
            )
    return None, turn_plan, warning


def compose_final_reply(
    decision: AssistantDecision,
    question: str,
    language: Language,
    *,
    registered_closing: str | None = None,
) -> FinalReply:
    """按会话服务的同一顺序选路由并组装正文。

    `registered_closing` 是「本轮会登记任务」时的收尾：传 None 使用生产登记与通知都成功时
    的固定收尾（调试台预览）；门禁传占位，避免把未执行的登记写成已完成。登记失败等其他
    动作结果只有真实会话服务才知道，这里不模拟。
    """
    # 延迟导入：会话服务模块很重，且 final_reply 被门禁工具按需加载，保持与门禁原写法一致。
    from homestay_bot.services.conversation_service import ConversationService

    emergency = EmergencyService()
    english = language is Language.EN
    plan = usable_plan(decision.turn_plan, question)
    resolution = resolve_task_request(plan, question)

    def _emergency(category: str) -> FinalReply:
        """紧急事件只发固定安全回复，模型正文与登记收尾一律不用。"""
        return FinalReply(
            route="emergency",
            final=emergency.safety_reply(EmergencyClassification(True, category), language),
            resolution=resolution,
            handoff_reason=f"emergency:{category}",
        )

    # 生产在模型之前就按词面紧急分流；离线入口统一在这里补上，门禁的预分流已先返回。
    lexical = emergency.classify(question)
    if lexical.is_emergency and lexical.category is not None:
        return _emergency(lexical.category)
    # 会话服务先处置模型升级的紧急事件，再消费计划里的危险。
    if decision.handoff_reason in EMERGENCY_HANDOFF_REASONS:
        return _emergency(decision.handoff_reason.split(":", 1)[1])
    prefix = ""
    found = ConversationService._plan_hazard(question, plan, emergency)
    if found is not None:
        level, category = found
        if level == "current" and category is not None:
            return _emergency(category)
        prefix = ConversationService._possible_danger_text(language)

    handoff = resolve_handoff_reason(question, decision.turn_plan) or decision.handoff_reason
    if (
        handoff is None
        and ConversationService._is_facility_issue(question, decision)
        # 计划判定没有当前故障（已修好、否定、过去发生）时不进设施流程（Spec §2.5）。
        and (plan is None or resolution.safety_tip)
    ):
        if resolution.register:
            # None 交给设施回复策略使用生产登记成功收尾。
            closing: str | None = registered_closing
        elif resolution.ask_confirm or not resolution.planned:
            closing = FACILITY_CONFIRM_REPLY_EN if english else FACILITY_CONFIRM_REPLY_ZH
        else:
            closing = ""
        final = prepare_facility_advice_reply(
            decision.facility_advice, language, action_reply=closing,
            safety_tip=resolution.safety_tip,
        )
        extra = compose_reply_parts(decision.reply_parts)
        if extra:
            final = f"{extra}\n\n{final}"
        return FinalReply(
            route="facility", final=final, resolution=resolution,
            handoff_reason=None, prefix=prefix,
        )

    final = prepare_planned_reply(
        decision.reply_parts,
        fallback=decision.reply_text,
        language=language,
        question=question,
        high_risk=bool(handoff),
    )
    action = ""
    # 私人物品与外部场所不登记民宿任务，也不回确认话术（会话服务 `_record_task_suggestion`）。
    excluded = decision.facility_issue is not None and decision.facility_issue.scope in {
        "private",
        "external",
    }
    if not excluded and resolution.register:
        action = (
            registered_closing
            if registered_closing is not None
            else TASK_REGISTERED_REPLY_EN if english else TASK_REGISTERED_REPLY_ZH
        )
    elif not excluded and resolution.ask_confirm:
        action = TASK_CONFIRM_REPLY_EN if english else TASK_CONFIRM_REPLY_ZH
    if action and not handoff and bare_confirmation(question):
        # 与企微主链路相同，孤立确认只保留重述请求。
        final = ""
    if action and final.strip() == unconfirmed_fallback(language):
        # 模型正文全是执行承诺、被出口过滤成中性兜底时，本轮只发动作结果（SR-毛巾）。
        final = ""
    if action:
        final = f"{final}\n\n{action}".lstrip("\n")
    return FinalReply(
        route="model", final=final, resolution=resolution,
        handoff_reason=handoff, prefix=prefix,
    )
