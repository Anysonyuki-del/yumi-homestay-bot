"""紧急情况后续的固定处置答复：按生产方式装配，覆盖接管审计读取与「紧急处置」知识。

用 SQLite 文件库；出站只登记到事务 outbox，不访问企业微信。
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from homestay_bot.application import TransactionalOutboxWeCom
from homestay_bot.domain.enums import ConversationMode, MessageOrigin
from homestay_bot.domain.models import (
    Base,
    Conversation,
    Customer,
    Job,
    KnowledgeEntry,
    PropertyProfile,
    StayOrder,
)
from homestay_bot.repositories.context import SQLAlchemyContextRepository
from homestay_bot.repositories.conversations import (
    SQLAlchemyConversationRepository,
    SQLAlchemyMessageRepository,
)
from homestay_bot.repositories.knowledge import SQLAlchemyKnowledgeRepository
from homestay_bot.repositories.operations import SQLAlchemyOperationsRepository
from homestay_bot.services.conversation_service import ConversationService
from homestay_bot.services.emergency_service import EmergencyService
from homestay_bot.services.message_service import IncomingMessage, MessageService


class _NoModel:
    """紧急后续不得调用模型：被调用即让测试失败。"""

    async def respond(self, **_kwargs):
        """意外调用。"""
        raise AssertionError("紧急后续不应调用模型")


async def _factory(tmp_path):
    """建库并写入一条启用的「紧急处置」审核知识（虚构）。"""
    # 会话关闭时释放 SQLite 线程，避免跨测试事件循环持有文件连接。
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'emergency.db'}", poolclass=NullPool,
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(
            KnowledgeEntry(
                scope="global",
                category="紧急处置",
                question_zh="闻到燃气味怎么办？",
                answer_zh="燃气总阀在一楼厨房门后，请立即开窗通风并到院子等候。",
                question_en="What if I smell gas?",
                answer_en="Open the windows and wait in the courtyard.",
                keywords=["gas", "燃气"],
                is_enabled=True,
            )
        )
        await session.commit()
    return factory


async def _handle(factory, msgid: str, content: str, kind: str = "text") -> None:
    """按生产装配处理一条客人消息，业务与出站登记同一事务提交。"""
    async with factory() as session:
        service = ConversationService(
            conversations=SQLAlchemyConversationRepository(session),
            messages=MessageService(SQLAlchemyMessageRepository(session)),
            assistant=_NoModel(),
            customer_context=SQLAlchemyContextRepository(session),
            emergency_service=EmergencyService(),
            wecom=TransactionalOutboxWeCom(
                session, source_message_id=msgid, source_guest_message_id=msgid
            ),
            agent_id=1,
            duty_employee_userids=["duty-1"],
            audit_events=SQLAlchemyOperationsRepository(session),
            emergency_knowledge=SQLAlchemyKnowledgeRepository(session),
        )
        await service.handle_message(
            IncomingMessage(
                msgid=msgid,
                open_kfid="wk-em",
                external_userid="wm-em",
                origin=MessageOrigin.GUEST,
                msgtype=kind,
                content=content,
                sent_at=datetime.now(UTC),
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_follow_up_uses_reviewed_emergency_knowledge_in_production_wiring(tmp_path) -> None:
    """燃气紧急后问「我们现在该怎么办」：取审核知识原文作答、带过时豁免、再次通知员工。"""
    factory = await _factory(tmp_path)

    await _handle(factory, "gas-1", "房间里燃气味好重")
    await _handle(factory, "again", "转人工")
    await _handle(factory, "photo", "", "image")
    await _handle(factory, "gas-2", "我们现在该怎么办")

    async with factory() as session:
        conversation = await session.scalar(select(Conversation))
        jobs = list(await session.scalars(select(Job).order_by(Job.id)))
        operations = SQLAlchemyOperationsRepository(session)
        future = datetime.now(UTC) + timedelta(minutes=6)
        assert not await operations.release_conversation(
            conversation.id, now=future, automatic=True
        )
        assert conversation.mode is ConversationMode.HUMAN_ACTIVE
        assert await operations.release_conversation(conversation.id, now=future)
        assert await operations.latest_handoff_reason(conversation.id) is None
        await session.commit()
    await _handle(factory, "ordinary", "转人工")
    async with factory() as session:
        assert await SQLAlchemyOperationsRepository(session).release_conversation(
            conversation.id, now=future, automatic=True
        )
    guest = [job.payload for job in jobs if job.job_type == "wecom_send_text"]
    # 员工通知是转人工按钮卡片（1.58.0），卡片标题即通知原因。
    internal = [job.payload for job in jobs if job.job_type == "wecom_send_handoff_card"]
    assert "燃气总阀在一楼厨房门后" in guest[-1]["content"]
    assert guest[-1]["stale_exempt"] is True
    assert len(internal) == 4
    assert not internal[-1]["card"]["footer"]
    assert "正在处理" not in guest[-1]["content"]
    assert "紧急情况后续" in internal[-1]["card"]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [True, False])
async def test_emergency_knowledge_is_scoped_and_conflicts_fall_back(tmp_path, reverse):
    """唯一当前住宿优先，过期和别房无效，同级冲突回固定提示。"""
    factory = await _factory(tmp_path)
    await _handle(factory, "gas", "房间里燃气味好重")
    today = datetime.now(UTC).date()
    async with factory() as session:
        conversation = await session.scalar(select(Conversation))
        session.add(Customer(id=1, display_name="合成客人"))
        session.add_all([PropertyProfile(id=i, title=str(i)) for i in (1, 2)])
        await session.flush()
        conversation.customer_id = 1
        session.add(StayOrder(
            hostex_reservation_code="r", stay_code="s", customer_id=1, property_id=1,
            check_in_date=today, check_out_date=today + timedelta(days=3), status="confirmed",
        ))
        rows = [(2, "别房", None), (1, "过期", today - timedelta(days=1)), (1, "本房", None)]
        for room, answer, until in reversed(rows) if reverse else rows:
            session.add(KnowledgeEntry(
                scope="property", property_id=room, valid_until=until, category="紧急处置",
                question_zh=answer, answer_zh=answer, question_en=answer, answer_en=answer,
                keywords=["gas"], is_enabled=True,
            ))
        await session.commit()
    await _handle(factory, "ask", "我们现在该怎么办")
    async with factory() as session:
        latest = select(Job).where(Job.job_type == "wecom_send_text").order_by(Job.id.desc())
        assert (await session.scalar(latest)).payload["content"].startswith("本房")
        session.add(KnowledgeEntry(
            scope="property", property_id=1, category="紧急处置", question_zh="冲突",
            answer_zh="冲突", question_en="conflict", answer_en="conflict",
            keywords=["gas"], is_enabled=True,
        ))
        await session.commit()
    await _handle(factory, "repeat", "我们现在该怎么办")
    async with factory() as session:
        text = (await session.scalar(latest)).payload["content"]
        assert "开窗通风" in text and "本房" not in text and "一楼厨房" not in text
