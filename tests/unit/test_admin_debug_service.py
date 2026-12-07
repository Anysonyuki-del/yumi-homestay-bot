"""验证管理员 AI 调试服务的只读、安全和并发边界。"""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from homestay_bot.domain.enums import Language
from homestay_bot.integrations.deepseek_client import AssistantDecision
from homestay_bot.services.admin_debug_service import (
    AdminDebugRateLimiter,
    AdminDebugService,
    DebugPreviewCommand,
    DebugPreviewInputError,
    DebugPreviewRateLimitError,
)


class AssistantStub:
    """返回固定决定并记录每次调用上下文与 trace sink。"""

    def __init__(self, *, wait_for_two: bool = False) -> None:
        """初始化调用记录和并发门闩。"""
        self.calls: list[dict[str, object]] = []
        self.entered = 0
        self.all_entered = asyncio.Event()
        self.wait_for_two = wait_for_two

    async def respond(self, **kwargs: object) -> AssistantDecision:
        """同时进入两个调用后，分别写入当前请求的 trace。"""
        self.calls.append(kwargs)
        self.entered += 1
        if self.wait_for_two:
            if self.entered == 2:
                self.all_entered.set()
            await self.all_entered.wait()
        sink = kwargs["tool_trace_sink"]
        context = kwargs["request_context"]
        sink(
            SimpleNamespace(
                name="search_availability",
                succeeded=True,
                duration_ms=5,
                check_in_date=context.check_in_date,
                check_out_date=context.check_out_date,
            )
        )
        return AssistantDecision(
            reply_text=f"回复-{context.property_title}",
            language=Language.ZH,
            intent="availability_query",
            confidence=0.91,
            knowledge_gap=True,
            knowledge_gap_topic="parking",
            staff_confirmation_required=True,
            staff_confirmation_reason="availability_result_confirmation",
            faq_candidate=True,
            faq_candidate_id=23,
            faq_canonical_question="民宿是否提供停车位？",
            faq_category="停车",
        )


class RegistryStub:
    """提供固定 revision 的单请求租约。"""

    def __init__(self, assistant: AssistantStub) -> None:
        """保存调试 assistant。"""
        self.bundle = SimpleNamespace(revision=7, debug_assistant=assistant)
        self.acquire_count = 0

    @asynccontextmanager
    async def acquire(self):
        """记录每次 preview 只获取一个租约。"""
        self.acquire_count += 1
        yield self.bundle


class PropertyStub:
    """只返回后台允许选择的房源安全投影。"""

    async def get_debug_property(self, property_id: int):
        """仅编号 11 有效。"""
        if property_id != 11:
            return None
        return SimpleNamespace(id=11, title="江汉路一号房")

    async def list_debug_room_numbers(self) -> frozenset[str]:
        """只有 301 是启用房源的房号。"""
        return frozenset({"301"})


class AuditStub:
    """收集不含原文的安全审计。"""

    def __init__(self) -> None:
        """初始化审计记录。"""
        self.items: list[dict[str, object]] = []

    async def record_debug_preview(self, **details: object) -> None:
        """保存服务提交的最小元数据。"""
        self.items.append(details)


class FailingAuditStub(AuditStub):
    """模拟安全审计存储故障。"""

    async def record_debug_preview(self, **details: object) -> None:
        """抛出携敏感正文异常，主结果不得被覆盖。"""
        raise RuntimeError("audit-raw-secret")


class CancelledAssistant:
    """模拟请求在模型调用期间被取消。"""

    async def respond(self, **kwargs: object) -> AssistantDecision:
        """抛出取消信号，finally 仍应尝试最小审计。"""
        raise asyncio.CancelledError


def command(*, room: int = 11, start: date = date(2026, 8, 12)) -> DebugPreviewCommand:
    """构造合法武汉日期范围的调试命令。"""
    return DebugPreviewCommand(
        actor_employee_id=1,
        admin_id=1,
        question="明天有房吗？",
        language=Language.ZH,
        property_id=room,
        check_in_date=start,
        check_out_date=date.fromordinal(start.toordinal() + 1),
    )


@pytest.mark.asyncio
async def test_preview_returns_safe_fields_and_uses_one_revision_lease() -> None:
    """调试结果应完整，且审计只保存哈希、长度和工具名。"""
    assistant = AssistantStub()
    registry = RegistryStub(assistant)
    audit = AuditStub()
    service = AdminDebugService(
        registry=registry,
        properties=PropertyStub(),
        audits=audit,
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: date(2026, 8, 11),
    )

    result = await service.preview(command())

    assert result.reply_text == "回复-江汉路一号房"
    assert result.guest_messages == ("回复-江汉路一号房",)
    assert result.intent == "availability_query"
    assert result.confidence == 0.91
    assert result.knowledge_gap is True
    assert result.tool_trace[0].name == "search_availability"
    assert result.selected_property_title == "江汉路一号房"
    assert result.check_in_date == date(2026, 8, 12)
    assert result.staff_confirmation_required is True
    assert result.staff_confirmation_label == "房态结果需人工确认"
    assert result.task_suggestion_type_label is None
    assert result.faq_candidate is True
    assert result.faq_candidate_id == 23
    assert result.revision == 7
    assert result.echoed_question == "明天有房吗？"
    assert result.input_redacted is False
    # 白名单视图不得携带模型草稿或自由文本（知识缺口主题、FAQ 标准问题与分类、原因原文）。
    rendered = repr(result)
    for raw in ("parking", "民宿是否提供停车位", "停车", "availability_result_confirmation"):
        assert raw not in rendered
    assert registry.acquire_count == 1
    assert len(audit.items) == 1
    serialized = repr(audit.items[0])
    assert "明天有房吗" not in serialized
    assert "回复-江汉路" not in serialized
    assert "question_hash" in audit.items[0]
    assert audit.items[0]["question_length"] == 6
    assert audit.items[0]["tool_names"] == ["search_availability"]
    assert "民宿是否提供停车位" not in repr(audit.items[0])


@pytest.mark.asyncio
async def test_concurrent_previews_keep_trace_and_context_isolated() -> None:
    """共享生产 assistant 的并发调试请求不得串联房间、日期或 trace。"""
    assistant = AssistantStub(wait_for_two=True)
    service = AdminDebugService(
        registry=RegistryStub(assistant),
        properties=PropertyStub(),
        audits=AuditStub(),
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: date(2026, 8, 11),
    )

    first, second = await asyncio.gather(
        service.preview(command(start=date(2026, 8, 12))),
        service.preview(command(start=date(2026, 8, 20))),
    )

    assert first.tool_trace is not second.tool_trace
    assert first.tool_trace[0].check_in_date == date(2026, 8, 12)
    assert second.tool_trace[0].check_in_date == date(2026, 8, 20)
    for call in assistant.calls:
        assert call["messages"] == [{"role": "user", "content": "明天有房吗？"}]


@pytest.mark.asyncio
async def test_preview_rejects_invalid_room_date_range_and_rate_limit() -> None:
    """服务端拒绝未知房间、过期/过长日期以及管理员超限请求。"""
    assistant = AssistantStub()
    service = AdminDebugService(
        registry=RegistryStub(assistant),
        properties=PropertyStub(),
        audits=AuditStub(),
        limiter=AdminDebugRateLimiter(limit=1),
        local_date_provider=lambda: date(2026, 8, 11),
    )

    with pytest.raises(DebugPreviewInputError):
        await service.preview(command(room=999))
    with pytest.raises(DebugPreviewInputError):
        await service.preview(command(start=date(2026, 8, 10)))
    with pytest.raises(DebugPreviewInputError):
        await service.preview(
            DebugPreviewCommand(
                actor_employee_id=1,
                admin_id=1,
                question="有房吗",
                language=Language.ZH,
                property_id=11,
                check_in_date=date(2026, 8, 12),
                check_out_date=date(2026, 9, 12),
            )
        )

    await service.preview(command())
    with pytest.raises(DebugPreviewRateLimitError):
        await service.preview(command())


@pytest.mark.asyncio
async def test_audit_failure_does_not_override_success_and_cancel_is_audited() -> None:
    """审计故障不覆盖结果；模型取消仍写失败元数据且不保存原文。"""
    assistant = AssistantStub()
    service = AdminDebugService(
        registry=RegistryStub(assistant),
        properties=PropertyStub(),
        audits=FailingAuditStub(),
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: date(2026, 8, 11),
    )
    result = await service.preview(command())
    assert result.intent == "availability_query"

    audit = AuditStub()
    cancelled_registry = RegistryStub(assistant)
    cancelled_registry.bundle.debug_assistant = CancelledAssistant()
    cancelled = AdminDebugService(
        registry=cancelled_registry,
        properties=PropertyStub(),
        audits=audit,
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: date(2026, 8, 11),
    )
    with pytest.raises(asyncio.CancelledError):
        await cancelled.preview(command())
    assert audit.items[0]["succeeded"] is False
    assert "明天有房吗" not in repr(audit.items)


@pytest.mark.asyncio
async def test_service_normalizes_hostile_intent_and_tool_names_before_audit() -> None:
    """服务层先把敌对机器码降级，并按固定白名单顺序去重工具名。"""

    class HostileAssistant:
        """模拟被污染的模型 intent 与 trace 名称。"""

        async def respond(self, **kwargs: object) -> AssistantDecision:
            """写入乱序、重复和携敏感片段的工具轨迹。"""
            sink = kwargs["tool_trace_sink"]
            for name in (
                "search_reference_price",
                "UID-13800138000?token=secret",
                "list_properties",
                "search_reference_price",
                "tourism_search",
                "search_availability",
            ):
                sink(
                    SimpleNamespace(
                        name=name,
                        succeeded=True,
                        duration_ms=1,
                        check_in_date=None,
                        check_out_date=None,
                    )
                )
            return AssistantDecision(
                reply_text="本次原始模拟回复仍正常显示",
                language=Language.ZH,
                intent="UID_13800138000?token=secret",
                confidence=0.5,
            )

    assistant = AssistantStub()
    registry = RegistryStub(assistant)
    registry.bundle.debug_assistant = HostileAssistant()
    audit = AuditStub()
    service = AdminDebugService(
        registry=registry,
        properties=PropertyStub(),
        audits=audit,
        limiter=AdminDebugRateLimiter(limit=10),
        local_date_provider=lambda: date(2026, 8, 11),
    )

    result = await service.preview(command())

    assert result.reply_text == "本次原始模拟回复仍正常显示"
    assert result.intent == "unknown"
    assert audit.items[0]["intent"] == "unknown"
    assert audit.items[0]["tool_names"] == [
        "list_properties",
        "search_availability",
        "search_reference_price",
        "tourism_search",
    ]
    serialized = repr(audit.items[0])
    for secret in ("13800138000", "UID", "token=", "secret"):
        assert secret not in serialized


@pytest.mark.asyncio
async def test_preview_exposes_evidence_and_simulates_action_without_claiming_success():
    """调试使用已验证分项及最终排版，动作仅展示模拟结果，不伪造登记成功。"""
    from homestay_bot.domain.enums import BusinessTaskType
    from homestay_bot.integrations.deepseek_client import TaskSuggestion
    from homestay_bot.services.reply_plan import ReplyEvidence, ReplyPart

    part = ReplyPart(
        question="早餐",
        status="grounded",
        text="早餐7:00供应，需提前预约。",
        evidence=(
            ReplyEvidence(
                source_kind="knowledge", source_id="101", fetched_at=datetime.now(UTC)
            ),
        ),
    )

    class PlannedAssistant:
        async def respond(self, **kwargs):
            """故意提供与分项冲突的聚合正文，预览只能采用事实分项。"""
            return AssistantDecision(
                reply_text="错误聚合回复",
                language=Language.ZH,
                intent="room_service",
                confidence=1,
                reply_parts=[part],
                task_suggestion=TaskSuggestion(
                    task_type=BusinessTaskType.SUPPLIES, description="补水"
                ),
            )

    audit = AuditStub()
    service = AdminDebugService(
        registry=RegistryStub(PlannedAssistant()),
        properties=PropertyStub(),
        audits=audit,
        limiter=AdminDebugRateLimiter(),
        local_date_provider=lambda: date(2026, 8, 11),
    )
    result = await service.preview(
        DebugPreviewCommand(actor_employee_id=1, admin_id=1, question="早餐几点？请帮我补水")
    )
    assert part.text in result.reply_text
    assert "错误聚合回复" not in result.reply_text
    assert [ref.source_ref for ref in result.evidence_refs] == ["审核知识 #101"]
    assert result.task_suggestion_type_label == "补充用品"
    assert "补水" not in repr(result.task_suggestion_type_label)
    assert "模拟" in result.simulated_action
    assert "已登记" not in result.reply_text
    assert result.guest_messages == (result.reply_text,)


# ---------------------------------------------------------------------------
# 调试台一期：模拟客户态、入模/出站脱敏与白名单诊断投影
# ---------------------------------------------------------------------------

_TODAY = date(2026, 8, 11)


class CapturingAssistant:
    """记录每次调用参数，并按需回放阶段耗时与固定决定。"""

    def __init__(self, decision: AssistantDecision | None = None) -> None:
        """保存要返回的决定。"""
        self.calls: list[dict[str, object]] = []
        self.decision = decision or AssistantDecision(
            reply_text="好的，已为您记录。", language=Language.ZH, intent="faq", confidence=0.8
        )
        self.stages: list[tuple[str, int]] = []

    async def respond(self, **kwargs: object) -> AssistantDecision:
        """记录调用并回放阶段耗时。"""
        self.calls.append(kwargs)
        sink = kwargs.get("stage_timing_sink")
        for name, duration in self.stages:
            sink(name, duration)  # type: ignore[operator]
        return self.decision


def build_service(
    assistant: object, *, limit: int = 10, audit: AuditStub | None = None
) -> AdminDebugService:
    """装配使用固定武汉今日的调试服务。"""
    registry = RegistryStub(AssistantStub())
    registry.bundle.debug_assistant = assistant
    return AdminDebugService(
        registry=registry,
        properties=PropertyStub(),
        audits=audit or AuditStub(),
        limiter=AdminDebugRateLimiter(limit=limit),
        local_date_provider=lambda: _TODAY,
    )


def mode_command(mode, *, room=11, start=None, end=None, question="几点可以入住？"):
    """构造指定客户态的调试命令。"""
    from homestay_bot.services.admin_debug_service import DebugCustomerMode

    return DebugPreviewCommand(
        actor_employee_id=1,
        admin_id=1,
        question=question,
        property_id=room,
        check_in_date=start,
        check_out_date=end,
        customer_mode=DebugCustomerMode(mode),
    )


@pytest.mark.asyncio
async def test_customer_mode_blank_in_house_and_repair_build_matching_contexts() -> None:
    """三种客户态由服务端组装，request_context 与 confirmed_stay 房源日期完全一致。"""
    assistant = CapturingAssistant()
    service = build_service(assistant)

    blank = await service.preview(
        mode_command("blank", start=date(2026, 8, 12), end=date(2026, 8, 13))
    )
    in_house = await service.preview(mode_command("in_house"))
    repair = await service.preview(
        mode_command("in_house_repair", start=date(2026, 8, 11), end=date(2026, 8, 14))
    )

    blank_call, house_call, repair_call = assistant.calls
    assert blank_call["customer_context"] is None
    assert blank.customer_mode_label == "空白新客"
    for call, start, end in (
        (house_call, date(2026, 8, 11), date(2026, 8, 12)),
        (repair_call, date(2026, 8, 11), date(2026, 8, 14)),
    ):
        request = call["request_context"]
        stay = call["customer_context"].confirmed_stay
        assert (request.property_id, request.property_title) == (11, "江汉路一号房")
        assert (request.check_in_date, request.check_out_date) == (start, end)
        assert stay == {
            "status": "confirmed",
            "property_id": 11,
            "property_title": "江汉路一号房",
            "check_in_date": start.isoformat(),
            "check_out_date": end.isoformat(),
            "simulated": True,
        }
    assert house_call["customer_context"].open_tasks == []
    assert repair_call["customer_context"].open_tasks == [
        {
            "task_type": "maintenance",
            "status": "in_progress",
            "property_id": 11,
            "service_date": "2026-08-11",
            "source": "simulated_debug",
        }
    ]
    # 页面展示的是模拟住宿日期：在住态默认值必须回传，便于与工具实查日期区分。
    assert (in_house.check_in_date, in_house.check_out_date) == (
        date(2026, 8, 11),
        date(2026, 8, 12),
    )
    assert in_house.customer_mode_label == "模拟在住"
    assert repair.customer_mode_label == "模拟在住且报修中"


@pytest.mark.asyncio
async def test_in_house_mode_requires_enabled_property_and_defaults_wuhan_dates_without_burning_quota(  # noqa: E501
) -> None:
    """在住态缺房、停用房、单边日期或越界都在限频前拒绝，不调模型、不写审计。"""
    assistant = CapturingAssistant()
    audit = AuditStub()
    service = build_service(assistant, limit=1, audit=audit)

    rejected = (
        mode_command("in_house", room=None),
        mode_command("in_house_repair", room=None),
        mode_command("in_house", room=999),
        mode_command("in_house", start=date(2026, 8, 12)),
        mode_command("in_house_repair", start=date(2026, 8, 10), end=date(2026, 8, 12)),
        mode_command("in_house", start=date(2026, 8, 12), end=date(2026, 9, 20)),
    )
    for item in rejected:
        with pytest.raises(DebugPreviewInputError):
            await service.preview(item)
    assert assistant.calls == []
    assert audit.items == []

    # 唯一一次额度仍在：合法在住请求成功，默认武汉今住明退。
    result = await service.preview(mode_command("in_house"))
    assert (result.check_in_date, result.check_out_date) == (_TODAY, date(2026, 8, 12))
    with pytest.raises(DebugPreviewRateLimitError):
        await service.preview(mode_command("in_house"))


@pytest.mark.asyncio
async def test_debug_input_sanitization_continuation_first_compound_surname_and_rejects() -> None:
    """姓名续接优先切分、四字复姓与凭据赋值被遮盖；歧义或纯敏感输入拒绝入模且不扣额度。"""
    accepted = {
        "我叫张三想订，今晚有房吗？": "[姓名已隐藏]想订，今晚有房吗？",
        "我叫张三想订房": "[姓名已隐藏]想订房",
        "我叫张三能否停车？": "[姓名已隐藏]能否停车？",
        "我叫欧阳小明请问几点入住？": "[姓名已隐藏]请问几点入住？",
        "我叫欧阳小明，几点入住？": "[姓名已隐藏]，几点入住？",
        "门锁密码是春风十里，对吗？": "[门锁口令已过滤]，对吗？",
        "门锁密码：123456，怎么开门？": "[门锁密码已过滤]，怎么开门？",
        "我手机13800138000，几点入住？": "我手机[手机号已脱敏]，几点入住？",
        # 普通询问不是凭据赋值，必须原样入模。
        "门锁密码是多少？": "门锁密码是多少？",
        "入住指南怎么获取？": "入住指南怎么获取？",
        "门锁密码怎么拿？": "门锁密码怎么拿？",
        "需要填姓名吗？": "需要填姓名吗？",
        "[备注] 几点退房？": "[备注] 几点退房？",
    }
    rejected = (
        "我叫张三来看，有房吗？",
        "我叫Tom，几点入住？",
        "13800138000",
        "门锁密码是春风十里",
        "我叫张三",
    )
    assistant = CapturingAssistant()
    audit = AuditStub()
    service = build_service(assistant, limit=len(accepted), audit=audit)

    for question in rejected:
        with pytest.raises(DebugPreviewInputError):
            await service.preview(
                DebugPreviewCommand(actor_employee_id=1, admin_id=1, question=question)
            )
    assert assistant.calls == []
    assert audit.items == []

    for question, expected in accepted.items():
        result = await service.preview(
            DebugPreviewCommand(actor_employee_id=1, admin_id=1, question=question)
        )
        sent = assistant.calls[-1]["messages"]
        assert sent == [{"role": "user", "content": expected}], question
        assert result.input_redacted is (expected != question)
        assert result.echoed_question == expected
    # 额度恰好用完：拒绝入模的请求没有消耗任何一次。
    assert len(assistant.calls) == len(accepted)
    for item in audit.items:
        assert "张三" not in repr(item)
        assert "13800138000" not in repr(item)


# 凭据值带空格：赋值规则只吞第一段，值为后续片段（必须既不入模也不出站）。
_SPACED_CREDENTIALS = {
    "门锁密码是 1234 5678，几点能入住？": "5678",
    "门锁密码：12 34 56，几点入住": "34 56",
    "门锁密码是 8 8 8 8": "8 8 8",
    "验证码是 3 4 5 6，帮我看下订单": "4 5 6",
    "wifi密码: abc 123 有房吗": "123",
    "房门密码为 春风 十里": "十里",
    # 换行与全角括号分隔同样是续接，不能只认空格和半角标点。
    "门锁密码是 1234\n5678，几点入住": "5678",
    "门锁密码是 1234（5678）": "（5678",
}


@pytest.mark.asyncio
async def test_spaced_credential_values_fail_closed_on_input_and_hide_whole_outbound_segment(
) -> None:
    """带空格的门锁密码、验证码、WiFi 与中文口令：入模拒绝且零调用零扣额，出站整段隐藏。"""
    assistant = CapturingAssistant()
    audit = AuditStub()
    normal = (
        "门锁密码怎么获取？",
        "入住指南怎么获取？",
        "14:00 可以入住吗？",
        "门锁密码怎么获取？\n几点入住？",
        "几点退房？（中午前）\n停车场在哪？",
    )
    service = build_service(assistant, limit=len(normal) + 1, audit=audit)
    for question in _SPACED_CREDENTIALS:
        with pytest.raises(DebugPreviewInputError):
            await service.preview(
                DebugPreviewCommand(actor_employee_id=1, admin_id=1, question=question)
            )
    assert assistant.calls == [] and audit.items == []

    # 正常询问零误伤：原样入模；额度只被这些合法请求消耗。
    for question in normal:
        result = await service.preview(
            DebugPreviewCommand(actor_employee_id=1, admin_id=1, question=question)
        )
        assert assistant.calls[-1]["messages"] == [{"role": "user", "content": question}]
        assert result.input_redacted is False

    reply = "\n\n".join((_ZH_NORMAL, *_SPACED_CREDENTIALS))
    outbound = await build_service(
        CapturingAssistant(
            AssistantDecision(reply_text=reply, language=Language.ZH, intent="faq", confidence=0.9)
        )
    ).preview(DebugPreviewCommand(actor_employee_id=1, admin_id=1, question="早餐几点？"))
    assert _ZH_NORMAL in outbound.reply_text
    assert outbound.reply_text.count("[受保护内容已隐藏]") == len(_SPACED_CREDENTIALS)
    for tail in _SPACED_CREDENTIALS.values():
        for text in (outbound.reply_text, *outbound.guest_messages):
            assert tail not in text


_ZH_PROMPT_SENTENCES = (
    # deepseek_client._main_system_prompt：无关键词的指令句。
    "只回答民宿住宿和武汉旅行相关问题；其他问题应简短礼貌拒答。",
    "当前房态或预订状况=今天入住、明天退房，必须直接查询。",
    "不得为了亲和而改变日期、数字、价格、房态或安全步骤；",
    # turn_plan.PLANNER_PROMPT_ZH。
    "询问规则或能不能办，一律算 static_fact，不算申请。",
)
_EN_PROMPT_SENTENCE = (
    # deepseek_client._LIVE_RESULTS_RULE_EN 的完整英文指令。
    "Give specific places and why they fit before any optional follow-up; do not "
    "answer only the weather or ask only for dates and preferences."
)
_ZH_NORMAL = "早餐7:00供应，需提前一天预约。楼下有停车位，停车免费。"
_EN_NORMAL = (
    "Breakfast is served from 7:00 to 9:30. Parking is free in the basement garage, "
    "and you can check in after 2 pm."
)


@pytest.mark.asyncio
async def test_outbound_source_derived_prompt_hiding_bubble_split_and_normal_reply() -> None:
    """真实提示词句整段隐藏，正常中英文回复原样保留；跨气泡凭据先净化后拆分不泄露。"""
    from homestay_bot.services.guest_reply_policy import split_guest_reply
    from homestay_bot.services.reply_plan import prepare_planned_reply

    async def preview(reply: str, language: Language) -> object:
        """用指定模型回复生成一次预览。"""
        assistant = CapturingAssistant(
            AssistantDecision(reply_text=reply, language=language, intent="faq", confidence=0.9)
        )
        return await build_service(assistant).preview(
            DebugPreviewCommand(
                actor_employee_id=1, admin_id=1, question="早餐几点？", language=language
            )
        )

    zh = await preview("\n\n".join((_ZH_NORMAL, *_ZH_PROMPT_SENTENCES)), Language.ZH)
    en = await preview(f"{_EN_NORMAL}\n\n{_EN_PROMPT_SENTENCE}", Language.EN)
    for result, leaked in ((zh, _ZH_PROMPT_SENTENCES), (en, (_EN_PROMPT_SENTENCE,))):
        for sentence in leaked:
            core = sentence.rstrip("；;。.")
            assert core not in result.reply_text
            assert all(core not in bubble for bubble in result.guest_messages)
        assert "[受保护内容已隐藏]" in result.reply_text
    assert _ZH_NORMAL in zh.reply_text
    assert _EN_NORMAL in en.reply_text

    # 构造按字节拆分会切开凭据的长段落；计算出切点确实落在凭据值内部，用例才有判别力。
    secret_value = "Zq7Xw9Kp3Lm"
    secret = f"门锁密码：{secret_value}"
    # 选取朴素切分后第二段以 ≥4 个字符的凭据后缀开头的长度：这段后缀脱离了「门锁密码」
    # 标签，若先拆后净化就无法识别，必然泄露。
    long_reply = leaked_tail = None
    for filler in range(560, 640):
        candidate = "房" * filler + secret + "房" * 300
        prepared = prepare_planned_reply(
            (), fallback=candidate, language=Language.ZH, question="早餐几点？"
        )
        naive = split_guest_reply(prepared, Language.ZH)
        heads = [re.sub(r"^（\d+/\d+）", "", part) for part in naive[1:]]
        tails = [
            secret_value[cut:]
            for cut in range(1, len(secret_value) - 3)
            for head in heads
            if head.startswith(secret_value[cut:])
        ]
        if len(naive) > 1 and tails:
            long_reply, leaked_tail = candidate, tails[0]
            break
    assert long_reply is not None and leaked_tail is not None
    split = await preview(long_reply, Language.ZH)
    assert len(split.guest_messages) >= 2
    for text in (split.reply_text, *split.guest_messages):
        for fragment in (secret_value, leaked_tail):
            assert fragment not in text


@pytest.mark.asyncio
async def test_diagnostic_projection_uses_source_semantics_and_blocks_regex_passing_hostile_ids(
) -> None:
    """来源编号按语义投影；工具与公开来源只发序号；房号须绑定启用房源；阶段保序截断。"""
    from homestay_bot.services.item_coverage import GapUnit
    from homestay_bot.services.reply_plan import ReplyEvidence, ReplyPart
    from homestay_bot.services.turn_plan import PlanItem, PlanOutcome, TurnPlan

    now = datetime.now(UTC)

    def evidence(kind: str, source_id: str) -> ReplyEvidence:
        """构造一条指定来源的依据。"""
        return ReplyEvidence(
            source_kind=kind, source_id=source_id, fetched_at=now, property_id=11,
            target_date=date(2026, 8, 12), conditions=("CONDITION-SECRET",),
        )

    part = ReplyPart(
        question="PART-QUESTION-SECRET",
        status="grounded",
        text="早餐7:00供应。",
        evidence=(
            evidence("knowledge", "101"),
            evidence("knowledge", "101"),
            evidence("knowledge", "-11"),
            evidence("knowledge", "abc-hostile"),
            evidence("knowledge", "99999999999999999999"),
            evidence("availability", "call_8f3a"),
            evidence("availability", "1234"),
            evidence("public", "https://t.cn/x"),
            evidence("public", "5678"),
            evidence("task", "4242"),
        ),
    )
    plan = PlanOutcome(
        status="ok",
        source_sha256="0" * 64,
        plan=TurnPlan(
            source_sha256="0" * 64,
            items=(
                PlanItem(
                    id=1, kind="facility_fault", quote="QUOTE-SECRET", start=0,
                    question="QUESTION-SECRET", subject="SUBJECT-SECRET",
                    target_room="301", risk="current_hazard:fire",
                ),
                PlanItem(id=2, kind="stay_query", quote="Q2", start=5, target_room="8888"),
            ),
        ),
    )
    decision = AssistantDecision(
        reply_text="早餐7:00供应。",
        language=Language.ZH,
        intent="faq",
        confidence=0.7,
        handoff_reason="emergency:fire",
        reply_parts=[part],
        turn_plan=plan,
        gap_units=[
            GapUnit(unit_id="1:0-5", item_id=1, text="GAP-SECRET", reason="knowledge_missing"),
            GapUnit(unit_id="x;drop", item_id=2, text="GAP2-SECRET", reason="conflict"),
        ],
    )
    assistant = CapturingAssistant(decision)
    assistant.stages = [
        ("plan", 100),
        ("tool:evil", 5),
        ("unknown_stage", 7),
        ("tool:search_availability", 50),
        ("main_call", 300),
        *[("refine", 1)] * 40,
    ]
    result = await build_service(assistant).preview(
        DebugPreviewCommand(actor_employee_id=1, admin_id=1, question="早餐几点？")
    )

    assert [ref.source_ref for ref in result.evidence_refs] == [
        "审核知识 #101",
        "房源资料卡 #11",
        "知识来源 #1",
        "知识来源 #2",
        "房态查询 #1",
        "房态查询 #2",
        "公开来源 #1",
        "公开来源 #2",
        "任务登记 #1",
    ]
    assert [item.target_room for item in result.plan_summary.items] == ["301", None]
    assert result.plan_summary.items[0].risk_label == "现实危险：火灾"
    assert [gap.unit_id for gap in result.gap_summaries] == ["1:0-5"]
    assert result.handoff_label == "紧急事件：火灾"
    assert len(result.stage_timings) == 32
    assert [stage.name for stage in result.stage_timings[:3]] == [
        "plan",
        "tool:search_availability",
        "main_call",
    ]
    assert all(0 <= stage.share_pct <= 100 for stage in result.stage_timings)
    assert result.total_stage_ms == 100 + 300 + 29
    rendered = repr(result)
    for secret in (
        "call_8f3a", "t.cn", "1234", "5678", "4242", "abc-hostile", "8888", "QUOTE-SECRET",
        "QUESTION-SECRET", "SUBJECT-SECRET", "GAP-SECRET", "GAP2-SECRET", "CONDITION-SECRET",
        "PART-QUESTION-SECRET", "tool:evil", "unknown_stage",
    ):
        assert secret not in rendered


def test_normalize_debug_intent_accepts_business_codes_and_rejects_arbitrary_ascii() -> None:
    """业务交易分类保留；满足旧 ASCII 形状的任意码与非字符串一律降级。"""
    from homestay_bot.services.admin_debug_service import normalize_debug_intent

    for code in ("booking", "booking_confirmed", "cancellation", "payment", "order", "faq"):
        assert normalize_debug_intent(f" {code} ") == code
    for hostile in ("arbitrary_code", "uid_13800138000", "drop_table", None, 7):
        assert normalize_debug_intent(hostile) == "unknown"
