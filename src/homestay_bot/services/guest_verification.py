"""只在需要转交核对订单时收集最小资料；明文存任务，不自动绑定订单。"""

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from homestay_bot.domain.enums import BusinessTaskType, Language
from homestay_bot.domain.models import BusinessTask, Conversation, Message, StayOrder
from homestay_bot.domain.stay_status import is_excluded_stay_status
from homestay_bot.repositories.operations import SQLAlchemyOperationsRepository
from homestay_bot.services.answer_policy import is_policy_inquiry, mentions_homestay_topic
from homestay_bot.services.message_service import IncomingMessage

VERIFICATION_PLACEHOLDER = "[核对信息已转交管家]"


def verification_prompt(language: Language) -> str:
    """只提供两种核对方式，不索要完整手机号或身份证。"""
    return (
        "To ask the host to verify your booking, please send either your order number, "
        "or the last four digits of the booking phone number and the booking name."
        if language is Language.EN
        else "需要请管家核对订单，请提供二选一：订单号，或预订手机号后4位加预订人姓名。"
    )


class GuestVerificationService:
    """复用任务与会话事务，不把客人自报资料作为订单归属依据。"""

    def __init__(self, session: AsyncSession) -> None:
        """使用调用方事务保存任务与模型隔离标记。"""
        self._session = session

    async def handle(
        self,
        conversation: Conversation,
        message: IncomingMessage,
    ) -> tuple[int, str] | None:
        """先处理已索要资料的回复，再判断是否需要新建核对请求。"""
        if conversation.customer_id is None:
            return None
        # 调用方已持会话活动锁；不要为普通咨询锁住该客人的历史任务。
        tasks = list(
            (
                await self._session.scalars(
                    select(BusinessTask)
                    .where(
                        BusinessTask.customer_id == conversation.customer_id,
                        BusinessTask.verification_data.is_not(None),
                    )
                    .order_by(BusinessTask.id.desc())
                )
            ).all()
        )
        pending = next(
            (
                task
                for task in tasks
                if (task.verification_data or {}).get("conversation_id") == conversation.id
                and (task.verification_data or {}).get("status") == "awaiting"
                and str(task.status) not in {"completed", "cancelled", "expired"}
            ),
            None,
        )
        text = message.content.strip()
        # 裸资料只在本会话待核验期间识别，避免把普通短答和四位尾号当成订单。
        order = re.search(
            r"(?:订单号|order\s*(?:number|no\.?|#))\s*[:：是]?\s*([A-Za-z0-9-]{4,64})",
            text, re.I,
        )
        order_number = bool(order and re.search(r"\d", order[1])) or bool(
            pending and re.fullmatch(r"(?=.*\d{4})[A-Za-z0-9-]{5,64}", text)
        )
        # 先去掉完整的尾号字段，再判断剩余内容；标签本身不能当姓名。
        suffix = re.search(
            r"(?:手机号?|电话)?(?:尾号|后[四4]位|last four)\s*[:：是]?\s*(\d{4})(?!\d)",
            text, re.I,
        )
        candidate = (text[:suffix.start()] + text[suffix.end():] if suffix else text)
        digits = re.fullmatch(r"(\d{4})(?!\d)(.*)|(.*?)(?<!\d)(\d{4})", candidate, re.S)
        if digits and not suffix:
            candidate = digits[2] or digits[3] or ""
        candidate = candidate.strip(" ，,。\n\t")
        name = re.search(
            r"(?:预[订定]人(?:姓名)?|姓名|名字|我叫|booking name|my name is)\s*[:：是]?\s*"
            r"([一-鿿]{2,8}|[A-Za-z][A-Za-z .'-]{1,39})(?=[，,。\s]|$)", candidate, re.I,
        )
        # 仅待核验会话接受无标签短名，不按姓氏白名单筛人。排除咨询、接管和日常应答。
        bare_name = (
            pending is not None
            and re.fullmatch(r"[一-鿿]{2,4}|[A-Z][a-z]+ [A-Z][a-z]+", candidate)
            and not mentions_homestay_topic(candidate)
            and not re.search(
                r"怎么|什么|可以|多少|几点|哪里|哪儿|知道|需要|谢谢|好的|收到|明白|确认|"
                r"你好|您好|在吗|请问|麻烦|还没|没事|稍后|登记|联系|尾号|姓名|名字|查一下|"
                r"人工|管家|帮忙|早餐|高铁|马桶|不亮|坏了|不用|不要|没问题|"
                r"今天|明天|后天|今晚|明晚|现在|稍等|等等|再见|对的|没错|同意|"
                r"[吗呢呀啊了吧么]|^(?:thank|can|could|please|no|yes|how|what|when)\b",
                candidate, re.I,
            )
        )
        has_name = bool(bare_name or (name and not re.search(
            r"怎么|什么|多少|哪里|可以|需要|[吗呢么]", name[1]
        )))
        has_suffix = bool(suffix or (digits and (not candidate or has_name)))
        details = order_number or has_name or has_suffix
        if pending and details:
            return await self._save_details(
                pending, conversation, message, order_number, has_suffix, has_name
            )
        needs_order = re.search(
            r"改期|退款|退钱|入住确认|我的房间号|我住的是|取消(?:我的|这笔)?订单|"
            r"(?:帮我|我要|给我|现在|线上|自助)办理入住|^办理入住[。！]?$|"
            r"(?:帮我|给我|我要|申请|我的订单|这单|这笔订单|补开).{0,10}(?:发票|开票)|"
            r"reschedul|refund|check me in|my (?:room number|invoice)|"
            r"(?:change|cancel|check|confirm|find).{0,8}my (?:booking|reservation|stay)|"
            r"(?:issue|send|request|need).{0,12}invoice|(?:help me|want to) check.in",
            text, re.I,
        )
        if not needs_order or is_policy_inquiry(text):
            return None
        orders = list(
            (
                await self._session.scalars(
                    select(StayOrder).where(
                        StayOrder.customer_id == conversation.customer_id,
                    )
                )
            ).all()
        )
        if any(not is_excluded_stay_status(order.status) for order in orders):
            return None
        if pending is None:
            repository = SQLAlchemyOperationsRepository(self._session)
            pending = await repository.create_pending_confirmation(
                customer_id=conversation.customer_id,
                source_message_id=message.msgid,
                task_type=BusinessTaskType.SPECIAL_SERVICE,
                description="客人请求管家核对订单",
            )
            pending.verification_data = {"status": "awaiting", "conversation_id": conversation.id}
            await self._session.flush()
        if details:
            return await self._save_details(
                pending, conversation, message, order_number, has_suffix, has_name
            )
        return pending.id, verification_prompt(conversation.language)

    async def _save_details(
        self,
        task: BusinessTask,
        conversation: Conversation,
        message: IncomingMessage,
        order_number: bool,
        has_suffix: bool,
        has_name: bool,
    ) -> tuple[int, str]:
        """保存人工核对原文与模型隔离标记；不查询、关联或展示任何订单。"""
        data = task.verification_data or {}
        has_suffix = has_suffix or bool(data.get("has_suffix"))
        has_name = has_name or bool(data.get("has_name"))
        complete = order_number or (has_suffix and has_name)
        task.verification_data = {
            **data,
            "has_suffix": has_suffix,
            "has_name": has_name,
            "status": "provided" if complete else "awaiting",
            "value": "\n".join(filter(None, [data.get("value"), message.content]))[-2000:],
            "message_id": message.msgid,
        }
        row = await self._session.scalar(
            select(Message).where(
                Message.conversation_id == conversation.id,
                Message.external_message_id == message.msgid,
            )
        )
        if row is not None:
            row.message_metadata = {**(row.message_metadata or {}), "verification_task_id": task.id}
        await self._session.flush()
        if not complete:
            if conversation.language is Language.EN:
                return task.id, ("Please send the booking name." if has_suffix
                                 else "Please send the last four digits of the booking phone.")
            return task.id, ("请补充预订人姓名。" if has_suffix else "请补充预订手机号后4位。")
        reply = (
            "Your details are recorded for the host to verify. "
            "Your booking has not yet been confirmed."
            if conversation.language is Language.EN
            else "核对信息已记录，待管家核实；目前尚未确认订单内容。"
        )
        return task.id, reply
