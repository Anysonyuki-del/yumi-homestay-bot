import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, BinaryIO, cast
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import InvalidToken
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from homestay_bot.config import BootstrapSettings, RuntimeEnvironmentSettings
from homestay_bot.db import create_engine, create_session_factory
from homestay_bot.domain.enums import (
    BusinessTaskType,
    ComplaintReviewStatus,
    EmployeeRole,
    JobStatus,
    KnowledgeReferralStatus,
    MessageOrigin,
    RoomOperationalStatus,
)
from homestay_bot.domain.models import (
    AdminCredential,
    AuditLog,
    BookingApproval,
    Conversation,
    Employee,
    ExternalRequest,
    Message,
    PropertyProfile,
)
from homestay_bot.domain.runtime_config import RuntimeConfigSnapshot, RuntimeConfigView
from homestay_bot.domain.schemas import ConfirmBookingCommand
from homestay_bot.domain.task_lifecycle import IDLE_RELEASE_MINUTES
from homestay_bot.integrations.hostex_client import HostexClient
from homestay_bot.integrations.tourism import WebSearchState
from homestay_bot.integrations.wechat_miniprogram import (
    WeChatMiniProgramClient,
    load_miniprogram_credentials,
)
from homestay_bot.integrations.wecom.api_client import (
    WeComApiClient,
    WeComApiError,
    WeComImageNotSent,
)
from homestay_bot.repositories.admin_credentials import (
    SQLAlchemyAdminCredentialRepository,
)
from homestay_bot.repositories.admin_csrf import SQLAlchemyAdminCsrfRepository
from homestay_bot.repositories.admin_diagnostics import (
    SafeAuditEntry,
    SQLAlchemyAdminDiagnosticsRepository,
)
from homestay_bot.repositories.approvals import (
    SQLAlchemyApprovalRepository,
    SQLAlchemyPermissionChecker,
)
from homestay_bot.repositories.complaints import SQLAlchemyComplaintRepository
from homestay_bot.repositories.context import SQLAlchemyContextRepository
from homestay_bot.repositories.conversations import (
    SQLAlchemyConversationRepository,
    SQLAlchemyMessageRepository,
)
from homestay_bot.repositories.credentials import (
    SQLAlchemyCredentialDeliveryRepository,
)
from homestay_bot.repositories.customers import SQLAlchemyCustomerRepository
from homestay_bot.repositories.employees import SQLAlchemyEmployeeRepository
from homestay_bot.repositories.faq_candidates import (
    SQLAlchemyFaqCandidateRepository,
)
from homestay_bot.repositories.jobs import GUEST_IMAGE_JOB_TYPE, SQLAlchemyJobRepository
from homestay_bot.repositories.knowledge import SQLAlchemyKnowledgeRepository
from homestay_bot.repositories.knowledge_referrals import SQLAlchemyKnowledgeReferralRepository
from homestay_bot.repositories.lifecycle_reminders import (
    SQLAlchemyLifecycleReminderRepository,
)
from homestay_bot.repositories.operations import (
    KF_SESSION_END_JOB_TYPE,
    SQLAlchemyOperationsRepository,
)
from homestay_bot.repositories.retention import SQLAlchemyRetentionRepository
from homestay_bot.repositories.runtime_config import (
    RuntimeConfigConflictError,
    SQLAlchemyRuntimeConfigRepository,
)
from homestay_bot.repositories.wecom_sync import SQLAlchemySyncCursorStore
from homestay_bot.routes.employee_auth import AdminLoginRateLimiter
from homestay_bot.routes.health import OperationalHealthService
from homestay_bot.routes.knowledge import (
    KNOWLEDGE_IMAGE_MAX_BYTES,
    KNOWLEDGE_IMAGE_TYPES,
    CopyResult,
    KnowledgeAdminService,
    KnowledgeFormError,
)
from homestay_bot.services.admin_auth_service import (
    AdminAuthService,
    AdminSession,
    AuthenticationError,
    PasswordHasherPort,
)
from homestay_bot.services.admin_csrf import AdminCsrfService
from homestay_bot.services.admin_dashboard_service import AdminDashboardService, Snapshot
from homestay_bot.services.admin_debug_service import (
    AdminDebugRateLimiter,
    AdminDebugService,
    DebugProperty,
)
from homestay_bot.services.admin_diagnostics_service import AdminDiagnosticsService
from homestay_bot.services.admin_operations_service import (
    AdminOperationsService,
    OperationsSnapshot,
)
from homestay_bot.services.admin_passwords import (
    ADMIN_PASSWORD_HASHER,
    validate_admin_password_hash,
)
from homestay_bot.services.answer_policy import asks_room_price, asks_stay_availability
from homestay_bot.services.approval_page_service import (
    ApprovalPageService,
    ApprovalPageView,
)
from homestay_bot.services.approval_sensitive_data import ApprovalSensitiveData
from homestay_bot.services.approval_service import ApprovalService
from homestay_bot.services.booking_service import CREATING_STALE_AFTER, BookingService
from homestay_bot.services.business_task_service import BusinessTaskService
from homestay_bot.services.cancellation import complete_cleanup
from homestay_bot.services.complaint_admin_service import ComplaintAdminService
from homestay_bot.services.complaint_review_job import (
    ComplaintReviewJobService,
    SQLAlchemyComplaintMessageContext,
)
from homestay_bot.services.complaint_service import ComplaintService
from homestay_bot.services.context_retention import ContextRetentionService, HandoverBrief
from homestay_bot.services.conversation_service import (
    ConversationService,
    describe_handoff_reason,
    format_employee_notification,
    resolve_notification_identity,
)
from homestay_bot.services.credential_delivery import (
    CredentialDeliveryService,
    CredentialPartSender,
)
from homestay_bot.services.customer_admin_service import CustomerAdminService
from homestay_bot.services.customer_service import CustomerService
from homestay_bot.services.customer_tag_sync import CustomerTagSyncService
from homestay_bot.services.delivery_rewrite_job import (
    GuestDeliveryRewriteJobService,
)
from homestay_bot.services.emergency_service import EmergencyService
from homestay_bot.services.faq_candidate_context import (
    FaqCandidateContextService,
)
from homestay_bot.services.faq_candidate_service import FrequentFaqService
from homestay_bot.services.faq_draft_job import FaqDraftJobService
from homestay_bot.services.guest_verification import GuestVerificationService
from homestay_bot.services.handoff_card import (
    HANDOFF_CARD_JOB_TYPE,
    REFERRAL_PURPOSE,
    TIMEOUT_TEXT,
    HandoffCard,
    build_handoff_card,
    closed_referral_card,
    referral_card,
    referral_id_from_task,
)
from homestay_bot.services.hostex_sync import HostexSyncService
from homestay_bot.services.human_session import HumanSessionService
from homestay_bot.services.image_metadata import save_public_image
from homestay_bot.services.knowledge_embeddings import (
    KnowledgeEmbeddingSync,
    PendingVector,
    StoredVector,
)
from homestay_bot.services.knowledge_referral_service import (
    KNOWLEDGE_REFERRAL_DRAFT_JOB_TYPE,
    ReferralDraftJobService,
)
from homestay_bot.services.knowledge_service import KnowledgeService, PropertyCard
from homestay_bot.services.lifecycle_reminders import (
    LifecycleReminderService,
)
from homestay_bot.services.message_service import IncomingMessage, MessageService
from homestay_bot.services.miniprogram_auth import MiniProgramAuthService
from homestay_bot.services.miniprogram_content import MiniProgramContentService
from homestay_bot.services.miniprogram_home_admin import SessionMiniProgramHomeAdmin
from homestay_bot.services.private_file_storage import (
    PrivateFileStorage,
    StoredPrivateFile,
)
from homestay_bot.services.property_admin_service import (
    PropertyAdminService,
    PropertyFields,
)
from homestay_bot.services.room_readiness_service import RoomReadinessService
from homestay_bot.services.room_showcase_admin import (
    RoomShowcaseAdminService,
    ShowcaseForm,
    ShowcaseView,
)
from homestay_bot.services.runtime_clients import (
    RuntimeClientBundle,
    RuntimeClientRegistry,
    build_runtime_client_bundle,
)
from homestay_bot.services.runtime_config_cipher import (
    RuntimeConfigCipher,
    RuntimeConfigPayloadError,
)
from homestay_bot.services.runtime_config_service import (
    ActivationResult,
    RuntimeConfigCompensationConflictError,
    RuntimeConfigPage,
    RuntimeConfigService,
    RuntimeConfigTesterPort,
    RuntimeConfigTestError,
    RuntimeConfigTestResult,
    RuntimeConfigUnavailableError,
    RuntimeConfigVersionView,
    UpdateRuntimeConfig,
    safe_provider_results,
    trusted_ip_pending,
)
from homestay_bot.services.runtime_config_tester import RuntimeConfigTester
from homestay_bot.services.sensitive_data import SensitiveDataCipher
from homestay_bot.services.task_lifecycle_service import (
    TaskLifecycleService,
    TaskLifecycleSweepResult,
)
from homestay_bot.services.task_page_service import (
    ATTACHMENT_CLEANUP_JOB_TYPE,
    TaskFilters,
    TaskPageService,
)
from homestay_bot.version import get_app_version
from homestay_bot.worker import (
    DeferredRetryJobError,
    JobHandler,
    RetrySafeJobError,
    WeComMessagePoller,
    WeComSyncJobHandler,
    Worker,
)

logger = logging.getLogger(__name__)

# 员工点击转人工卡片按钮（接入人工、交还 AI 助手）。
CARD_ACTION_JOB_TYPE = "wecom_card_action"

# 转人工卡片：发送前要先调模型整理接手要点，放在模型 worker，不拖慢客人消息的发送。
# 作业类型定义在 handoff_card（会话层登记资料核实卡片也用），这里只引用。
_MODEL_JOB_TYPES = {"wecom_process_message", "guest_delivery_rewrite", HANDOFF_CARD_JOB_TYPE}


def _log_runtime_task_result(task: asyncio.Task[None]) -> None:
    """记录常驻后台task的意外结束；正常结束与关停取消保持静默。"""
    if task.cancelled():
        return
    error = task.exception()
    if error is None:
        return
    logger.error(
        "常驻后台task意外结束：name=%s error_type=%s",
        task.get_name(),
        type(error).__name__,
        exc_info=error,
    )


def _create_runtime_task(
    coroutine: Coroutine[Any, Any, None],
) -> asyncio.Task[None]:
    """集中创建运行后台task，便于协调器验证中途失败的清理语义。"""
    task = asyncio.create_task(coroutine)
    # background_tasks 全程持强引用，异常不会被 retrieve，asyncio 的
    # "Task exception was never retrieved" 也不会触发；不主动记录时，运维只能
    # 看到 /health 因心跳陈旧转 degraded，却拿不到任何原因。
    task.add_done_callback(_log_runtime_task_result)
    return task


class DurableJobQueue:
    """用短生命周期数据库会话为回调和续页持久化任务。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def enqueue(self, job_type: str, payload: dict[str, Any]) -> None:
        """持久化一项任务并立即提交。"""
        dedupe_key = None
        if job_type == "wecom_sync":
            canonical = json.dumps(
                {
                    "cursor": payload.get("cursor", ""),
                    "token": payload.get("token", ""),
                    "open_kfid": payload.get("open_kfid", ""),
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            dedupe_key = "wecom-sync:" + hashlib.sha256(canonical.encode()).hexdigest()
        async with self._factory() as session:
            await SQLAlchemyJobRepository(session).enqueue(
                job_type,
                payload,
                dedupe_key=dedupe_key,
            )
            await session.commit()

    async def enqueue_wecom_sync(self, token: str, open_kfid: str) -> None:
        """把企业微信回调转换为从空游标开始的同步任务。"""
        await self.enqueue(
            "wecom_sync",
            {"cursor": "", "token": token, "open_kfid": open_kfid},
        )

    async def enqueue_card_action(self, action: dict[str, str]) -> None:
        """员工点击卡片按钮转成任务；平台重推同一次点击时按 ResponseCode 去重。"""
        async with self._factory() as session:
            await SQLAlchemyJobRepository(session).enqueue(
                CARD_ACTION_JOB_TYPE,
                dict(action),
                dedupe_key="card-action:" + hashlib.sha256(
                    (action.get("response_code") or json.dumps(action, sort_keys=True)).encode()
                ).hexdigest(),
            )
            await session.commit()


class SessionHostexEventRecorder:
    """用短会话原子保存百居易事件和后台任务。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def record_hostex_event(self, **fields: Any) -> bool:
        """在同一事务写入事件与唯一任务并立即提交。"""
        async with self._factory() as session:
            created = await SQLAlchemyOperationsRepository(session).record_hostex_event(**fields)
            await session.commit()
            return created


async def _latest_conversation_handoff_id(session: AsyncSession, conversation_id: int) -> int:
    """复用接管审计编号作为分段边界，避免把旧人工模式误当作新接管。"""
    latest_id = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.action == "conversation_handoff",
            AuditLog.target_type == "conversation",
            AuditLog.target_id == str(conversation_id),
        )
        .order_by(AuditLog.id.desc())
        .limit(1)
    )
    return int(latest_id or 0)


async def _retry_query_corrected(session: AsyncSession, original: Message) -> bool:
    """只对精确关联的房态或房价问题检查明确改日，普通聊天不撤销重试。"""
    metadata = original.message_metadata or {}
    boundary = metadata.get("source_guest_message_id")
    if not boundary or metadata.get("stale_exempt"):
        return False
    source = await session.scalar(select(Message).where(
        Message.conversation_id == original.conversation_id,
        Message.external_message_id == boundary, Message.origin == MessageOrigin.GUEST,
    ))
    if source is None:
        return False
    if not source.content:
        return "cleared_by" in (source.message_metadata or {})
    if not (asks_stay_availability(source.content) or asks_room_price(source.content)):
        return False
    later = await session.scalars(select(Message.content).where(
        Message.conversation_id == original.conversation_id, Message.id > source.id,
        Message.origin == MessageOrigin.GUEST, Message.message_type == "text",
    ))
    return any(re.search(
        r"^(?:那|我想|麻烦|请|帮我|日期|入住日期|入住时间|房间|不对[，,]?|\s)*"
        r"(?:改|换|更正)(?:成|为|到|一下|查|看)?\s*"
        r"(?:今天|今晚|明天|明晚|后天|后晚|大后天|下?周[一二三四五六日天末]|\d{1,2}[月号日/-])"
        r"|^change (?:it |the date )?to (?:tomorrow|today|the day after tomorrow)",
        value or "", re.I,
    ) for value in later)


async def _guest_reply_is_stale(
    session: AsyncSession,
    payload: dict[str, Any],
) -> bool:
    """判断排队中的客人回复在真正出站前是否已被新活动取代。

    复用生成阶段同一套排序口径（`has_newer_conversation_activity`），不另建消息
    版本系统。只有带来源客人消息的回复才参与判定：重试、客诉投递和员工通知各有
    自己的幂等与审批边界，不该被这条规则拦下。
    """
    open_kfid = payload.get("open_kfid")
    external_userid = payload.get("external_userid")
    repository = SQLAlchemyMessageRepository(session)
    if open_kfid and external_userid:
        native_conversation_id = payload.get("conversation_id") or (
            await repository.find_conversation_id(str(open_kfid), str(external_userid))
        )
        # 管家已接入原生人工会话：平台会拒绝机器人消息（95018），发出去只会触发失败
        # 补偿。接入前排好的回复一律跳过，紧急提示也一样——管家此刻正在会话里。
        if native_conversation_id and await SQLAlchemyOperationsRepository(
            session
        ).native_session_active(int(native_conversation_id)):
            return True
    boundary = payload.get("source_guest_message_id")
    if boundary and await repository.source_cleared(str(boundary)):
        # 来源已被测试数据清空：排队中的回复不再发出，`stale_exempt` 与后续分段都不能绕过
        # （修复 Spec 2026-10-08 fix2 §2.6(2) 恢复规则）。
        return True
    if payload.get("stale_exempt"):
        # 紧急安全提示、客诉首响、转人工确认：排队期间来了新消息也必须送达。
        return False
    if payload.get("retry_of_message_id"):
        # 改写重试和原文重试共用末次复核，不能按“有任何新消息”丢弃。
        original = await session.get(Message, int(payload["retry_of_message_id"]))
        return original is not None and await _retry_query_corrected(session, original)
    if not boundary or not open_kfid or not external_userid:
        return False
    conversation_id = await repository.find_conversation_id(
        str(open_kfid),
        str(external_userid),
    )
    if conversation_id is None:
        return False
    if _reply_chain_index(payload) > 1:
        # 长回复已经发出前面几段：客人追问不打断，同一个答案只发一半更糟；
        # 新接管或员工发言即停止；旧任务没有审计边界时保留原判定。
        handoff_id = payload["reply_chain"].get("handoff_id")
        if handoff_id is not None and (
            await _latest_conversation_handoff_id(session, conversation_id) > handoff_id
        ):
            return True
        return bool(await repository.has_newer_servicer_activity(conversation_id, str(boundary)))
    return bool(
        await repository.has_newer_conversation_activity(
            conversation_id,
            str(boundary),
        )
    )


def _reply_chain_index(payload: dict[str, Any]) -> int:
    """返回长回复分段的序号；不是分段回复时为 1。"""
    chain = payload.get("reply_chain")
    if not isinstance(chain, dict):
        return 1
    try:
        return int(chain.get("index", 1))
    except (TypeError, ValueError):
        return 1


async def _enqueue_guest_reply_continuation(
    session: AsyncSession,
    payload: dict[str, Any],
) -> str | None:
    """在当前段发送成功的同一事务里登记下一段，返回其 outbox 编号。

    先发完文字段，再逐张发配图（Spec G2）：图片编号保存在分组的 `images` 里，
    文字段全部发出后才轮到第一张图。编号由分组与段序号确定，同一段重复处理时
    去重，不会重复发送。
    """
    chain = payload.get("reply_chain")
    if not isinstance(chain, dict):
        return None
    continuation = [item for item in chain.get("continuation", []) if isinstance(item, str)]
    images = [item for item in chain.get("images", []) if isinstance(item, str)]
    if not continuation and not images:
        return None
    next_index = _reply_chain_index(payload) + 1
    group = str(chain.get("group", ""))
    raw_key = f"{group}:part:{next_index}"
    outbox_id = f"outbox:{hashlib.sha256(raw_key.encode()).hexdigest()}"
    repository = SQLAlchemyJobRepository(session)
    if await repository.exists_dedupe_key(outbox_id):
        return None
    next_payload = {
        key: value
        for key, value in payload.items()
        if key
        not in {"outbox_id", "content", "reply_chain", "retry_of_message_id", "image_file_id"}
    }
    next_chain = {
        **chain,
        "group": group,
        "index": next_index,
        "total": chain.get("total"),
    }
    if continuation:
        job_type = "wecom_send_text"
        next_payload["content"] = continuation[0]
        next_chain["continuation"] = continuation[1:]
    else:
        job_type = GUEST_IMAGE_JOB_TYPE
        next_payload["content"] = GUEST_IMAGE_PLACEHOLDER
        next_payload["message_type"] = "image"
        next_payload["image_file_id"] = images[0]
        next_chain["continuation"] = []
        next_chain["images"] = images[1:]
    next_payload.update(
        {
            "outbox_id": outbox_id,
            "delivery_retry_count": 0,
            "reply_chain": next_chain,
        }
    )
    await repository.enqueue(job_type, next_payload, dedupe_key=outbox_id)
    return outbox_id


# 知识配图与欢迎图片的出站作业（Spec G2、G3）；消息表里记这个占位正文。
GUEST_IMAGE_PLACEHOLDER = "[图片]"


class UnconfirmedImageDelivery(RuntimeError):
    """图片已尝试发送，但当前事务无法确认投递结果，需要员工核查。"""


def _build_guest_image_handler(
    session: AsyncSession,
    client: WeComApiClient,
    storage: PrivateFileStorage,
) -> JobHandler:
    """返回逐张发送回复配图的处理器：每次重新上传拿临时素材，发完登记下一张。"""

    async def send_guest_image(payload: dict[str, Any]) -> None:
        """过时复核与文字续发段一致：只因新接管或员工发言停止。"""
        if await _guest_reply_is_stale(session, payload):
            logger.info(
                "跳过已过时的回复配图：outbox_id=%s",
                payload.get("outbox_id"),
            )
            return
        try:
            stored = storage.open_for_read(str(payload.get("image_file_id", "")))
        except (LookupError, ValueError):
            # 排队期间管理员删了这张图：跳过它继续发后面的，不让整条回复卡住。
            logger.warning(
                "回复配图已不存在，跳过：outbox_id=%s",
                payload.get("outbox_id"),
            )
            await _enqueue_guest_reply_continuation(session, payload)
            return
        open_kfid = str(payload["open_kfid"])
        external_userid = str(payload["external_userid"])
        send_attempted = False
        try:
            # 临时素材 3 天过期，量小不缓存（Spec D3）；重试时重新上传。
            media_id = await client.upload_temporary_image(
                stored.path.read_bytes(),
                content_type=stored.content_type,
            )
            # 上传要等平台应答，期间员工可能已经接手或发言，发送前按同一口径再判一次
            # （Spec 2026-11-19 F2）。复核放在保存点里：查询出错时只撤销这一步，会话
            # 仍可写作业状态；此时还没向客人发过图，按有界重试处理（M4）。
            await session.flush()
            try:
                async with session.begin_nested():
                    stale_after_upload = await _guest_reply_is_stale(session, payload)
            except SQLAlchemyError as error:
                raise RetrySafeJobError("回复配图发送前复核失败") from error
            if stale_after_upload:
                logger.info(
                    "上传后发现回复配图已过时，跳过：outbox_id=%s",
                    payload.get("outbox_id"),
                )
                return
            # 上传临时素材不会发送给客人；从调用发送接口起，响应丢失就不能自动重发。
            send_attempted = True
            real_message_id = await client.send_image(open_kfid, external_userid, media_id)
            conversation = await session.scalar(
                select(Conversation).where(
                    Conversation.open_kfid == open_kfid,
                    Conversation.external_userid == external_userid,
                )
            )
            if conversation is not None:
                chain = payload.get("reply_chain")
                metadata: dict[str, Any] = {
                    "delivery_status": "accepted",
                    "image_file_id": stored.file_id,
                }
                source_guest_message_id = payload.get("source_guest_message_id")
                if source_guest_message_id:
                    metadata["source_guest_message_id"] = str(source_guest_message_id)
                if isinstance(chain, dict):
                    metadata["reply_part"] = {
                        "group": str(chain.get("group", "")),
                        "index": _reply_chain_index(payload),
                        "total": chain.get("total"),
                    }
                await MessageService(SQLAlchemyMessageRepository(session)).record_bot(
                    conversation.id,
                    real_message_id,
                    GUEST_IMAGE_PLACEHOLDER,
                    message_type="image",
                    metadata=metadata,
                )
            await _enqueue_guest_reply_continuation(session, payload)
        except (httpx.ConnectError, WeComImageNotSent) as error:
            raise RetrySafeJobError("回复配图尚未发出") from error
        except WeComApiError as error:
            if error.error_code == 45009:
                raise RetrySafeJobError("企业微信明确限流") from error
            raise
        except Exception as error:
            if send_attempted:
                raise UnconfirmedImageDelivery("回复配图的发送结果需核实") from error
            if isinstance(error, httpx.TransportError):
                # 上传素材对客人没有投递副作用，传输层瞬时故障与建连失败一样走有界重试；
                # HTTP 状态错误、回执残缺等非传输故障仍按终态失败交给员工。
                raise RetrySafeJobError("回复配图素材尚未上传") from error
            raise

    return send_guest_image


def reply_chain_undelivered_payload(
    job_type: str,
    failed_payload: dict[str, Any],
) -> dict[str, Any] | None:
    """长回复某段（含配图）发送终态失败时，返回员工通知所需的最小载荷；其余情况返回 None。"""
    if job_type not in {"wecom_send_text", GUEST_IMAGE_JOB_TYPE}:
        return None
    chain = failed_payload.get("reply_chain")
    if not isinstance(chain, dict) or not failed_payload.get("open_kfid"):
        return None
    payload = {
        "group": str(chain.get("group", "")),
        # 保留原始段号：缺失或异常时不回退成 1，否则通知会把未知段误说成「第 1 段」。
        "index": chain.get("index"),
        "total": chain.get("total"),
    }
    if failed_payload.get("conversation_id") is not None:
        payload["conversation_id"] = failed_payload["conversation_id"]
    return payload


def _reply_part_position(payload: dict[str, Any]) -> tuple[int, int] | None:
    """返回校验过的（段号，总段数）；缺失、布尔值、零或越界时返回 None。

    通知文案据此决定写「后续段」还是「最后一段」。无效段号无法判断位置，
    只能说未送达或结果未知，不能推断（Spec 2026-11-19 M8）。
    """
    index, total = payload.get("index"), payload.get("total")
    # type() 而非 isinstance：布尔值是 int 的子类，必须排除。
    if type(index) is not int or type(total) is not int:
        return None
    if not 1 <= index <= total:
        return None
    return index, total


async def _notify_undelivered_reply_chain(
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    agent_id: int,
    employee_userids: list[str],
) -> bool:
    """用内部会话编号定位失败回复；不携带客人正文或外部联系人身份。"""
    if not employee_userids:
        return False
    outbox = TransactionalOutboxWeCom(
        session,
        source_message_id=f"reply-chain-undelivered:{payload.get('group', '')}",
        delivery_phase="guest",
    )
    position = _reply_part_position(payload)
    if "unknown_image_job_id" in payload:
        # 中断时平台可能已经收件，员工必须先核实再决定是否补发。
        job_id = payload["unknown_image_job_id"]
        check = "请管家核实客人是否收到，再决定是否补发。"
        if position is None:
            detail = f"一张图片的发送结果未知，作业编号：{job_id}。{check}"
        elif position[0] < position[1]:
            detail = (
                f"回复配图（第 {position[0]}/{position[1]} 段）的发送结果未知，"
                f"作业编号：{job_id}。后续段已停止发送，{check}"
            )
        else:
            detail = (
                f"回复配图（第 {position[0]}/{position[1]} 段，最后一段）的发送结果未知，"
                f"作业编号：{job_id}。{check}"
            )
    elif position is None:
        detail = "有一条分段发送的客人回复未成功送达，请管家人工跟进。"
    elif position[0] < position[1]:
        detail = (
            f"有一条分 {position[1]} 段发送的客人回复，从第 "
            f"{position[0]} 段起未成功送达，后续段已停止发送，请管家人工跟进。"
        )
    else:
        detail = (
            f"有一条分 {position[1]} 段发送的客人回复，第 {position[0]} 段"
            "（最后一段）未成功送达，请管家人工跟进。"
        )
    conversation = payload.get("conversation_id", "未知（旧任务未记录，请查投递诊断）")
    await outbox.send_internal_text(
        agent_id=agent_id,
        employee_userids=employee_userids,
        content=f"会话编号：{conversation}\n{detail}",
    )
    return True


def _build_reply_chain_undelivered_handler(
    session: AsyncSession,
    bundle: RuntimeClientBundle,
) -> JobHandler:
    """为长回复中途未送达（含图片结果未知）创建员工通知处理器。

    放在模块级，生产装配与测试夹具共用同一实现，避免替身与生产不一致
    （Spec 2026-11-19 M9）。
    """

    async def handle(payload: dict[str, Any]) -> None:
        """登记一条去重的员工通知；值班名单为空时保留作业，等名单修好再发。"""
        if not bundle.duty_userids:
            # 返回 False 却记完成，等于静默丢掉核查（Spec 2026-11-19 F3）。每轮 worker
            # 按当前配置重装 bundle，名单修好后的下一次低频重试即可送达，去重键保证只发一次。
            raise DeferredRetryJobError("值班员工名单为空，等待配置修复")
        await _notify_undelivered_reply_chain(
            session,
            payload,
            agent_id=bundle.agent_id,
            employee_userids=list(bundle.duty_userids),
        )

    return handle


class TransactionalOutboxWeCom:
    """把客人回复和员工通知写入同一数据库事务，避免业务回滚后重复发送。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        source_message_id: str,
        delivery_phase: str | None = None,
        source_guest_message_id: str | None = None,
        conversation_id: int | None = None,
    ) -> None:
        """绑定来源消息及可选发送阶段，确保分阶段回复分别保持幂等。"""
        self._session = session
        self._repository = SQLAlchemyJobRepository(session)
        # 会话编号随出站载荷保留：真实发送发生在提交之后，届时必须能回到同一
        # 会话复核「排队期间是否又来了新消息」。
        self._conversation_id = conversation_id
        self._source_message_id = (
            f"{source_message_id}:{delivery_phase}" if delivery_phase else source_message_id
        )
        self._source_guest_message_id = source_guest_message_id
        self._sequence = 0

    def _outbox_id(self, kind: str) -> str:
        """为同一入站消息的每项出站动作生成稳定内部编号。"""
        self._sequence += 1
        raw_key = f"{self._source_message_id}:{kind}:{self._sequence}"
        return f"outbox:{hashlib.sha256(raw_key.encode()).hexdigest()}"

    async def send_text(
        self,
        open_kfid: str,
        external_userid: str,
        content: str,
        *,
        message_type: str = "text",
        delivery_retry_count: int = 0,
        retry_of_message_id: str | None = None,
        stale_exempt: bool = False,
    ) -> str | None:
        """事务内登记客人回复，真实发送由 worker 在提交后执行。"""
        return await self._enqueue_guest_text(
            open_kfid,
            external_userid,
            content,
            message_type=message_type,
            delivery_retry_count=delivery_retry_count,
            retry_of_message_id=retry_of_message_id,
            stale_exempt=stale_exempt,
        )

    async def send_text_chain(
        self,
        open_kfid: str,
        external_userid: str,
        parts: list[str],
        *,
        message_type: str = "text",
        stale_exempt: bool = False,
    ) -> str | None:
        """登记多段回复：只入队第一段，其余段随载荷保存，由前一段发送成功后续发。

        worker 支持并发取任务，失败重试也会推迟某一段；若一次性入队全部段，后一段
        可能先于前一段送达。逐段接力入队后，任何时刻同一条回复只有一段在队列里。
        """
        return await self._enqueue_guest_text(
            open_kfid,
            external_userid,
            parts[0],
            message_type=message_type,
            stale_exempt=stale_exempt,
            chain={
                "index": 1,
                "total": len(parts),
                "continuation": list(parts[1:]),
            },
        )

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
        """登记文字加配图：沿用分段接力，文字段发完后逐张发图（Spec G2）。

        图片也算一段，失败通知和「新接管停发」与文字续发段同一套口径。
        """
        return await self._enqueue_guest_text(
            open_kfid,
            external_userid,
            parts[0],
            message_type=message_type,
            stale_exempt=stale_exempt,
            chain={
                "index": 1,
                "total": len(parts) + len(images),
                "continuation": list(parts[1:]),
                "images": list(images),
            },
        )

    async def _enqueue_guest_text(
        self,
        open_kfid: str,
        external_userid: str,
        content: str,
        *,
        message_type: str = "text",
        delivery_retry_count: int = 0,
        retry_of_message_id: str | None = None,
        chain: dict[str, Any] | None = None,
        stale_exempt: bool = False,
    ) -> str | None:
        """幂等登记回复，分段时保存已有接管边界，让后续新接管能中断续发。"""
        outbox_id = self._outbox_id("guest")
        if await self._repository.exists_dedupe_key(outbox_id):
            return None
        if self._conversation_id is None:
            # 生产的会话服务在会话建立前就创建了出站对象，构造时拿不到编号；
            # 1.39.11 的「新接管停发剩余段」和失败通知里的会话编号都依赖它，
            # 所以在所有客人出站的汇合处按客服账号与客人补查一次。
            self._conversation_id = await SQLAlchemyMessageRepository(
                self._session
            ).find_conversation_id(open_kfid, external_userid)
        payload: dict[str, Any] = {
            "outbox_id": outbox_id,
            "source_message_id": self._source_message_id,
            "open_kfid": open_kfid,
            "external_userid": external_userid,
            "content": content,
            "message_type": message_type,
            "delivery_retry_count": delivery_retry_count,
            "retry_of_message_id": retry_of_message_id,
        }
        if self._source_guest_message_id:
            payload["source_guest_message_id"] = self._source_guest_message_id
        if stale_exempt:
            # 随载荷保存，续发段复制载荷时一并带上。
            payload["stale_exempt"] = True
        if self._conversation_id is not None:
            payload["conversation_id"] = self._conversation_id
        if chain is not None:
            # 分组编号取第一段的 outbox 编号：稳定、唯一，续发各段都能据此去重。
            payload["reply_chain"] = {"group": outbox_id, **chain}
            if self._conversation_id is not None:
                payload["reply_chain"]["handoff_id"] = await _latest_conversation_handoff_id(
                    self._session, self._conversation_id
                )
        await self._repository.enqueue(
            "wecom_send_text",
            payload,
            dedupe_key=outbox_id,
        )
        return outbox_id

    async def send_internal_text(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        content: str,
    ) -> None:
        """事务内登记员工通知，真实发送由 worker 在提交后执行。"""
        outbox_id = self._outbox_id("internal")
        await self._repository.enqueue(
            "wecom_send_internal_text",
            {
                "outbox_id": outbox_id,
                "agent_id": agent_id,
                "employee_userids": employee_userids,
                "content": content,
            },
            dedupe_key=outbox_id,
        )

    async def send_internal_markdown(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        content: str,
    ) -> None:
        """事务内登记 markdown 员工通知；与文字通知同一作业类型，载荷带 markdown 标记。"""
        outbox_id = self._outbox_id("internal")
        await self._repository.enqueue(
            "wecom_send_internal_text",
            {
                "outbox_id": outbox_id,
                "agent_id": agent_id,
                "employee_userids": employee_userids,
                "content": content,
                "markdown": True,
            },
            dedupe_key=outbox_id,
        )

    async def send_handoff_card(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        customer_id: int | None,
        card: HandoffCard,
    ) -> None:
        """事务内登记转人工按钮卡片；worker 发送前先重新整理接手要点。

        task_id 由 outbox 编号派生：稳定、唯一，卡片点击回调会原样带回。
        """
        outbox_id = self._outbox_id("handoff-card")
        await self._repository.enqueue(
            HANDOFF_CARD_JOB_TYPE,
            {
                "outbox_id": outbox_id,
                "task_id": "handoff-" + outbox_id.removeprefix("outbox:")[:40],
                "agent_id": agent_id,
                "employee_userids": employee_userids,
                "customer_id": customer_id,
                "card": asdict(card),
            },
            dedupe_key=outbox_id,
        )

    async def send_internal_card(
        self,
        *,
        agent_id: int,
        employee_userids: list[str],
        title: str,
        description: str,
        url: str,
    ) -> None:
        """事务内登记员工后台入口卡片。"""
        outbox_id = self._outbox_id("internal-card")
        await self._repository.enqueue(
            "wecom_send_internal_card",
            {
                "outbox_id": outbox_id,
                "agent_id": agent_id,
                "employee_userids": employee_userids,
                "title": title,
                "description": description,
                "url": url,
            },
            dedupe_key=outbox_id,
        )


def _deferred_message_from_payload(payload: dict[str, Any]) -> IncomingMessage:
    """把最终回复任务载荷恢复为统一消息，并保留安抚投递元数据。"""

    message_metadata: dict[str, str] = {}
    for key in (
        "fast_ack_sha256",
        "fast_ack_outbox_id",
        "merged_guest_count",
        # 合并阶段软判定复核产生的轮次计划；后台按来源摘要复用（回复泛用化 Spec §2.3）。
        "turn_plan",
    ):
        if payload.get(key):
            message_metadata[key] = str(payload[key])
    return IncomingMessage(
        msgid=str(payload["msgid"]),
        open_kfid=str(payload["open_kfid"]),
        external_userid=str(payload["external_userid"]),
        origin=MessageOrigin(str(payload["origin"])),
        msgtype=str(payload["msgtype"]),
        content=str(payload.get("content", "")),
        sent_at=datetime.fromisoformat(str(payload["sent_at"])),
        metadata=message_metadata,
    )


async def _dispatch_deferred_message(
    service: ConversationService,
    message: IncomingMessage,
    *,
    phase: str,
) -> bool:
    """按任务阶段分发静默合并或最终模型处理，返回本来源的业务处理是否已终结。

    最终阶段正常返回即终结；合并阶段排出最终作业时未终结，由最终作业负责写收据
    （修复 Spec 2026-10-08 fix2 §2.6(2)，V8-R1）。
    """
    if phase == "debounce":
        return await service.process_debounced_message(message)
    await service.process_recorded_message(message)
    return True


async def _fail_exhausted_referral_draft(
    session: AsyncSession, failed_payload: dict[str, Any]
) -> None:
    """草稿作业普通异常重试耗尽（作业已为 FAILED）后写「草稿失败」。

    只把「整理中 + 当前代次」改为草稿失败，不动已整理、已入库、已关闭、已清空或已换代的记录
    （修复 Spec 2026-10-08 fix2 §2.6(3)，V8-R2）。数据库错误照常传播。
    """
    await SQLAlchemyKnowledgeReferralRepository(session).finish_draft(
        int(failed_payload["referral_id"]),
        generation=int(failed_payload["generation"]),
        status=KnowledgeReferralStatus.DRAFT_FAILED,
    )


async def _run_deferred_source(
    session: AsyncSession,
    service: ConversationService,
    message: IncomingMessage,
    *,
    phase: str,
) -> None:
    """后台合并与最终作业的统一入口：先查来源完成收据与来源是否已清空，再分发。

    任一成立就直接结束：不重新规划、调用助手或登记任务，已登记的出站自行投递。本来源业务
    终结时写收据，由调用方与全部业务副作用、客人发件箱同一事务提交；快速回执与释放锁规划的
    中间提交不写（修复 Spec 2026-10-08 fix2 §2.6(2)，V7-R1、V8-R1）。
    """
    referrals = SQLAlchemyKnowledgeReferralRepository(session)
    if await referrals.receipt_exists(message.msgid) or await SQLAlchemyMessageRepository(
        session
    ).source_cleared(message.msgid):
        logger.info("来源已终结或已清空，跳过后台作业：phase=%s", phase)
        return
    if await _dispatch_deferred_message(service, message, phase=phase):
        await referrals.record_receipt(message.msgid, service.created_referral_ids)


def _guest_delivery_phase(*, deferred: bool, deferred_phase: str) -> str | None:
    """为静默安抚和最终回复选择互不冲突的 outbox 幂等阶段。"""
    if not deferred:
        return None
    if deferred_phase == "debounce":
        return "ack"
    return "final"


async def _record_complaint_delivery(
    session: AsyncSession,
    source_message_id: str,
    *,
    delivered: bool,
    error_code: str | None = None,
    external_message_id: str | None = None,
    outbox_id: str | None = None,
) -> None:
    """按事务型 outbox 来源回写客诉真实投递结果。

    outbox_id 是这次出站任务的编号；仓储只在它等于客诉当前记录的发送编号时才
    写入，旧任务迟到的结果（例如自动重试期间员工已改为重发）不会覆盖新尝试。
    """
    if not source_message_id.startswith("complaint:"):
        return
    # 客诉重试会在编号后追加阶段（例如 complaint:17:retry-2），
    # 回写时只取稳定的数字主键，不能因为阶段后缀丢失状态更新。
    review_token = source_message_id.removeprefix("complaint:").split(":", 1)[0]
    if not review_token.isdecimal():
        return
    review_id = int(review_token)
    repository = SQLAlchemyComplaintRepository(session)
    if delivered:
        if not external_message_id:
            return
        await repository.mark_delivery_sent(
            review_id,
            sent_at=datetime.now(UTC),
            external_message_id=external_message_id,
            outbox_id=outbox_id,
        )
    else:
        await repository.mark_delivery_failed(
            review_id,
            error_code=error_code or "unknown_delivery_error",
            outbox_id=outbox_id,
        )


def _blocked_reply_shape(content: str) -> dict[str, object]:
    """给被拦截的回复留一份结构快照，只记形态不记正文。

    客人消息正文 7 天后进保留期被清空（context_retention），于是投递失败这个
    系统最主要的故障模式，事后只剩一个错误码：既查不出被拦的是什么形态的内容，
    也无法在多次失败之间找共性。生产 6 次失败全是 wecom_async_13，其中 5 次的
    正文已经永久消失，只有最新一次还能分析——这条路必须堵上。

    刻意只存可计算的形态特征，不存正文片段：留正文等于给保留期开后门，而排查
    「什么样的内容会被拦」需要的本来就是形态而不是内容。
    """
    return {
        "chars": len(content),
        "lines": content.count("\n") + 1,
        "has_newline": "\n" in content,
        "has_bullet": any(mark in content for mark in ("•", "· ", "- ", "* ")),
        "has_markdown": "**" in content or "##" in content,
        "has_url": "http://" in content or "https://" in content,
        "has_digit_run": bool(re.search(r"\d{4,}", content)),
    }


async def _handle_guest_delivery_failure(
    session: AsyncSession,
    external_message_id: str,
    *,
    fail_type: int,
) -> bool:
    """记录普通机器人消息失败，并为其登记一次去重重试。"""
    repository = SQLAlchemyMessageRepository(session)
    message = await repository.mark_delivery_failed(
        external_message_id,
        error_code=f"wecom_async_{fail_type}",
    )
    if message is None or message.origin is not MessageOrigin.BOT or not message.content:
        return False
    if message.message_type != "text":
        # 回复配图的正文只是占位符，按文字重发或改写都会把「[图片]」发给客人；
        # 只记失败，由调用方通知员工。
        return False
    metadata = dict(message.message_metadata or {})
    # 正文会被保留期清掉，形态特征必须在失败当时就固化下来。只写进本地字典，
    # 由下面已有的落库点带出去——metadata 是 message.message_metadata 的副本，
    # 一旦在这里把它赋回属性，两者就成了同一个对象；JSON 列没有 MutableDict
    # 跟踪原地修改，后续每次「赋同一个对象」都会被判定为无变化，本函数余下的
    # 元数据（重试计数、改写任务号、pending 闩锁）会全部静默丢失。
    metadata.setdefault("blocked_reply_shape", _blocked_reply_shape(message.content))
    try:
        retry_count = int(metadata.get("delivery_retry_count", 0))
    except (TypeError, ValueError):
        retry_count = 0
    if retry_count >= 1:
        # 原失败消息可能收到重复回执；真正的二次失败消息没有改写任务关联字段。
        if metadata.get("delivery_rewrite_job_id") or metadata.get("delivery_retry_outbox_id"):
            return True
        metadata["delivery_retry_pending"] = False
        message.message_metadata = metadata
        await session.flush()
        return False
    if await _retry_query_corrected(session, message):
        await _settle_retry_origin(session, {"retry_of_message_id": message.id})
        return True
    if fail_type == 13:
        if metadata.get("delivery_rewrite_pending"):
            return False
        job = await SQLAlchemyJobRepository(session).enqueue(
            "guest_delivery_rewrite",
            {"message_id": message.id},
            dedupe_key=f"delivery-rewrite:{message.id}",
        )
        metadata["delivery_rewrite_pending"] = True
        metadata["delivery_rewrite_job_id"] = job.id
        # 失败通知必须等改写任务完成或失败，重复回执不能抢先通知员工。
        metadata["delivery_retry_pending"] = True
        message.message_metadata = metadata
        await session.flush()
        return True
    conversation = await session.get(Conversation, message.conversation_id)
    if conversation is None:
        return False
    outbox = TransactionalOutboxWeCom(
        session,
        source_message_id=f"delivery-retry:{message.id}",
        delivery_phase="guest",
    )
    outbox_id = await outbox.send_text(
        conversation.open_kfid,
        conversation.external_userid,
        message.content,
        delivery_retry_count=retry_count + 1,
        retry_of_message_id=str(message.id),
    )
    if outbox_id is None:
        return False
    metadata["delivery_retry_count"] = retry_count + 1
    metadata["delivery_retry_outbox_id"] = outbox_id
    metadata["delivery_retry_pending"] = True
    message.message_metadata = metadata
    await session.flush()
    return True


async def _notify_guest_delivery_failure(
    session: AsyncSession,
    external_message_id: str,
    *,
    agent_id: int,
    employee_userids: list[str],
) -> bool:
    """重试仍失败时登记一次脱敏人工跟进通知。"""
    if not employee_userids:
        return False
    message = await session.scalar(
        select(Message).where(Message.external_message_id == external_message_id)
    )
    return await _notify_failed_bot_message(
        session,
        message,
        agent_id=agent_id,
        employee_userids=employee_userids,
        force=False,
    )


SEND_FAILURE_REMATCH_JOB_TYPE = "wecom_send_failure_rematch"
# 首次补匹配的延迟：凭证一个作业连发多个部件，发出到提交可能要几秒；中断的发送作业
# 5 分钟后另由 recover_stale 走终态补偿，不依赖这条回执（Spec 2026-11-19 D2）。
SEND_FAILURE_REMATCH_DELAY = timedelta(seconds=60)


class UnmatchedSendFailure(RetrySafeJobError):
    """查询成功但失败回执仍没有任何归属；类名即诊断页上的错误码。"""


class SendFailureRematchStorageError(RetrySafeJobError):
    """补匹配读写数据库失败；与「无人认领」分开计数，避免把故障误记为没有归属。"""


def _send_failure_rematch_key(open_kfid: str, external_message_id: str) -> str:
    """补匹配作业的固定长度去重键。

    两个平台编号各可长达 128 字符，直接拼接会超过 `Job.dedupe_key` 列宽，PostgreSQL
    拒绝写入时同步卡在保存游标之前（Spec 2026-11-19 M2）。按长度前缀编码后取摘要，
    不同账号与编号的组合不会因拼接歧义而碰撞。
    """
    raw = f"{len(open_kfid)}:{open_kfid}|{len(external_message_id)}:{external_message_id}"
    return f"send-fail-rematch:{hashlib.sha256(raw.encode()).hexdigest()}"


async def _apply_send_failure(
    session: AsyncSession,
    external_message_id: str,
    fail_type: int,
    *,
    agent_id: int,
    duty_userids: tuple[str, ...],
    lifecycle: LifecycleReminderService,
) -> bool:
    """按四类归属处理一条企业微信失败回执，返回是否找到任何归属。

    读取顺序是关键（Spec 2026-11-19 M1）：先取机器人消息候选，再查客诉。发送事务在
    同一提交里写下客诉的外部编号和机器人消息，候选一旦可见，对应客诉必然可见；
    反过来先查客诉，就可能在两次查询之间撞上提交，把客诉回复当普通文字重发。
    客诉与普通机器人消息互斥；凭证部件与生命周期提醒各自独立认领，与原逻辑一致。
    """
    error_code = f"wecom_async_{fail_type}"
    bot_message_id = await session.scalar(
        select(Message.id).where(
            Message.external_message_id == external_message_id,
            Message.origin == MessageOrigin.BOT,
        )
    )
    complaint = await SQLAlchemyComplaintRepository(
        session
    ).mark_delivery_failed_by_external_message_id(
        external_message_id,
        error_code=error_code,
    )
    matched = complaint is not None
    if complaint is None and bot_message_id is not None:
        # 普通机器人消息失败时按原策略重试或改写；图片与正文已清理的消息不重发，
        # 只记失败并通知员工。客人或员工发的消息不能认领机器人的投递回执。
        matched = True
        retry_queued = await _handle_guest_delivery_failure(
            session,
            external_message_id,
            fail_type=fail_type,
        )
        if not retry_queued:
            await _notify_guest_delivery_failure(
                session,
                external_message_id,
                agent_id=agent_id,
                employee_userids=list(duty_userids),
            )
    # 凭证部件也可能是这条失败回执的主人。此前没有任何地方按外部消息编号
    # 关联凭证，于是部件和整组一直停在 SENT，人工也拿不到待办。
    failed_part = await SQLAlchemyCredentialDeliveryRepository(
        session
    ).mark_part_failed_by_external_message_id(
        external_message_id,
        error_code=error_code,
    )
    if failed_part is not None:
        matched = True
        await SQLAlchemyOperationsRepository(session).create_credential_failure_review(
            delivery_id=failed_part.delivery_id,
            reason=error_code,
        )
    if await lifecycle.handle_send_failure(external_message_id, fail_type):
        matched = True
    return matched


async def _consume_send_failure(
    session: AsyncSession,
    external_message_id: str,
    fail_type: int,
    open_kfid: str,
    *,
    agent_id: int,
    duty_userids: tuple[str, ...],
    lifecycle: LifecycleReminderService,
) -> None:
    """同步路径消费失败回执；找不到归属时在同一事务登记延后补匹配。

    回执可能比发送事务提交得早：平台已受理、消息还没入库。此前这种回执被静默丢弃，
    游标随即推进，消息永远停在「已受理」。补匹配作业与本次处理同一事务提交，
    提交又早于同步保存游标，因此不会因游标前进而丢失（Spec 2026-11-19 F1）。
    """
    if await _apply_send_failure(
        session,
        external_message_id,
        fail_type,
        agent_id=agent_id,
        duty_userids=duty_userids,
        lifecycle=lifecycle,
    ):
        return
    await SQLAlchemyJobRepository(session).enqueue(
        SEND_FAILURE_REMATCH_JOB_TYPE,
        {
            "external_message_id": external_message_id,
            "fail_type": fail_type,
            "open_kfid": open_kfid,
        },
        available_at=datetime.now(UTC) + SEND_FAILURE_REMATCH_DELAY,
        dedupe_key=_send_failure_rematch_key(open_kfid, external_message_id),
    )


def _build_send_failure_rematch_handler(
    session: AsyncSession,
    bundle: RuntimeClientBundle,
    *,
    lifecycle: LifecycleReminderService,
) -> JobHandler:
    """创建失败回执补匹配处理器：与同步路径调用同一份归属与处理逻辑。"""

    async def handle(payload: dict[str, Any]) -> None:
        """在保存点内补匹配；写库失败只撤销本次处理，作业按存储故障重试。"""
        external_message_id = str(payload["external_message_id"])
        # 保存点的隐式预刷新放在捕获范围外，避免把外层事务的错误误判为补匹配故障。
        await session.flush()
        try:
            async with session.begin_nested():
                matched = await _apply_send_failure(
                    session,
                    external_message_id,
                    int(payload["fail_type"]),
                    agent_id=bundle.agent_id,
                    duty_userids=bundle.duty_userids,
                    lifecycle=lifecycle,
                )
        except SQLAlchemyError as error:
            raise SendFailureRematchStorageError("失败回执补匹配写库失败") from error
        if not matched:
            logger.info(
                "失败回执仍未找到归属：external_message_id=%s",
                external_message_id,
            )
            raise UnmatchedSendFailure("失败回执仍未找到归属")

    return handle


async def _settle_retry_origin(
    session: AsyncSession,
    retry_metadata: dict[str, Any] | None,
) -> None:
    """重试到达终态后，清掉原消息上的「重试在途」闩锁。

    `delivery_retry_pending` 的含义是「这条消息的重试还在途中，先别惊动员工」，
    它压制的是 `_notify_failed_bot_message`。此前只有终态失败补偿（force=True）
    会清它，而两条正常出口——重试被受理、重试失败且已就地通知——都没清，闩锁于是
    永远留在原消息上。生产里三条历史失败消息因此长期显示「待重试」，实际早已了结。

    不改 `delivery_status`：受理不等于客人已收到，这里结束的只是「重试在途」这个
    状态，不是对送达下结论。
    """
    raw_origin = (retry_metadata or {}).get("retry_of_message_id")
    if not raw_origin:
        return
    try:
        origin_id = int(raw_origin)
    except (TypeError, ValueError):
        return
    origin = await session.get(Message, origin_id)
    if origin is None:
        return
    metadata = dict(origin.message_metadata or {})
    if not metadata.get("delivery_retry_pending") and not metadata.get("delivery_rewrite_pending"):
        return
    metadata["delivery_retry_pending"] = False
    metadata["delivery_rewrite_pending"] = False
    origin.message_metadata = metadata
    await session.flush()


async def _notify_failed_bot_message(
    session: AsyncSession,
    message: Message | None,
    *,
    agent_id: int,
    employee_userids: list[str],
    force: bool,
) -> bool:
    """按消息对象登记去重员工通知；终态补偿可强制清除 pending。"""
    if message is None or message.origin is not MessageOrigin.BOT:
        return False
    metadata = dict(message.message_metadata or {})
    if metadata.get("delivery_failure_notified"):
        return False
    if metadata.get("delivery_retry_pending") and not force:
        return False
    if force:
        metadata["delivery_retry_pending"] = False
        metadata["delivery_rewrite_pending"] = False
    if not employee_userids:
        message.message_metadata = metadata
        await session.flush()
        return False
    outbox = TransactionalOutboxWeCom(
        session,
        source_message_id=f"delivery-alert:{message.id}",
        delivery_phase="guest",
    )
    await outbox.send_internal_text(
        agent_id=agent_id,
        employee_userids=employee_userids,
        content="有一条客人消息未成功送达，请管家人工跟进。",
    )
    metadata["delivery_failure_notified"] = True
    message.message_metadata = metadata
    await session.flush()
    # 被通知的可能正是某条重试；通知一发出，原消息的「重试在途」就结束了。
    await _settle_retry_origin(session, metadata)
    return True


async def _compensate_guest_delivery_failure(
    session: AsyncSession,
    message_id: int,
    *,
    agent_id: int,
    employee_userids: list[str],
) -> bool:
    """为改写或二次发送终态失败清 pending 并登记一次人工跟进。"""
    return await _notify_failed_bot_message(
        session,
        await session.get(Message, message_id),
        agent_id=agent_id,
        employee_userids=employee_userids,
        force=True,
    )


class SessionKnowledgeRepository:
    """用独立会话读取当前启用知识，避免长期持有数据库连接。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def list_active(self) -> list[Any]:
        """读取启用知识并在返回前关闭会话。"""
        async with self._factory() as session:
            return await SQLAlchemyKnowledgeRepository(session).list_active()

    async def get_property_card(self, property_id: int) -> PropertyCard | None:
        """读取房源卡片（后台房源页的现有字段）并在返回前关闭会话。"""
        async with self._factory() as session:
            room = await session.get(PropertyProfile, property_id)
            if room is None or not room.is_active:
                return None
            return PropertyCard(
                property_id=room.id,
                title=room.title,
                room_type=room.room_type,
                district=room.district,
                address_hint=room.address_hint,
                parking_instructions=room.parking_instructions,
            )

    async def list_room_profiles(self) -> list[tuple[int, str | None, str]]:
        """读取启用房源的（编号, room_number, 标题），供房号身份快照解析；返回前关闭会话。

        不在这里按房号精确匹配：room_number 可能带楼栋（「2栋2303」），客人常只写号码，
        匹配规则统一在 `item_coverage.resolve_rooms`（房号身份 Spec §2.1）。
        """
        async with self._factory() as session:
            rows = await session.execute(
                select(PropertyProfile.id, PropertyProfile.room_number, PropertyProfile.title)
                .where(PropertyProfile.is_active.is_(True))
                .order_by(PropertyProfile.id)
            )
            return [(row[0], row[1], row[2] or "") for row in rows]


class SessionKnowledgeVectorStore:
    """用独立短会话读写知识向量；写入在自己的事务里提交。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def list_vectors(self, model: str) -> list[StoredVector]:
        """读取某模型的全部知识向量并在返回前关闭会话。"""
        async with self._factory() as session:
            return await SQLAlchemyKnowledgeRepository(session).list_vectors(model)

    async def save_current_vectors(self, model: str, vectors: list[PendingVector]) -> int:
        """写入仍与当前正文一致的向量并提交，返回写入条数。"""
        async with self._factory() as session:
            saved = await SQLAlchemyKnowledgeRepository(session).save_current_vectors(
                model,
                vectors,
            )
            await session.commit()
            return saved


class SessionFaqCandidateRepository:
    """用独立短会话读取模型可匹配的 FAQ 候选目录。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def list_context(
        self,
        *,
        now: datetime,
    ) -> list[Any]:
        """读取最多五十条开放候选，并提交关闭期满的重开状态。"""
        async with self._factory() as session:
            candidates = await SQLAlchemyFaqCandidateRepository(session).list_context(now=now)
            await session.commit()
            return candidates


class ReadOnlySessionFaqCandidateRepository:
    """管理员调试预览专用的 FAQ 候选目录：只读 SELECT，不重开到期候选、不写审计。

    调试台承诺零业务与知识写入，生产客人路径仍用 `SessionFaqCandidateRepository`
    在读取时提交到期重开；两者返回的候选集合等价，只差调试侧不落库。
    """

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def list_context(
        self,
        *,
        now: datetime,
    ) -> list[Any]:
        """在独立短会话中只读取当前有效候选；会话关闭即回滚，不提交任何写入。"""
        async with self._factory() as session:
            return await SQLAlchemyFaqCandidateRepository(session).list_context_readonly(
                now=now
            )


class SessionAdminAuthService:
    """为每个管理员认证动作创建独立短事务。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        password_hasher: PasswordHasherPort,
        dummy_hash: str,
        argon2_semaphore: asyncio.Semaphore,
        argon2_executor: ThreadPoolExecutor,
    ) -> None:
        """保存会话工厂及应用生命周期共享的 Argon2 组件。"""
        self._factory = factory
        self._password_hasher = password_hasher
        self._dummy_hash = dummy_hash
        self._argon2_semaphore = argon2_semaphore
        self._argon2_executor = argon2_executor

    def _service(self, session: AsyncSession) -> AdminAuthService:
        """为当前事务组装唯一管理员认证服务。"""
        return AdminAuthService(
            SQLAlchemyAdminCredentialRepository(session),
            password_hasher=self._password_hasher,
            dummy_hash=self._dummy_hash,
            argon2_semaphore=self._argon2_semaphore,
            argon2_executor=self._argon2_executor,
        )

    async def authenticate(
        self,
        username: str,
        password: str,
        now: datetime,
    ) -> AdminSession:
        """认证并提交成功状态或失败计数，不记录敏感参数。"""
        async with self._factory() as session:
            try:
                authenticated = await self._service(session).authenticate(
                    username,
                    password,
                    now,
                )
            except AuthenticationError:
                await session.commit()
                raise
            await session.commit()
            return authenticated

    async def change_password(self, admin_id: int, current: str, new: str) -> None:
        """在独立事务原子改密并提交会话版本。"""
        async with self._factory() as session:
            try:
                await self._service(session).change_password(admin_id, current, new)
            except (AuthenticationError, ValueError):
                await session.commit()
                raise
            await session.commit()

    async def reverify(self, admin_id: int, password: str) -> None:
        """在独立事务复核高风险操作密码并提交失败计数。"""
        async with self._factory() as session:
            try:
                await self._service(session).reverify(admin_id, password)
            except AuthenticationError:
                await session.commit()
                raise
            await session.commit()

    async def revoke_other_sessions(self, admin_id: int) -> int:
        """原子递增会话版本并提交，返回当前浏览器应采用的新版本。"""
        async with self._factory() as session:
            version = await self._service(session).revoke_other_sessions(admin_id)
            await session.commit()
            return version

    async def reverify_and_revoke_sessions(
        self,
        admin_id: int,
        password: str,
        expected_session_version: int,
    ) -> int:
        """在单一数据库事务内复核密码并 CAS 撤销其他会话。"""
        async with self._factory() as session:
            try:
                version = await self._service(session).reverify_and_revoke_sessions(
                    admin_id,
                    password,
                    expected_session_version,
                )
            except AuthenticationError:
                await session.commit()
                raise
            await session.commit()
            return version


class LocalRuntimeConfigTester:
    """批次四只做本地结构校验，真实外联探针由后续批次替换。"""

    async def test(self, snapshot: RuntimeConfigSnapshot) -> RuntimeConfigTestResult:
        """验证完整快照边界，不发送消息、不创建订单也不访问网络。"""
        try:
            snapshot.validate()
        except ValueError:
            return RuntimeConfigTestResult(
                succeeded=False,
                error_code="runtime_config_invalid",
            )
        return RuntimeConfigTestResult(succeeded=True)


class UnavailableAdminReverify:
    """在管理员认证未装配时拒绝所有运行配置写操作。"""

    async def reverify_at_version(
        self,
        admin_id: int,
        password: str,
        expected_session_version: int,
    ) -> None:
        """显式报告服务不可写，绝不伪造密码复核成功。"""
        raise RuntimeConfigUnavailableError("管理员认证不可用，运行配置只读")


class EnvironmentFallbackRuntimeConfigRepository:
    """保留真实 CAS 状态，同时让损坏 active 以环境快照作为修复基线。"""

    def __init__(
        self,
        repository: SQLAlchemyRuntimeConfigRepository,
        *,
        previous_version_id: int | None,
    ) -> None:
        """保存真实仓储及已确认可解密的上一版本编号。"""
        self._repository = repository
        self._previous_version_id = previous_version_id

    def __getattr__(self, name: str) -> Any:
        """把候选、激活、审计和清理操作委托给真实仓储。"""
        return getattr(self._repository, name)

    async def get_active_version(self) -> None:
        """屏蔽已确认损坏的 active 密文，避免设置页再次解密失败。"""
        return None

    async def get_activation_context(self) -> tuple[Any, None]:
        """返回真实 revision 和指针，但以空版本触发完整环境修复基线。"""
        state, _ = await self._repository.get_activation_context()
        return state, None

    async def activate(self, version_id: int, expected_revision: int) -> Any:
        """修复激活时禁止把已损坏的 active 变成可回滚版本。"""
        return await self._repository.activate_repair(
            version_id,
            expected_revision,
            previous_version_id=self._previous_version_id,
        )


class SessionRuntimeConfigService:
    """为每次配置操作创建短会话，并保持外联测试不占用数据库事务。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        cipher: RuntimeConfigCipher | None,
        environment_snapshot: RuntimeConfigSnapshot | None,
        password_hasher: PasswordHasherPort,
        dummy_hash: str | None,
        argon2_semaphore: asyncio.Semaphore | None,
        argon2_executor: ThreadPoolExecutor | None,
        writable: bool,
        tester: RuntimeConfigTesterPort | None = None,
        registry: RuntimeClientRegistry | None = None,
        bundle_builder: (Callable[[RuntimeConfigSnapshot, int], Any] | None) = None,
        runtime_consistency_setter: Callable[[bool], None] | None = None,
        runtime_activator: (Callable[[RuntimeConfigSnapshot, int], Any] | None) = None,
    ) -> None:
        """固定环境快照与测试端口；默认本地 stub 防止测试意外联网。"""
        self._factory = factory
        self._cipher = cipher
        self._environment_snapshot = environment_snapshot
        self._password_hasher = password_hasher
        self._dummy_hash = dummy_hash
        self._argon2_semaphore = argon2_semaphore
        self._argon2_executor = argon2_executor
        self._writable = writable
        self._tester = tester or LocalRuntimeConfigTester()
        self._registry = registry
        self._bundle_builder = bundle_builder
        self._runtime_consistency_setter = runtime_consistency_setter
        self._runtime_activator = runtime_activator
        self._activation_lock = asyncio.Lock()
        self._closing = False

    def begin_closing(self) -> None:
        """同步禁止新激活操作进入外联或数据库临界区。"""
        self._closing = True

    async def wait_for_activation_idle(self) -> None:
        """取消安全地等待当前认证、测试、发布及补偿全部退出。"""

        async def wait_for_lock() -> None:
            """以同一activation锁作为完整操作的生命周期屏障。"""
            async with self._activation_lock:
                pass

        await complete_cleanup(wait_for_lock())

    def configure_runtime_activation(
        self,
        registry: RuntimeClientRegistry | None = None,
        bundle_builder: Callable[[RuntimeConfigSnapshot, int], Any] | None = None,
        runtime_consistency_setter: Callable[[bool], None] | None = None,
        *,
        runtime_activator: (Callable[[RuntimeConfigSnapshot, int], Any] | None) = None,
    ) -> None:
        """接入可同时处理首次启动与后续swap的运行时协调入口。"""
        self._registry = registry
        self._bundle_builder = bundle_builder
        self._runtime_consistency_setter = runtime_consistency_setter
        self._runtime_activator = runtime_activator

    async def _mark_runtime_consistent_if_current(self, revision: int) -> None:
        """仅当registry已发布同一DB revision时恢复健康标志。"""
        if self._runtime_consistency_setter is None:
            return
        if self._registry is None:
            self._runtime_consistency_setter(False)
            return
        async with self._registry.acquire() as bundle:
            self._runtime_consistency_setter(bundle.revision == revision)

    async def _repository_for(
        self,
        session: AsyncSession,
    ) -> SQLAlchemyRuntimeConfigRepository | EnvironmentFallbackRuntimeConfigRepository:
        """仅对无法解密的 active 使用环境修复视图，数据库错误继续上抛。"""
        repository = SQLAlchemyRuntimeConfigRepository(session)
        if self._cipher is None:
            return repository
        state, active = await repository.get_activation_context()
        if active is None:
            return repository
        try:
            self._cipher.decrypt(bytes(active.encrypted_payload))
        except (InvalidToken, RuntimeConfigPayloadError, ValueError):
            previous_version_id: int | None = None
            if state.previous_version_id is not None:
                previous = await repository.get_version(int(state.previous_version_id))
                if previous is not None:
                    try:
                        self._cipher.decrypt(bytes(previous.encrypted_payload))
                    except (InvalidToken, RuntimeConfigPayloadError, ValueError):
                        pass
                    else:
                        previous_version_id = int(previous.id)
            return EnvironmentFallbackRuntimeConfigRepository(
                repository,
                previous_version_id=previous_version_id,
            )
        return repository

    async def _service(self, session: AsyncSession) -> RuntimeConfigService:
        """按当前 active 健康度创建绑定同一短会话的核心服务。"""
        if self._cipher is None:
            raise RuntimeConfigUnavailableError("CONFIG_ENCRYPTION_KEY 未配置")
        auth: Any = UnavailableAdminReverify()
        if (
            self._writable
            and self._dummy_hash is not None
            and self._argon2_semaphore is not None
            and self._argon2_executor is not None
        ):
            auth = AdminAuthService(
                SQLAlchemyAdminCredentialRepository(session),
                password_hasher=self._password_hasher,
                dummy_hash=self._dummy_hash,
                argon2_semaphore=self._argon2_semaphore,
                argon2_executor=self._argon2_executor,
            )

        async def activate_runtime(
            snapshot: RuntimeConfigSnapshot,
            version_id: int,
            revision: int,
        ) -> None:
            """先提交DB激活，再无事务构造并原子发布候选bundle。"""
            if self._runtime_activator is not None:
                await session.commit()
                await self._runtime_activator(snapshot, revision)
                return
            if self._registry is None or self._bundle_builder is None:
                return
            await session.commit()
            candidate = await self._bundle_builder(snapshot, revision)
            try:
                await self._registry.swap(candidate)
            except BaseException:
                await candidate.aclose()
                raise

        return RuntimeConfigService(
            repository=cast(Any, await self._repository_for(session)),
            cipher=self._cipher,
            auth=auth,
            tester=self._tester,
            environment_snapshot=self._environment_snapshot,
            # 候选落库后先提交，后续测试阶段不能长期持有事务或数据库锁。
            before_test=session.commit,
            activate_runtime=activate_runtime,
            # 补偿和失败审计必须在传播请求取消前真正落库。
            after_compensation=session.commit,
        )

    async def page_data(self) -> RuntimeConfigPage:
        """返回可读设置页；缺主密钥时回退环境掩码或空白修复投影。"""
        async with self._factory() as session:
            if self._cipher is not None:
                page = await (await self._service(session)).page_data()
            else:
                repository = SQLAlchemyRuntimeConfigRepository(session)
                state = await repository.get_state()
                page = RuntimeConfigPage(
                    view=(
                        self._environment_snapshot.masked_view()
                        if self._environment_snapshot is not None
                        else RuntimeConfigView.empty()
                    ),
                    revision=int(state.revision),
                    active_version_id=state.active_version_id,
                    previous_version_id=state.previous_version_id,
                    source=(
                        "environment" if self._environment_snapshot is not None else "unconfigured"
                    ),
                )
            await session.commit()
            return RuntimeConfigPage(
                view=page.view,
                revision=page.revision,
                active_version_id=page.active_version_id,
                previous_version_id=page.previous_version_id,
                source=page.source,
                writable=self._writable,
                # 重建页面对象时必须带上待配可信 IP 标记，否则设置页提醒会被吞掉（Spec M1）。
                wecom_trusted_ip_pending=page.wecom_trusted_ip_pending,
            )

    async def list_version_views(
        self,
        *,
        limit: int = 20,
    ) -> list[RuntimeConfigVersionView]:
        """返回不解密历史密文的安全版本列表。"""
        async with self._factory() as session:
            repository = SQLAlchemyRuntimeConfigRepository(session)
            state = await repository.get_state()
            versions = await repository.list_versions(limit=limit)
            result = [
                RuntimeConfigVersionView(
                    version_id=int(version.id),
                    created_at=version.created_at,
                    created_by_label=("YuMi 管理员" if version.created_by is not None else "系统"),
                    status=version.status.value,
                    failure_code=version.failure_code,
                    is_active=version.id == state.active_version_id,
                    is_previous=version.id == state.previous_version_id,
                    masked_summary=dict(version.masked_summary),
                    provider_results=safe_provider_results(version.test_results),
                    wecom_trusted_ip_pending=trusted_ip_pending(version.test_results),
                )
                for version in versions
            ]
            await session.commit()
            return result

    async def create_and_test(
        self,
        command: UpdateRuntimeConfig,
        *,
        actor_id: int,
        admin_id: int,
        password: str,
        expected_session_version: int,
        expected_revision: int,
    ) -> ActivationResult:
        """用单会话保存候选，并在测试前释放事务、激活后原子提交审计。"""
        if not self._writable:
            raise RuntimeConfigUnavailableError("运行配置当前只读")
        async with self._activation_lock:
            if self._closing:
                raise RuntimeConfigUnavailableError("运行配置服务正在关闭")
            async with self._factory() as session:
                try:
                    result = await (await self._service(session)).create_and_test(
                        command,
                        actor_id=actor_id,
                        admin_id=admin_id,
                        password=password,
                        expected_session_version=expected_session_version,
                        expected_revision=expected_revision,
                    )
                except RuntimeConfigCompensationConflictError:
                    await session.commit()
                    if self._runtime_consistency_setter is not None:
                        self._runtime_consistency_setter(False)
                    raise
                except (
                    AuthenticationError,
                    RuntimeConfigConflictError,
                    RuntimeConfigTestError,
                ):
                    # 认证失败计数、失败候选和补偿审计都属于应持久化的安全结果。
                    await session.commit()
                    raise
                except Exception:
                    await session.rollback()
                    raise
                await session.commit()
                await self._mark_runtime_consistent_if_current(result.revision)
                return result

    async def rollback(
        self,
        *,
        actor_id: int,
        admin_id: int,
        password: str,
        expected_session_version: int,
        expected_revision: int,
        expected_previous_version_id: int,
    ) -> ActivationResult:
        """在单一事务中原子提交回滚指针和安全审计。"""
        if not self._writable:
            raise RuntimeConfigUnavailableError("运行配置当前只读")
        async with self._activation_lock:
            if self._closing:
                raise RuntimeConfigUnavailableError("运行配置服务正在关闭")
            async with self._factory() as session:
                try:
                    result = await (await self._service(session)).rollback(
                        actor_id=actor_id,
                        admin_id=admin_id,
                        password=password,
                        expected_session_version=expected_session_version,
                        expected_revision=expected_revision,
                        expected_previous_version_id=expected_previous_version_id,
                    )
                except RuntimeConfigCompensationConflictError:
                    await session.commit()
                    if self._runtime_consistency_setter is not None:
                        self._runtime_consistency_setter(False)
                    raise
                except (
                    AuthenticationError,
                    RuntimeConfigConflictError,
                    RuntimeConfigTestError,
                ):
                    await session.commit()
                    raise
                except Exception:
                    await session.rollback()
                    raise
                await session.commit()
                await self._mark_runtime_consistent_if_current(result.revision)
                return result


class SessionAdminCsrfService:
    """为每次 nonce 签发或消费创建独立短事务。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory
        self._issue_lock = asyncio.Lock()

    async def issue(
        self,
        purpose: str,
        *,
        admin_id: int | None,
        evict_oldest_in_scope: bool = False,
        ttl: timedelta | None = None,
    ) -> str:
        """持久化 nonce 摘要并提交后返回随机明文。"""
        # 同一应用实例串行执行清理、淘汰、计数和插入，保证活动容量硬上限。
        async with self._issue_lock, self._factory() as session:
            token = await AdminCsrfService(SQLAlchemyAdminCsrfRepository(session)).issue(
                purpose,
                admin_id=admin_id,
                evict_oldest_in_scope=evict_oldest_in_scope,
                ttl=ttl,
            )
            await session.commit()
            return token

    async def consume(
        self,
        token: str,
        purpose: str,
        *,
        admin_id: int | None,
    ) -> bool:
        """用独立事务原子消费 nonce 并立即提交结果。"""
        async with self._factory() as session:
            consumed = await AdminCsrfService(SQLAlchemyAdminCsrfRepository(session)).consume(
                token, purpose, admin_id=admin_id
            )
            await session.commit()
            return consumed

    async def is_active(
        self,
        token: str,
        purpose: str,
        *,
        admin_id: int | None,
    ) -> bool:
        """只读核对 nonce 是否仍可消费。"""
        async with self._factory() as session:
            return await AdminCsrfService(SQLAlchemyAdminCsrfRepository(session)).is_active(
                token, purpose, admin_id=admin_id
            )


class SessionEmployeeAccessVerifier:
    """每个后台请求都联合复核唯一凭证与管理员员工身份。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def get_active_admin(self, admin_id: int, employee_id: int) -> Any:
        """在短会话中读取不含密码哈希的最新管理员投影。"""
        async with self._factory() as session:
            return await SQLAlchemyEmployeeRepository(session).get_active_admin(
                admin_id,
                employee_id,
            )


class SessionApprovalPageService:
    """为每次审批读取或确认创建完整且隔离的业务服务。"""

    def __init__(
        self,
        *,
        factory: async_sessionmaker[AsyncSession],
        registry: RuntimeClientRegistry,
        sensitive_data: ApprovalSensitiveData,
    ) -> None:
        """保存数据库会话工厂、运行客户端 provider 和审批密钥服务。"""
        self._factory = factory
        self._registry = registry
        self._sensitive_data = sensitive_data

    def _service(self, session: AsyncSession, hostex: HostexClient) -> ApprovalPageService:
        """用同一会话组装权限、审批仓储和下单状态机。"""
        booking = BookingService(
            SQLAlchemyApprovalRepository(session),
            SQLAlchemyPermissionChecker(session),
            hostex,
            self._sensitive_data,
        )
        return ApprovalPageService(
            session=session,
            hostex=hostex,
            booking=booking,
            sensitive_data=self._sensitive_data,
        )

    async def get_detail(self, approval_id: int) -> dict[str, Any]:
        """在短会话中读取审批页全部数据。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            return await self._service(session, bundle.hostex).get_detail(approval_id)

    async def list_pending(self, *, offset: int, limit: int) -> list[ApprovalPageView]:
        """在短会话中按分页边界读取待处理审批。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            return await self._service(session, bundle.hostex).list_pending(
                offset=offset,
                limit=limit,
            )

    async def confirm(
        self,
        approval_id: int,
        employee_id: int,
        command: ConfirmBookingCommand,
    ) -> BookingApproval:
        """在独立会话中执行带行锁和幂等保护的确认。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            result = await self._service(session, bundle.hostex).confirm(
                approval_id,
                employee_id,
                command,
            )
            await session.commit()
            return result

    async def reject(
        self,
        approval_id: int,
        employee_id: int,
        reason: str,
    ) -> BookingApproval:
        """在独立会话中拒绝审批并把原因写入审计。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            result = await self._service(session, bundle.hostex).reject(
                approval_id,
                employee_id,
                reason,
            )
            await session.commit()
            return result

    async def backfill_reservation(
        self, approval_id: int, employee_id: int, reservation_code: str
    ) -> BookingApproval:
        """在独立会话中填入订单号并标为已预订，审计同事务提交。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            result = await self._service(session, bundle.hostex).backfill_reservation(
                approval_id, employee_id, reservation_code
            )
            await session.commit()
            return result

    async def reopen_after_review(self, approval_id: int, employee_id: int) -> BookingApproval:
        """在独立会话中反查防重后回到待审批。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            result = await self._service(session, bundle.hostex).reopen_after_review(
                approval_id, employee_id
            )
            await session.commit()
            return result

    async def recheck_after_conflict(
        self, approval_id: int, employee_id: int
    ) -> BookingApproval:
        """在独立会话中把有冲突的审批放回待审批。"""
        async with self._registry.acquire() as bundle, self._factory() as session:
            result = await self._service(session, bundle.hostex).recheck_after_conflict(
                approval_id, employee_id
            )
            await session.commit()
            return result


class SessionRoomReadinessService:
    """为房源房态写操作提供会话级门面。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def set_status_by_admin(
        self,
        property_id: int,
        administrator: Employee,
        status: RoomOperationalStatus,
    ) -> Any:
        """在同一事务内由管理员直接设定房态。"""
        async with self._factory() as session:
            repository = SQLAlchemyOperationsRepository(session)
            state = await RoomReadinessService(
                repository,
                repository,
            ).set_status_by_admin(property_id, administrator, status)
            await session.commit()
            return state


class SessionAdminDashboardService:
    """为每次总览读取创建独立只读数据库会话。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def snapshot(self, now: datetime | None = None) -> Snapshot:
        """在短会话中聚合运营快照，不提交任何数据。"""
        async with self._factory() as session:
            return await AdminDashboardService(session).snapshot(now)


class SessionLifecycleReminderAdmin:
    """为提醒的人工了结创建独立写事务，逐次提交后立即释放。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def resolve_many(
        self,
        reminder_ids: list[int],
        actor_employee_id: int,
    ) -> int:
        """在短事务中批量了结人工跟进提醒，返回实际了结数量。"""
        async with self._factory() as session:
            repository = SQLAlchemyLifecycleReminderRepository(session)
            resolved = await repository.resolve_many(reminder_ids, actor_employee_id)
            await session.commit()
            return resolved


class SessionAdminOperationsService:
    """为每次运营工作台读取创建独立只读数据库会话。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def snapshot(
        self,
        now: datetime | None = None,
        *,
        horizon_days: int = 3,
        source_synced_at: datetime | None = None,
        include_attention: bool = True,
    ) -> OperationsSnapshot:
        """在短会话中构造待关注事项与房态快照。"""
        async with self._factory() as session:
            return await AdminOperationsService(session).snapshot(
                now,
                horizon_days=horizon_days,
                source_synced_at=source_synced_at,
                include_attention=include_attention,
            )


class SessionDebugPropertyRepository:
    """用独立短会话读取调试房源，模型外联期间不持有数据库事务。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存短会话工厂。"""
        self._factory = factory

    async def get_debug_property(self, property_id: int) -> DebugProperty | None:
        """读取一个启用房源投影并立即关闭会话。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).get_debug_property(
                property_id
            )

    async def list_debug_properties(self) -> tuple[DebugProperty, ...]:
        """读取表单房源目录并立即关闭会话。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).list_debug_properties()

    async def list_debug_room_numbers(self) -> frozenset[str]:
        """读取启用房号集合并立即关闭会话，只用于调试诊断绑定可信房号。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).list_debug_room_numbers()


class SessionDebugAuditRepository:
    """在模型调用结束后用独立短事务保存调试元数据。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存短会话工厂。"""
        self._factory = factory

    async def record_debug_preview(self, **details: object) -> None:
        """写入白名单审计并提交，不与模型外联共享事务。"""
        async with self._factory() as session:
            await SQLAlchemyAdminDiagnosticsRepository(session).record_debug_preview(**details)
            await session.commit()


class SessionAdminDiagnosticsRepository:
    """为每项诊断读取创建独立短会话。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存短会话工厂。"""
        self._factory = factory

    async def job_status_counts(self) -> dict[str, int]:
        """读取任务状态计数后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).job_status_counts()

    async def configuration_revision(self) -> int:
        """读取数据库配置 revision 后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).configuration_revision()

    async def recent_job_error_codes(self, *, limit: int) -> tuple[str, ...]:
        """读取有限错误码后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).recent_job_error_codes(
                limit=limit
            )

    async def pending_due_count(self, *, now: datetime) -> int:
        """读取已到期任务数后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).pending_due_count(now=now)

    async def delivery_failure_rollup(self, *, limit: int) -> Any:
        """读取投递失败汇总后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).delivery_failure_rollup(
                limit=limit
            )

    async def list_external_calls(self, *, limit: int) -> tuple[Any, ...]:
        """读取外部调用汇总后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).list_external_calls(
                limit=limit
            )

    async def list_audits(
        self,
        *,
        offset: int,
        limit: int,
    ) -> tuple[SafeAuditEntry, ...]:
        """读取安全审计分页后立即释放连接。"""
        async with self._factory() as session:
            return await SQLAlchemyAdminDiagnosticsRepository(session).list_audits(
                offset=offset,
                limit=limit,
            )


class SessionTaskPageService:
    """为每次任务页面请求创建独立数据库会话。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        storage: PrivateFileStorage,
        upload_size_limit: int,
    ) -> None:
        """保存数据库会话工厂和私有附件限制。"""
        self._factory = factory
        self._storage = storage
        self._upload_size_limit = upload_size_limit

    @staticmethod
    def _service(session: AsyncSession) -> TaskPageService:
        """在同一事务装配任务查询、分派和状态机。"""
        repository = SQLAlchemyOperationsRepository(session)
        return TaskPageService(
            repository,
            BusinessTaskService(repository),
            SQLAlchemyJobRepository(session),
        )

    async def list_for(
        self,
        employee: Employee,
        *,
        offset: int,
        limit: int,
        filters: Any | None = None,
    ) -> list[Any]:
        """按分页边界返回当前员工可见的未关闭任务。"""
        async with self._factory() as session:
            return await self._service(session).list_for(
                employee,
                offset=offset,
                limit=limit,
                filters=filters,
            )

    async def detail_for(
        self,
        task_id: int,
        employee: Employee,
    ) -> dict[str, object]:
        """返回当前员工可见的安全详情。"""
        async with self._factory() as session:
            return await self._service(session).detail_for(task_id, employee)

    async def transition(
        self,
        task_id: int,
        employee: Employee,
        target: str,
    ) -> Any:
        """在独立事务推进任务状态。"""
        async with self._factory() as session:
            result = await self._service(session).transition(
                task_id,
                employee,
                target,
            )
            await session.commit()
            return result

    async def assign(
        self,
        task_id: int,
        employee: Employee,
        *,
        assigned_employee_id: int,
        property_id: int,
        service_date: date,
    ) -> Any:
        """在独立事务补齐信息并分派任务。"""
        async with self._factory() as session:
            result = await self._service(session).assign(
                task_id,
                employee,
                assigned_employee_id=assigned_employee_id,
                property_id=property_id,
                service_date=service_date,
            )
            await session.commit()
            return result

    async def assignment_options(self) -> dict[str, list[object]]:
        """返回启用员工和房间选项。"""
        async with self._factory() as session:
            return await self._service(session).assignment_options()

    async def create_manual(
        self,
        employee: Employee,
        *,
        task_type: BusinessTaskType,
        property_id: int,
        service_date: date,
        description: str,
        assigned_employee_id: int | None = None,
    ) -> Any:
        """在独立事务手动创建任务并提交。"""
        async with self._factory() as session:
            result = await self._service(session).create_manual(
                employee,
                task_type=task_type,
                property_id=property_id,
                service_date=service_date,
                description=description,
                assigned_employee_id=assigned_employee_id,
            )
            await session.commit()
            return result

    async def update_checklist(
        self,
        task_id: int,
        employee: Employee,
        checklist: dict[str, bool],
    ) -> Any:
        """在独立事务保存执行员工检查清单。"""
        async with self._factory() as session:
            result = await self._service(session).update_checklist(
                task_id,
                employee,
                checklist,
            )
            await session.commit()
            return result

    async def upload_photo(
        self,
        task_id: int,
        employee: Employee,
        stream: BinaryIO,
        content_type: str,
    ) -> Any:
        """先校验任务权限，再保存文件引用；事务失败时清理孤儿文件。"""
        stored: StoredPrivateFile | None = None
        try:
            async with self._factory() as session:
                service = self._service(session)
                await service.require_evidence_editor(task_id, employee)
                stored = await self._storage.save_image(
                    stream,
                    content_type,
                    self._upload_size_limit,
                )
                repository = SQLAlchemyOperationsRepository(session)
                attachment = await repository.add_task_attachment(
                    task_id=task_id,
                    file_id=stored.file_id,
                    uploaded_by=employee.id,
                )
                await session.commit()
                return attachment
        except Exception:
            if stored is not None:
                self._storage.delete(stored.file_id)
            raise

    async def mark_ready(self, task_id: int, employee: Employee) -> Any:
        """在同一事务锁定任务和房态并标记可入住。"""
        async with self._factory() as session:
            repository = SQLAlchemyOperationsRepository(session)
            credential_repository = SQLAlchemyCredentialDeliveryRepository(session)
            state = await RoomReadinessService(
                repository,
                repository,
                CredentialDeliveryService(
                    credential_repository,
                    SQLAlchemyJobRepository(session),
                ),
                # 凭证发给当天入住的客人，而不是任务自带的退房订单。
                check_in_orders=repository,
                manual_followup=repository,
            ).mark_ready(task_id, employee)
            await session.commit()
            return state

    async def revoke_ready(self, task_id: int, employee: Employee) -> Any:
        """由管理员撤回任务关联房间的可入住状态。"""
        async with self._factory() as session:
            repository = SQLAlchemyOperationsRepository(session)
            task = await repository.get_task(task_id)
            if task is None:
                raise LookupError("任务不存在")
            if task.property_id is None:
                raise ValueError("任务尚未关联房间")
            state = await RoomReadinessService(
                repository,
                repository,
            ).revoke_ready(task.property_id, employee)
            await session.commit()
            return state

    async def archive(self, task_id: int, employee: Employee) -> None:
        """在会话内把单条终态任务移入归档。"""
        async with self._factory() as session:
            await self._service(session).archive(task_id, employee)
            await session.commit()

    async def restore(self, task_id: int, employee: Employee) -> None:
        """在会话内把任务移出归档。"""
        async with self._factory() as session:
            await self._service(session).restore(task_id, employee)
            await session.commit()

    async def purge(self, task_id: int, employee: Employee) -> None:
        """永久删除一条已归档任务；照片清理登记进同一事务，提交后才执行。

        此前是先删磁盘照片再删数据库行，理由是「反过来失败只留下一条指向缺失
        文件的记录，可以修复」。但那句话对记录成立，对照片不成立：提交失败时
        数据库回滚、照片却已经没了，没有备份就无法重建原图。现在删库与清理
        登记一起提交，照片由 worker 在提交之后幂等删除，失败保留重试依据。
        """
        async with self._factory() as session:
            await self._service(session).purge(task_id, employee)
            await session.commit()

    async def assign_many(
        self,
        task_ids: list[int],
        employee: Employee,
        assigned_employee_id: int,
    ) -> int:
        """在同一事务内批量分派，任一条失败则整批回滚。"""
        async with self._factory() as session:
            assigned = await self._service(session).assign_many(
                task_ids,
                employee,
                assigned_employee_id,
            )
            await session.commit()
            return assigned

    async def cancel_many(
        self,
        task_ids: list[int],
        employee: Employee,
    ) -> int:
        """在同一事务内批量取消，任一条失败则整批回滚。"""
        async with self._factory() as session:
            cancelled = await self._service(session).cancel_many(task_ids, employee)
            await session.commit()
            return cancelled

    async def purge_many(
        self,
        task_ids: list[int],
        employee: Employee,
    ) -> int:
        """永久删除勾选的已归档任务；照片清理与删库同事务，提交后才执行。"""
        async with self._factory() as session:
            purged = await self._service(session).purge_many(task_ids, employee)
            await session.commit()
            return purged

    async def archive_many(
        self,
        employee: Employee,
        task_ids: list[int],
    ) -> int:
        """在会话内按显式勾选归档，返回归档数量。"""
        async with self._factory() as session:
            archived = await self._service(session).archive_many(
                employee,
                task_ids,
            )
            await session.commit()
            return archived

    async def archive_filtered(
        self,
        employee: Employee,
        filters: TaskFilters,
    ) -> int:
        """在会话内按筛选条件批量归档，返回归档数量。"""
        async with self._factory() as session:
            archived = await self._service(session).archive_filtered(
                employee,
                filters,
            )
            await session.commit()
            return archived

    async def file_for(
        self,
        file_id: str,
        employee: Employee,
    ) -> StoredPrivateFile:
        """数据库授权通过后才解析服务器私有文件。"""
        async with self._factory() as session:
            await self._service(session).require_attachment_visible(
                file_id,
                employee,
            )
        return self._storage.open_for_read(file_id)


class SessionPropertyAdminService:
    """为每次房源管理请求创建独立事务并协调私有二维码。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        cipher: SensitiveDataCipher,
        storage: PrivateFileStorage,
        upload_size_limit: int,
    ) -> None:
        """保存数据库、加密和私有文件依赖。"""
        self._factory = factory
        self._cipher = cipher
        self._storage = storage
        self._upload_size_limit = upload_size_limit

    def _service(self, session: AsyncSession) -> PropertyAdminService:
        """在当前事务装配房源管理服务。"""
        return PropertyAdminService(session, self._cipher)

    async def list_all(self, employee: Employee) -> list[Any]:
        """返回管理员可见房源列表。"""
        async with self._factory() as session:
            return await self._service(session).list_all(employee)

    async def detail_for(
        self,
        property_id: int,
        employee: Employee,
    ) -> dict[str, object]:
        """返回不含凭证明文的房源详情。"""
        async with self._factory() as session:
            return await self._service(session).detail_for(
                property_id,
                employee,
            )

    async def update_profile(
        self,
        property_id: int,
        employee: Employee,
        fields: PropertyFields,
    ) -> Any:
        """在独立事务更新房源运营资料。"""
        async with self._factory() as session:
            result = await self._service(session).update_profile(
                property_id,
                employee,
                fields,
            )
            await session.commit()
            return result

    async def replace_credentials(
        self,
        property_id: int,
        employee: Employee,
        password: str,
        guide: str,
        stream: BinaryIO,
        content_type: str,
    ) -> Any:
        """先验证管理员并保存二维码，事务失败时删除新文件。"""
        PropertyAdminService.require_admin(employee)
        stored: StoredPrivateFile | None = None
        try:
            stored = await self._storage.save_image(
                stream,
                content_type,
                self._upload_size_limit,
            )
            async with self._factory() as session:
                credential = await self._service(session).replace_credentials(
                    property_id,
                    employee,
                    password=password,
                    guide=guide,
                    qr_file_id=stored.file_id,
                )
                await session.commit()
                return credential
        except Exception:
            if stored is not None:
                self._storage.delete(stored.file_id)
            raise

    async def replace_welcome_image(
        self,
        property_id: int,
        employee: Employee,
        stream: BinaryIO | None,
        content_type: str = "",
    ) -> None:
        """上传或清除欢迎图片（stream 为空即清除）；旧文件在同一事务登记清理。"""
        PropertyAdminService.require_admin(employee)
        stored: StoredPrivateFile | None = None
        try:
            if stream is not None:
                if content_type.lower() not in KNOWLEDGE_IMAGE_TYPES:
                    raise ValueError("只支持 JPG 或 PNG 图片")
                stored = await self._storage.save_image(
                    stream,
                    content_type,
                    min(self._upload_size_limit, KNOWLEDGE_IMAGE_MAX_BYTES),
                )
            async with self._factory() as session:
                previous = await self._service(session).set_welcome_image(
                    property_id,
                    employee,
                    stored.file_id if stored is not None else None,
                )
                if previous:
                    await SQLAlchemyJobRepository(session).enqueue(
                        ATTACHMENT_CLEANUP_JOB_TYPE,
                        {"file_ids": [previous]},
                        dedupe_key=f"welcome-image-cleanup:{previous}",
                    )
                await session.commit()
        except Exception:
            if stored is not None:
                self._storage.delete(stored.file_id)
            raise

    async def welcome_image_for(
        self,
        property_id: int,
        employee: Employee,
    ) -> StoredPrivateFile:
        """管理员预览欢迎图片。"""
        async with self._factory() as session:
            file_id = await self._service(session).welcome_image_file_id(property_id, employee)
        return self._storage.open_for_read(file_id)

    async def qr_for(
        self,
        property_id: int,
        employee: Employee,
    ) -> StoredPrivateFile:
        """数据库授权并定位当前版本后读取私有二维码。"""
        async with self._factory() as session:
            file_id = await self._service(session).active_qr_file_id(
                property_id,
                employee,
            )
        return self._storage.open_for_read(file_id)

    async def showcase_for(self, property_id: int, employee: Employee) -> ShowcaseView:
        """返回「小程序展示」页签数据（小程序住客自助 Spec F2）。"""
        async with self._factory() as session:
            return await RoomShowcaseAdminService(session).view(property_id, employee)

    async def save_showcase(
        self, property_id: int, employee: Employee, form: ShowcaseForm
    ) -> None:
        """保存房间介绍文字资料。"""
        async with self._factory() as session:
            await RoomShowcaseAdminService(session).save(property_id, employee, form)
            await session.commit()

    async def add_showcase_photo(
        self,
        property_id: int,
        employee: Employee,
        stream: BinaryIO,
        content_type: str,
    ) -> None:
        """去除元数据后落盘并登记照片；登记失败时删掉刚写的文件，不留孤儿。"""
        PropertyAdminService.require_admin(employee)
        # 照片会公开给任何人，先去掉 EXIF GPS 等元数据再保存（Spec F4）。
        stored = await save_public_image(
            self._storage, stream, content_type, self._upload_size_limit
        )
        try:
            async with self._factory() as session:
                await RoomShowcaseAdminService(session).add_photo(
                    property_id, employee, stored.file_id
                )
                await session.commit()
        except BaseException:
            self._storage.delete(stored.file_id)
            raise

    async def delete_showcase_photo(
        self, property_id: int, employee: Employee, photo_id: int
    ) -> None:
        """删除照片记录，并在同一事务登记文件清理任务。"""
        async with self._factory() as session:
            file_id = await RoomShowcaseAdminService(session).delete_photo(
                property_id, employee, photo_id
            )
            await SQLAlchemyJobRepository(session).enqueue(
                ATTACHMENT_CLEANUP_JOB_TYPE,
                {"file_ids": [file_id]},
                dedupe_key=f"room-showcase-photo-cleanup:{file_id}",
            )
            await session.commit()

    async def reorder_showcase_photos(
        self, property_id: int, employee: Employee, orders: dict[int, str]
    ) -> None:
        """整体更新照片排序号。"""
        async with self._factory() as session:
            await RoomShowcaseAdminService(session).reorder_photos(property_id, employee, orders)
            await session.commit()

    async def showcase_photo_for(
        self, property_id: int, employee: Employee, photo_id: int
    ) -> StoredPrivateFile:
        """后台预览照片。"""
        async with self._factory() as session:
            file_id = await RoomShowcaseAdminService(session).photo_file_id(
                property_id, employee, photo_id
            )
        return self._storage.open_for_read(file_id)


class SessionCustomerAdminService:
    """为每次客户 CRM 请求创建独立数据库事务。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        cipher: SensitiveDataCipher,
        *,
        tag_sync_enabled: bool = False,
        registry: RuntimeClientRegistry | None = None,
    ) -> None:
        """保存数据库会话工厂、脱敏服务和标签同步开关。"""
        self._factory = factory
        self._cipher = cipher
        self._tag_sync_enabled = tag_sync_enabled
        self._registry = registry

    def _service(
        self,
        session: AsyncSession,
        *,
        tag_sync_enabled: bool | None = None,
    ) -> CustomerAdminService:
        """在同一事务装配客户仓储和持久化任务队列。"""
        return CustomerAdminService(
            SQLAlchemyCustomerRepository(session),
            self._cipher,
            SQLAlchemyJobRepository(session),
            release_repository=SQLAlchemyOperationsRepository(session),
            tag_sync_enabled=(
                self._tag_sync_enabled if tag_sync_enabled is None else tag_sync_enabled
            ),
        )

    async def clear_test_data(self, customer_id: int, administrator: Employee) -> dict[str, int]:
        """在一个事务里清空测试号的聊天与订单，失败整批回滚。"""
        async with self._factory() as session:
            counts = await self._service(session).clear_test_data(customer_id, administrator)
            await session.commit()
            return counts

    async def release_conversation(
        self, customer_id: int, conversation_id: int, administrator: Employee,
    ) -> None:
        """在客户操作事务内检查权限并交还会话。"""
        async with self._factory() as session:
            await self._service(session).release_conversation(
                customer_id, conversation_id, administrator,
            )
            await session.commit()

    async def list_customers(
        self,
        query: Any | None,
        administrator: Employee,
        *,
        offset: int,
        limit: int,
        prioritized: bool = False,
    ) -> list[Any]:
        """按分页边界返回脱敏客户卡片；prioritized 只由客户主列表传入。"""
        async with self._factory() as session:
            return await self._service(session).list_customers(
                query,
                administrator,
                offset=offset,
                limit=limit,
                prioritized=prioritized,
            )

    async def get_detail(
        self,
        customer_id: Any,
        administrator: Employee,
    ) -> dict[str, Any]:
        """返回脱敏客户详情。"""
        async with self._factory() as session:
            return await self._service(session).get_detail(
                customer_id,
                administrator,
            )

    async def get_merge_detail(
        self,
        suggestion_id: int,
        administrator: Employee,
    ) -> dict[str, Any]:
        """返回脱敏合并人工复核信息。"""
        async with self._factory() as session:
            return await self._service(session).get_merge_detail(
                suggestion_id,
                administrator,
            )

    async def set_tags(
        self,
        customer_id: int,
        tag_ids: list[int],
        administrator: Employee,
    ) -> None:
        """在同一事务先保存本地标签，再按需登记同步任务。"""
        if self._registry is None:
            async with self._factory() as session:
                await self._service(session).set_tags(
                    customer_id,
                    tag_ids,
                    administrator,
                )
                await session.commit()
            return
        async with self._registry.acquire() as bundle, self._factory() as session:
            await self._service(
                session,
                tag_sync_enabled=bundle.contact_client is not None,
            ).set_tags(customer_id, tag_ids, administrator)
            await session.commit()

    async def create_manual_merge(
        self,
        source_customer_id: int,
        target_customer_id: int,
        administrator: Employee,
    ) -> int:
        """创建手动建议并提交，实际迁移仍等待二次确认。"""
        async with self._factory() as session:
            suggestion_id = await self._service(session).create_manual_merge(
                source_customer_id,
                target_customer_id,
                administrator,
            )
            await session.commit()
            return suggestion_id

    async def update_note(
        self,
        customer_id: int,
        note: str,
        administrator: Employee,
    ) -> None:
        """提交客户员工备注。"""
        async with self._factory() as session:
            await self._service(session).update_note(
                customer_id,
                note,
                administrator,
            )
            await session.commit()

    async def update_summary(
        self,
        customer_id: int,
        administrator: Employee,
        *,
        short_summary: str,
        long_summary: str,
        expected_version: int,
    ) -> None:
        """提交管理员更正后的客户摘要。"""
        async with self._factory() as session:
            await self._service(session).update_summary(
                customer_id,
                administrator,
                short_summary=short_summary,
                long_summary=long_summary,
                expected_version=expected_version,
            )
            await session.commit()

    async def refresh_context(
        self,
        customer_id: int,
        administrator: Employee,
        *,
        now: datetime,
    ) -> None:
        """把该客户的摘要与记忆重算排入后台队列。"""
        async with self._factory() as session:
            await self._service(session).refresh_context(
                customer_id,
                administrator,
                now=now,
            )
            await session.commit()

    async def delete_summary(
        self,
        customer_id: int,
        administrator: Employee,
    ) -> None:
        """删除客户摘要并提交最小审计。"""
        async with self._factory() as session:
            await self._service(session).delete_summary(
                customer_id,
                administrator,
            )
            await session.commit()

    async def review_memory(
        self,
        customer_id: int,
        memory_id: int,
        administrator: Employee,
        *,
        decision: str,
        expected_version: int,
    ) -> None:
        """按页面版本提交管理员对单条客户记忆的复核决定。"""
        async with self._factory() as session:
            await self._service(session).review_memory(
                customer_id,
                memory_id,
                administrator,
                decision=decision,
                expected_version=expected_version,
            )
            await session.commit()

    async def review_merge(
        self,
        suggestion_id: int,
        administrator: Employee,
        *,
        accepted: bool,
    ) -> None:
        """提交管理员对客户合并建议的明确决定。"""
        async with self._factory() as session:
            await self._service(session).review_merge(
                suggestion_id,
                administrator,
                accepted=accepted,
            )
            await session.commit()


class SessionKnowledgeAdminService:
    """为每次管理操作使用独立数据库会话。"""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        storage: PrivateFileStorage | None = None,
        upload_size_limit: int = KNOWLEDGE_IMAGE_MAX_BYTES,
    ) -> None:
        """保存数据库会话工厂与配图私有存储；未配置存储时配图功能不可用。"""
        self._factory = factory
        self._storage = storage
        self._upload_size_limit = min(upload_size_limit, KNOWLEDGE_IMAGE_MAX_BYTES)

    def _require_storage(self) -> PrivateFileStorage:
        """配图读写都依赖私有存储。"""
        if self._storage is None:
            raise RuntimeError("知识配图存储尚未配置")
        return self._storage

    async def list_images(self, entry_id: int) -> list[Any]:
        """按发送顺序返回条目配图。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).list_images(entry_id)

    async def upload_image(
        self,
        entry_id: int,
        employee_id: int,
        stream: BinaryIO,
        content_type: str,
    ) -> Any:
        """先校验格式再保存文件；登记失败（如配图已满）时删除刚存的文件。"""
        if content_type.lower() not in KNOWLEDGE_IMAGE_TYPES:
            raise ValueError("只支持 JPG 或 PNG 图片")
        storage = self._require_storage()
        stored: StoredPrivateFile | None = None
        try:
            stored = await storage.save_image(stream, content_type, self._upload_size_limit)
            async with self._factory() as session:
                return await KnowledgeAdminService(session).add_image(
                    entry_id,
                    employee_id,
                    file_id=stored.file_id,
                    content_type=stored.content_type,
                    size=stored.size,
                )
        except Exception:
            if stored is not None:
                storage.delete(stored.file_id)
            raise

    async def delete_image(self, entry_id: int, image_id: int, employee_id: int) -> None:
        """删除配图记录；文件由同事务登记的清理任务在提交后删除。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).delete_image(entry_id, image_id, employee_id)

    async def move_image(
        self, entry_id: int, image_id: int, direction: str, employee_id: int
    ) -> None:
        """调整配图发送顺序。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).move_image(
                entry_id, image_id, direction, employee_id
            )

    async def image_file(self, entry_id: int, image_id: int) -> StoredPrivateFile:
        """确认配图属于该条目后返回私有文件。"""
        async with self._factory() as session:
            image = await KnowledgeAdminService(session).get_image(entry_id, image_id)
        return self._require_storage().open_for_read(image.file_id)

    async def list_properties(self) -> list[Any]:
        """读取知识范围表单可选房源，不修改真实房源。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).list_properties()

    async def list_all(
        self,
        *,
        offset: int,
        limit: int,
        query: str | None = None,
        enabled: bool | None = None,
        category: str | None = None,
        room: str | None = None,
        section: str | None = None,
    ) -> list[Any]:
        """按分页边界返回知识条目。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).list_all(
                offset=offset,
                limit=limit,
                query=query,
                enabled=enabled,
                category=category,
                room=room,
                section=section,
            )

    async def section_counts(
        self,
        *,
        query: str | None = None,
        enabled: bool | None = None,
        category: str | None = None,
    ) -> dict[str, int]:
        """当前筛选下各分区命中数与全库待审核总数。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).section_counts(
                query=query, enabled=enabled, category=category
            )

    async def room_entry_counts(
        self,
        *,
        query: str | None = None,
        enabled: bool | None = None,
        category: str | None = None,
    ) -> dict[int, int]:
        """当前筛选下各房间的专属知识条数。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).room_entry_counts(
                query=query, enabled=enabled, category=category
            )

    async def list_categories(
        self, *, section: str | None = None, room: str | None = None
    ) -> list[tuple[str, int]]:
        """已有分类及条数。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).list_categories(
                section=section, room=room
            )

    async def image_counts_for_entries(self, entry_ids: list[int]) -> dict[int, int]:
        """一次查询本页条目的配图数量。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).image_counts_for_entries(entry_ids)

    async def get_detail(self, entry_id: int) -> Any:
        """在独立只读会话中返回知识详情。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).get_detail(entry_id)

    async def create(self, employee_id: int, **fields: Any) -> Any:
        """创建知识并由底层服务提交审计。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).create(employee_id, **fields)

    async def create_for_rooms(
        self, employee_id: int, property_ids: list[int], **fields: Any
    ) -> list[Any]:
        """在一个事务里为多个房间各建一条知识，失败整批回滚。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).create_for_rooms(
                employee_id, property_ids, **fields
            )

    async def set_scope(self, entry_id: int, employee_id: int, target_scope: str) -> Any:
        """把范围待审核的条目快捷定界。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).set_scope(
                entry_id, employee_id, target_scope
            )

    async def copy_to_rooms(
        self,
        entry_id: int,
        employee_id: int,
        property_ids: list[int],
        *,
        copy_images: bool,
    ) -> CopyResult:
        """跨房复制的四步状态机（知识库重构 Spec §3.2(4)）。

        1. 短会话只读校验源条目、目标房间并记下源配图快照；
        2. 事务外为每个目标房物理拷贝每张源图，任一失败即删掉已拷出的全部文件；
        3. 新会话锁住源条目复核快照并写入停用草稿与配图记录，提交前任何异常都回滚
           并删除拷出的文件；
        4. 提交本身失败时不删文件：此时无法判断是否已落库，宁可留下孤儿文件也不
           制造指向不存在文件的配图记录。
        """
        async with self._factory() as session:
            snapshot = await KnowledgeAdminService(session).copy_snapshot(
                entry_id, property_ids, copy_images=copy_images
            )
        created: list[str] = []
        copied: list[list[str]] = [[] for _ in snapshot.property_ids]
        if snapshot.images:
            storage = self._require_storage()
            try:
                for files in copied:
                    for image in snapshot.images:
                        stored = storage.copy_image(image.file_id)
                        created.append(stored.file_id)
                        files.append(stored.file_id)
            except Exception as error:
                self._discard_files(created)
                raise KnowledgeFormError(
                    "复制配图失败（源图片可能已被删除），请刷新页面后重试；"
                    "也可以取消「同时复制配图」只复制文字"
                ) from error
        async with self._factory() as session:
            try:
                result = await KnowledgeAdminService(session).prepare_copies(
                    snapshot, copied, employee_id
                )
            except BaseException:
                await session.rollback()
                self._discard_files(created)
                raise
            try:
                await session.commit()
            except BaseException as error:
                logger.warning(
                    "知识跨房复制提交失败，保留已拷贝的配图文件：entry_id=%s file_count=%s "
                    "error_type=%s",
                    entry_id,
                    len(created),
                    type(error).__name__,
                    exc_info=error,
                )
                raise
        return result

    def _discard_files(self, file_ids: list[str]) -> None:
        """删除跨房复制中途拷出的文件；单个删除失败只记日志，不掩盖原始错误。"""
        if not file_ids:
            return
        storage = self._require_storage()
        for file_id in file_ids:
            try:
                storage.delete(file_id)
            except Exception as error:
                logger.warning(
                    "清理跨房复制的配图副本失败：error_type=%s",
                    type(error).__name__,
                    exc_info=error,
                )

    async def update(self, entry_id: int, employee_id: int, **fields: Any) -> Any:
        """更新知识并由底层服务提交审计。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).update(entry_id, employee_id, **fields)

    async def set_enabled(self, entry_id: int, employee_id: int, enabled: bool) -> None:
        """切换知识启用状态。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).set_enabled(entry_id, employee_id, enabled)

    async def delete_entry(self, entry_id: int, employee_id: int) -> None:
        """在独立事务中永久删除知识，配图文件由提交后的清理任务删除。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).delete_entry(entry_id, employee_id)

    async def list_candidates(self, *, offset: int, limit: int) -> list[Any]:
        """按分页边界返回管理员可审核的高频 FAQ 候选。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).list_candidates(
                offset=offset,
                limit=limit,
            )

    async def convert_candidate(
        self,
        candidate_id: int,
        employee_id: int,
        **fields: Any,
    ) -> Any:
        """在独立会话中把管理员修改后的候选转为正式知识。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).convert_candidate(
                candidate_id,
                employee_id,
                **fields,
            )

    async def snooze_candidate(
        self,
        candidate_id: int,
        employee_id: int,
    ) -> None:
        """在独立会话中关闭候选三十天。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).snooze_candidate(
                candidate_id,
                employee_id,
            )

    async def list_referrals(self, *, limit: int = 50, offset: int = 0) -> list[Any]:
        """资料核实列表（Spec 2026-10-08 fix2 §2.6(5)）。"""
        async with self._factory() as session:
            return list(await KnowledgeAdminService(session).list_referrals(
                limit=limit, offset=offset,
            ))

    async def count_open_referrals(self) -> int:
        """待处理的资料核实数量。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).count_open_referrals()

    async def referral_detail(self, referral_id: int) -> Any:
        """资料核实详情。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).referral_detail(referral_id)

    async def start_referral_draft(self, referral_id: int, employee_id: int) -> None:
        """在独立事务中换代、冻结来源并入队草稿任务。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).start_referral_draft(referral_id, employee_id)

    async def convert_referral(
        self,
        referral_id: int,
        employee_id: int,
        *,
        generation: int,
        reviewed: bool,
        **fields: Any,
    ) -> Any:
        """在独立事务中把已整理的草稿入库。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).convert_referral(
                referral_id, employee_id, generation=generation, reviewed=reviewed, **fields
            )

    async def convert_referral_manually(
        self,
        referral_id: int,
        employee_id: int,
        *,
        generation: int,
        **fields: Any,
    ) -> Any:
        """在独立事务中把管理员自己填写的答案入库（资料核实手填 Spec M3）。"""
        async with self._factory() as session:
            return await KnowledgeAdminService(session).convert_referral_manually(
                referral_id, employee_id, generation=generation, **fields
            )

    async def close_referral(self, referral_id: int, employee_id: int) -> None:
        """在独立事务中关闭为「不入库」。"""
        async with self._factory() as session:
            await KnowledgeAdminService(session).close_referral(referral_id, employee_id)


class SessionComplaintAdminService:
    """为每次客诉页面操作使用独立事务。"""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        """保存数据库会话工厂。"""
        self._factory = factory

    async def list_open(self, *, offset: int, limit: int) -> list[Any]:
        """在独立只读会话中分页读取待处理客诉。"""
        async with self._factory() as session:
            return await ComplaintAdminService(
                session,
                TransactionalOutboxWeCom(session, source_message_id="complaint:list"),
            ).list_open(offset=offset, limit=limit)

    async def get_detail(
        self,
        review_id: int,
        *,
        before_message_id: int | None = None,
    ) -> dict[str, Any]:
        """读取客诉详情。"""
        async with self._factory() as session:
            return await ComplaintAdminService(
                session,
                TransactionalOutboxWeCom(session, source_message_id=f"complaint:{review_id}"),
            ).get_detail(review_id, before_message_id=before_message_id)

    async def update_draft(self, review_id: int, version: int, draft: str) -> None:
        """保存客诉草稿并提交。"""
        async with self._factory() as session:
            await ComplaintAdminService(
                session,
                TransactionalOutboxWeCom(session, source_message_id=f"complaint:{review_id}"),
            ).update_draft(review_id, version, draft)
            await session.commit()

    async def send(self, review_id: int, version: int, draft: str, employee_id: int) -> None:
        """登记客人回复、状态和审计。"""
        async with self._factory() as session:
            review = await SQLAlchemyComplaintRepository(session).get(review_id)
            delivery_phase = (
                f"retry-{review.version}"
                if review is not None and review.status is ComplaintReviewStatus.DELIVERY_FAILED
                else None
            )
            await ComplaintAdminService(
                session,
                TransactionalOutboxWeCom(
                    session,
                    source_message_id=f"complaint:{review_id}",
                    delivery_phase=delivery_phase,
                ),
            ).send(review_id, version, draft, employee_id)
            await session.commit()

    async def return_for_analysis(self, review_id: int, version: int, employee_id: int) -> None:
        """退回分析并提交审计。"""
        async with self._factory() as session:
            await ComplaintAdminService(
                session,
                TransactionalOutboxWeCom(session, source_message_id=f"complaint:{review_id}"),
            ).return_for_analysis(review_id, version, employee_id)
            await session.commit()

    async def cancel(self, review_id: int, version: int, employee_id: int) -> None:
        """关闭客诉并提交审计。"""
        async with self._factory() as session:
            await ComplaintAdminService(
                session,
                TransactionalOutboxWeCom(session, source_message_id=f"complaint:{review_id}"),
            ).cancel(review_id, version, employee_id)
            await session.commit()


def _register_faq_draft_handler(
    handlers: dict[str, JobHandler],
    session: AsyncSession,
    factory: Callable[[AsyncSession], JobHandler] | None,
) -> None:
    """为当前 worker 事务按需注册 FAQ 草稿处理器。"""
    if factory is not None:
        handlers["faq_draft_generate"] = factory(session)


def _register_hostex_event_handler(
    handlers: dict[str, JobHandler],
    session: AsyncSession,
    factory: Callable[[AsyncSession], JobHandler] | None,
) -> None:
    """为当前 worker 事务按需注册百居易事件处理器。"""
    if factory is not None:
        handlers["hostex_event"] = factory(session)


def _register_lifecycle_handler(
    handlers: dict[str, JobHandler],
    session: AsyncSession,
    factory: Callable[[AsyncSession], JobHandler] | None,
) -> None:
    """为当前 worker 事务按需注册入住生命周期发送处理器。"""
    if factory is not None:
        handlers["lifecycle_send"] = factory(session)


def _register_credential_part_handler(
    handlers: dict[str, JobHandler],
    session: AsyncSession,
    factory: Callable[[AsyncSession], JobHandler] | None,
) -> None:
    """为当前 worker 事务按需注册凭证单部件发送处理器。"""
    if factory is not None:
        handlers["credential_send_part"] = factory(session)


def _build_attachment_cleanup_handler(
    storage: PrivateFileStorage,
) -> JobHandler:
    """返回删除任务照片的幂等处理器。

    只在数据库删除提交之后执行，因此文件不存在本身就是正确结果——存储的
    delete 用的是 unlink(missing_ok=True)。任一编号删除失败都让整条任务重试，
    保留可观测的待清理记录，而不是让照片变成无人认领的孤儿文件。
    """

    async def handle(payload: dict[str, Any]) -> None:
        for file_id in payload.get("file_ids", []):
            storage.delete(str(file_id))

    return handle


def _register_customer_tag_handler(
    handlers: dict[str, JobHandler],
    session: AsyncSession,
    factory: Callable[[AsyncSession], JobHandler] | None,
) -> None:
    """在配置客户联系 Secret 后注册标签同步处理器。"""
    if factory is not None:
        handlers["customer_tag_sync"] = factory(session)


def _record_committed_job_heartbeat(
    app: FastAPI,
    job: Any,
    *,
    now_provider: Callable[[], datetime] | None = None,
) -> None:
    """在任务最终提交后刷新对应业务链路的成功心跳。"""
    if job.job_type != "hostex_event":
        return
    completed_at = (now_provider or (lambda: datetime.now(UTC)))()
    # 单笔事件只证明回调链路正常。全店房态、对账与提醒调度的时间由完整轮询更新。
    app.state.hostex_webhook_last_success = completed_at


@dataclass(frozen=True, slots=True)
class RuntimeWorkerBindings:
    """固定单个job revision所需的企业微信处理器和业务handler。"""

    sync_handler: WeComSyncJobHandler
    wecom: WeComApiClient
    handlers: dict[str, JobHandler]


async def _run_worker_loop(
    app: FastAPI,
    *,
    factory: async_sessionmaker[AsyncSession],
    handler: WeComSyncJobHandler | None = None,
    wecom: WeComApiClient | None = None,
    registry: RuntimeClientRegistry | None = None,
    runtime_handler_factory: (Callable[[AsyncSession, RuntimeClientBundle], Any] | None) = None,
    faq_draft_handler_factory: (Callable[[AsyncSession], JobHandler] | None) = None,
    complaint_review_handler_factory: (Callable[[AsyncSession], JobHandler] | None) = None,
    hostex_event_handler_factory: (Callable[[AsyncSession], JobHandler] | None) = None,
    credential_part_handler_factory: (Callable[[AsyncSession], JobHandler] | None) = None,
    customer_tag_handler_factory: (Callable[[AsyncSession], JobHandler] | None) = None,
    # 照片清理不需要数据库会话，注入成品 handler 而不是工厂。
    attachment_cleanup_handler: JobHandler | None = None,
    lifecycle_handler_factory: (Callable[[AsyncSession], JobHandler] | None) = None,
    deferred_message_handler: JobHandler | None = None,
    included_job_types: set[str] | None = None,
    excluded_job_types: set[str] | None = None,
    recover_stale: bool = True,
) -> None:
    """持续领取本分片作业，启动时和此后每隔 30 秒恢复过期锁。"""
    next_recovery: float | None = None
    while True:
        runtime_lease: Any | None = None
        try:
            runtime_bundle: RuntimeClientBundle | None = None
            if registry is not None:
                runtime_lease = registry.acquire()
                runtime_bundle = await runtime_lease.__aenter__()
            async with factory() as session:
                if runtime_bundle is not None:
                    if runtime_handler_factory is None:
                        raise RuntimeError("运行时worker工厂尚未配置")
                    bindings = await runtime_handler_factory(session, runtime_bundle)
                    cycle_handler = bindings.sync_handler
                    cycle_wecom = bindings.wecom
                    runtime_handlers = bindings.handlers
                else:
                    if handler is None or wecom is None:
                        raise RuntimeError("固定worker客户端尚未配置")
                    cycle_handler = handler
                    cycle_wecom = wecom
                    runtime_handlers = {}
                repository = SQLAlchemyJobRepository(
                    session,
                    included_job_types=included_job_types,
                    excluded_job_types=excluded_job_types,
                )
                if recover_stale and (next_recovery is None or time.monotonic() >= next_recovery):
                    # 预订审批没有任务类型分片，只由通用 worker 负责恢复。
                    if included_job_types is None:
                        await SQLAlchemyApprovalRepository(session).recover_stale_creating(
                            before=datetime.now(UTC) - CREATING_STALE_AFTER
                        )
                    await repository.recover_stale(before=datetime.now(UTC) - timedelta(minutes=5))
                    await session.commit()
                    # 提交完成才开始计时，数据库故障后下一轮仍立即尝试恢复。
                    next_recovery = time.monotonic() + 30

                async def send_guest(
                    payload: dict[str, Any],
                    client: WeComApiClient = cycle_wecom,
                ) -> None:
                    """发送客人回复并回写真实 msgid，同时更新客诉投递状态。"""
                    source_message_id = str(payload.get("source_message_id", ""))
                    if await _guest_reply_is_stale(session, payload):
                        await _settle_retry_origin(session, payload)
                        # 生成阶段的过时判定管不到排队期间：入队时有效的回复，可能
                        # 在真正出站前已经被新的客人消息或人工回复取代，发出去就会
                        # 打断人工、或回答一个已经不成立的问题。这里记可审计的跳过
                        # 原因，不记作已发送。外部请求一旦发起无法撤回，因此这道
                        # 校验只覆盖已经入库的活动，不承诺消除全部并发时间窗。
                        logger.info(
                            "跳过已过时的客人回复：source_message_id=%s",
                            source_message_id,
                        )
                        await _record_complaint_delivery(
                            session,
                            source_message_id,
                            outbox_id=str(payload.get("outbox_id", "")) or None,
                            delivered=False,
                            error_code="superseded_before_send",
                        )
                        return
                    try:
                        real_message_id = await client.send_text(
                            str(payload["open_kfid"]),
                            str(payload["external_userid"]),
                            str(payload["content"]),
                        )
                    except Exception as error:
                        await _record_complaint_delivery(
                            session,
                            source_message_id,
                            outbox_id=str(payload.get("outbox_id", "")) or None,
                            delivered=False,
                            error_code=type(error).__name__,
                        )
                        if isinstance(error, httpx.ConnectError):
                            raise RetrySafeJobError("企业微信连接尚未建立") from error
                        if isinstance(error, WeComApiError) and error.error_code == 45009:
                            raise RetrySafeJobError("企业微信明确限流") from error
                        raise
                    await _record_complaint_delivery(
                        session,
                        source_message_id,
                        outbox_id=str(payload.get("outbox_id", "")) or None,
                        delivered=True,
                        external_message_id=real_message_id,
                    )
                    await SQLAlchemyMessageRepository(session).replace_external_message_id(
                        str(payload["outbox_id"]),
                        real_message_id,
                    )
                    conversation = await session.scalar(
                        select(Conversation).where(
                            Conversation.open_kfid == str(payload["open_kfid"]),
                            Conversation.external_userid == str(payload["external_userid"]),
                        )
                    )
                    if conversation is not None:
                        metadata: dict[str, Any] = {
                            "delivery_status": "accepted",
                            "delivery_retry_count": int(
                                payload.get("delivery_retry_count", 0) or 0
                            ),
                        }
                        if payload.get("stale_exempt"):
                            metadata["stale_exempt"] = True
                        retry_of_message_id = payload.get("retry_of_message_id")
                        if retry_of_message_id:
                            metadata["retry_of_message_id"] = str(retry_of_message_id)
                        source_guest_message_id = payload.get("source_guest_message_id")
                        if source_guest_message_id:
                            metadata["source_guest_message_id"] = str(source_guest_message_id)
                        chain = payload.get("reply_chain")
                        if isinstance(chain, dict):
                            metadata["reply_part"] = {
                                "group": str(chain.get("group", "")),
                                "index": _reply_chain_index(payload),
                                "total": chain.get("total"),
                            }
                        await MessageService(SQLAlchemyMessageRepository(session)).record_bot(
                            conversation.id,
                            real_message_id,
                            str(payload["content"]),
                            message_type=str(payload.get("message_type", "text")),
                            metadata=metadata,
                        )
                        # 这一条若是重试，原消息的「重试在途」到此为止。
                        await _settle_retry_origin(session, metadata)
                    # 与本段发送结果同一事务登记下一段，保证逐段有序。
                    await _enqueue_guest_reply_continuation(session, payload)

                async def send_internal(
                    payload: dict[str, Any],
                    client: WeComApiClient = cycle_wecom,
                ) -> None:
                    """发送员工通知；连接失败或明确限流时才允许有限重试。"""
                    send = (
                        client.send_internal_markdown
                        if payload.get("markdown")
                        else client.send_internal_text
                    )
                    try:
                        await send(
                            agent_id=int(payload["agent_id"]),
                            employee_userids=list(payload["employee_userids"]),
                            content=str(payload["content"]),
                        )
                    except httpx.ConnectError as error:
                        raise RetrySafeJobError("企业微信连接尚未建立") from error
                    except WeComApiError as error:
                        if error.error_code == 45009:
                            raise RetrySafeJobError("企业微信明确限流") from error
                        raise

                async def send_internal_card(
                    payload: dict[str, Any],
                    client: WeComApiClient = cycle_wecom,
                ) -> None:
                    """发送后台入口卡片；卡片本身不包含客人回复动作。"""
                    try:
                        await client.send_internal_card(
                            agent_id=int(payload["agent_id"]),
                            employee_userids=list(payload["employee_userids"]),
                            title=str(payload["title"]),
                            description=str(payload["description"]),
                            url=str(payload["url"]),
                        )
                    except httpx.ConnectError as error:
                        raise RetrySafeJobError("企业微信连接尚未建立") from error
                    except WeComApiError as error:
                        if error.error_code == 45009:
                            raise RetrySafeJobError("企业微信明确限流") from error
                        raise

                handlers: dict[str, JobHandler] = {
                    "wecom_sync": cycle_handler,
                    "wecom_send_text": send_guest,
                    "wecom_send_internal_text": send_internal,
                    "wecom_send_internal_card": send_internal_card,
                }
                handlers.update(runtime_handlers)
                if deferred_message_handler is not None:
                    handlers["wecom_process_message"] = deferred_message_handler
                _register_faq_draft_handler(
                    handlers,
                    session,
                    faq_draft_handler_factory,
                )
                if complaint_review_handler_factory is not None:
                    handlers["complaint_review_generate"] = complaint_review_handler_factory(
                        session
                    )
                _register_hostex_event_handler(
                    handlers,
                    session,
                    hostex_event_handler_factory,
                )
                _register_credential_part_handler(
                    handlers,
                    session,
                    credential_part_handler_factory,
                )
                _register_customer_tag_handler(
                    handlers,
                    session,
                    customer_tag_handler_factory,
                )
                _register_lifecycle_handler(
                    handlers,
                    session,
                    lifecycle_handler_factory,
                )
                if attachment_cleanup_handler is not None:
                    handlers[ATTACHMENT_CLEANUP_JOB_TYPE] = attachment_cleanup_handler

                async def enqueue_terminal_delivery_compensation(
                    job: Any,
                    error_code: str,
                    failed_payload: dict[str, Any],
                    job_repository: SQLAlchemyJobRepository = repository,
                ) -> None:
                    """为改写或二次发送终态失败登记一次人工补偿任务。"""
                    if getattr(job, "status", None) is not JobStatus.FAILED:
                        return
                    if job.job_type == KNOWLEDGE_REFERRAL_DRAFT_JOB_TYPE:
                        await _fail_exhausted_referral_draft(session, failed_payload)
                        return
                    if error_code == UnconfirmedImageDelivery.__name__:
                        # 如发送后读响应超时，平台可能已受理，和进程中断共用核查入口。
                        await job_repository.enqueue_unknown_image_review(job)
                        return
                    undelivered = reply_chain_undelivered_payload(job.job_type, failed_payload)
                    if undelivered is not None:
                        await job_repository.enqueue(
                            "guest_reply_chain_undelivered",
                            undelivered,
                            dedupe_key=f"reply-chain-undelivered:{undelivered['group']}",
                        )
                        return
                    raw_message_id: object | None = None
                    if job.job_type == "guest_delivery_rewrite":
                        raw_message_id = failed_payload.get("message_id")
                    elif job.job_type == "wecom_send_text":
                        raw_message_id = failed_payload.get("retry_of_message_id")
                    try:
                        message_id = (
                            int(raw_message_id)
                            if isinstance(raw_message_id, (int, str)) and raw_message_id
                            else 0
                        )
                    except ValueError:
                        message_id = 0
                    if message_id <= 0:
                        return
                    await job_repository.enqueue(
                        "guest_delivery_failure_compensate",
                        {"message_id": message_id},
                        dedupe_key=f"delivery-compensate:{message_id}",
                    )

                worker = Worker(
                    repository=repository,
                    handlers=handlers,
                    heartbeat=lambda value: setattr(app.state, "worker_last_heartbeat", value),
                    checkpoint=session.commit,
                    on_job_committed=lambda job: _record_committed_job_heartbeat(app, job),
                    on_job_failed=enqueue_terminal_delivery_compensation,
                )
                handled = await worker.run_once()
        except SQLAlchemyError as error:
            # 数据库提交或连接故障不得永久终止 worker；记录栈后有限退避。
            if isinstance(error, OperationalError) and "database is locked" in str(error).lower():
                logger.warning("后台任务遇到 SQLite 写锁，1 秒后重试")
            else:
                logger.warning(
                    "后台任务遇到数据库运行故障，1 秒后重试：error_type=%s",
                    type(error).__name__,
                    exc_info=error,
                )
            await asyncio.sleep(1)
            continue
        finally:
            if runtime_lease is not None:
                await runtime_lease.__aexit__(None, None, None)
        if not handled:
            await asyncio.sleep(1)


async def _run_faq_maintenance_loop(
    *,
    factory: async_sessionmaker[AsyncSession],
    now_provider: Callable[[], datetime] | None = None,
) -> None:
    """每小时清理过期明细并重开已结束关闭期的候选。"""
    current_time = now_provider or (lambda: datetime.now(UTC))
    while True:
        try:
            async with factory() as session:
                await SQLAlchemyFaqCandidateRepository(session).maintain(now=current_time())
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # 周期维护失败不影响消息 worker，记录栈后等待下轮重试。
            logger.warning(
                "FAQ 周期维护失败：error_type=%s",
                type(error).__name__,
                exc_info=error,
            )
        await asyncio.sleep(3600)


# ponytail: 每个阶段每轮最多 20 批，即通用清理每类至多 1 万条、归档父任务至多
# 2,000 个，是保守的固定上限。日志稳定出现 possibly_incomplete，或单轮耗时超出
# 可接受的清理窗口时，再依据统计调整批量或频率；本轮不做自适应调度。
RETENTION_MAX_BATCHES_PER_PHASE = 20


@dataclass(frozen=True, slots=True)
class RetentionPhaseResult:
    """一轮清理中单个阶段已提交的结果；只统计成功提交的批次。"""

    counts: dict[str, int]
    batches: int
    elapsed_seconds: float
    failed_error_type: str | None
    possibly_incomplete: bool


def _database_error_code(error: BaseException) -> str | None:
    """取数据库驱动给出的 SQLSTATE 供定位。

    只取错误码，不取异常正文：SQLAlchemy 的异常文本会带上 SQL 语句和参数，
    其中可能有附件编号或清理载荷。
    """
    original = getattr(error, "orig", None)
    for attribute in ("sqlstate", "pgcode"):
        value = getattr(original, attribute, None)
        if isinstance(value, str):
            return value
    return None


async def _run_retention_phase(
    factory: async_sessionmaker[AsyncSession],
    phase: str,
    run_batch: Callable[
        [SQLAlchemyRetentionRepository],
        Awaitable[tuple[dict[str, int], bool]],
    ],
) -> RetentionPhaseResult:
    """反复执行一批清理，每批独立短事务提交，直到不满批、达到上限或出错。

    run_batch 返回本批计数和「本批是否满」。出错时当前批随会话关闭回滚，此前
    已提交的批次保留，本阶段就此结束，不影响另一阶段。取消必须原样抛出，保证
    停机及时。
    """
    started = time.monotonic()
    counts: dict[str, int] = {}
    batches = 0
    last_batch_full = False
    failed_error_type: str | None = None
    while batches < RETENTION_MAX_BATCHES_PER_PHASE:
        try:
            async with factory() as session:
                batch_counts, last_batch_full = await run_batch(
                    SQLAlchemyRetentionRepository(session)
                )
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failed_error_type = type(error).__name__
            # 不带 exc_info：异常文本可能夹带 SQL 参数，阶段、批次序号、异常类型与
            # SQLSTATE 已足够定位。
            logger.warning(
                "历史记录清理阶段失败，已回滚当前批：phase=%s batch=%s error_type=%s sqlstate=%s",
                phase,
                batches + 1,
                failed_error_type,
                _database_error_code(error),
            )
            break
        batches += 1
        for name, value in batch_counts.items():
            counts[name] = counts.get(name, 0) + value
        if not last_batch_full:
            break
    return RetentionPhaseResult(
        counts=counts,
        batches=batches,
        elapsed_seconds=time.monotonic() - started,
        failed_error_type=failed_error_type,
        # 达到上限且最后一批仍满，只说明可能还有剩余，不代表已证明有积压。
        possibly_incomplete=(
            failed_error_type is None
            and last_batch_full
            and batches >= RETENTION_MAX_BATCHES_PER_PHASE
        ),
    )


async def _run_retention_round(
    factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> None:
    """执行一轮历史清理：通用清理与归档任务清理两个独立阶段。

    整轮固定一个 UTC now，所有批次共用同一组保留期边界，不随耗时漂移。两个阶段
    各用自己的短会话，一个阶段失败不影响另一个。自动清理不再是整轮原子操作，
    但单批内「删任务、写墓碑、登记照片清理」仍同事务提交。
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    started = time.monotonic()

    async def purge_general(
        repository: SQLAlchemyRetentionRepository,
    ) -> tuple[dict[str, int], bool]:
        """清理一批通用终态历史；任一类满批就需要继续。"""
        batch_size = repository.PURGE_BATCH_SIZE
        counts = await repository.purge(now=current, batch_size=batch_size)
        return counts, any(value >= batch_size for value in counts.values())

    async def purge_archived(
        repository: SQLAlchemyRetentionRepository,
    ) -> tuple[dict[str, int], bool]:
        """清理一批到期归档任务；删除数满批才需要继续。"""
        batch_size = repository.ARCHIVED_TASK_BATCH_SIZE
        deleted = await repository.purge_archived_tasks(
            now=current,
            batch_size=batch_size,
        )
        return {"archived_tasks": deleted}, deleted >= batch_size

    general = await _run_retention_phase(factory, "general", purge_general)
    archived = await _run_retention_phase(factory, "archived_tasks", purge_archived)
    phases = {"general": general, "archived_tasks": archived}
    # 生产环境不输出 INFO 日志；触达批次上限时必须看得见，才能判断是否要调整上限。
    level = (
        logging.WARNING
        if any(result.possibly_incomplete for result in phases.values())
        else logging.INFO
    )
    logger.log(
        level,
        "历史记录清理轮次结束：elapsed=%.1fs approval_pii=%s jobs=%s "
        "external_requests=%s hostex_events=%s audit_logs=%s archived_tasks=%s "
        "general_batches=%s general_elapsed=%.1fs archived_batches=%s "
        "archived_elapsed=%.1fs failed_phases=%s possibly_incomplete=%s",
        time.monotonic() - started,
        general.counts.get("booking_approval_pii", 0),
        general.counts.get("jobs", 0),
        general.counts.get("external_requests", 0),
        general.counts.get("hostex_webhook_events", 0),
        general.counts.get("audit_logs", 0),
        archived.counts.get("archived_tasks", 0),
        general.batches,
        general.elapsed_seconds,
        archived.batches,
        archived.elapsed_seconds,
        ",".join(name for name, result in phases.items() if result.failed_error_type) or "none",
        ",".join(name for name, result in phases.items() if result.possibly_incomplete) or "none",
    )


async def _run_retention_loop(factory: async_sessionmaker[AsyncSession]) -> None:
    """启动后立即清理一轮，之后每天一轮；单轮失败只记日志，循环保活。"""
    while True:
        await _run_retention_round(factory)
        await asyncio.sleep(86_400)


async def _run_knowledge_embedding_loop(
    *,
    factory: async_sessionmaker[AsyncSession],
    registry: RuntimeClientRegistry,
) -> None:
    """启动后立即、之后每小时为启用知识补齐语义检索向量。

    每轮取当前配置版本的 embedding 客户端；语义检索关闭时这一轮什么都不做。失败
    只记异常类型，下一小时自动重试：补齐按内容哈希对账，天然幂等。
    """
    while True:
        try:
            async with registry.acquire() as bundle:
                embedder = bundle.knowledge_embedder
                model = bundle.embedding_model
                if embedder is not None and model:
                    report = await KnowledgeEmbeddingSync(
                        SessionKnowledgeRepository(factory),
                        SessionKnowledgeVectorStore(factory),
                        embedder,
                        model,
                    ).sync_once()
                    if report.pending:
                        logger.warning(
                            "知识向量补齐：pending=%s embedded=%s saved=%s",
                            report.pending,
                            report.embedded,
                            report.saved,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "知识向量补齐失败，下一轮重试：error_type=%s",
                type(error).__name__,
            )
        await asyncio.sleep(3600)


async def _run_context_maintenance_loop(
    *,
    factory: async_sessionmaker[AsyncSession],
    summarizer: Any | None = None,
    registry: RuntimeClientRegistry | None = None,
    now_provider: Callable[[], datetime] | None = None,
    heartbeat_now: Callable[[], datetime] | None = None,
    heartbeat: Callable[[datetime], None] | None = None,
) -> None:
    """每小时为有消息的正式客户更新分层摘要和结构化记忆。"""
    current_time = now_provider or (lambda: datetime.now(UTC))
    completed_time = heartbeat_now or (lambda: datetime.now(UTC))

    async def maintain_round(selected_summarizer: Any) -> None:
        """用同一个summarizer完成本轮全部客户，避免跨revision。"""
        async with factory() as discovery_session:
            repository = SQLAlchemyContextRepository(discovery_session)
            customer_ids = await repository.list_customer_ids_with_messages()
        cycle_now = current_time()
        for customer_id in customer_ids:
            try:
                # 每个客户独立会话和事务，模型超时或数据库异常不得污染其他客户。
                async with factory() as customer_session:
                    service = ContextRetentionService(
                        SQLAlchemyContextRepository(customer_session),
                        selected_summarizer,
                        before_external=customer_session.commit,
                    )
                    await service.maintain_customer(customer_id, cycle_now)
                    await customer_session.commit()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    "单客户上下文维护失败：customer_id=%s error_type=%s",
                    customer_id,
                    type(error).__name__,
                )

    while True:
        try:
            if registry is not None:
                async with registry.acquire() as bundle:
                    await maintain_round(bundle.context_summarizer)
            else:
                if summarizer is None:
                    raise RuntimeError("客户上下文摘要器尚未配置")
                await maintain_round(summarizer)
            if heartbeat is not None:
                heartbeat(completed_time())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # 摘要失败时事务回滚并保留原文，下一周期自动重试。
            logger.warning(
                "客户上下文维护失败：error_type=%s",
                type(error).__name__,
                exc_info=error,
            )
        await asyncio.sleep(3600)


async def _run_hostex_reconcile_loop(
    *,
    factory: async_sessionmaker[AsyncSession],
    hostex: HostexClient | None = None,
    interval_seconds: float | None = None,
    registry: RuntimeClientRegistry | None = None,
    runtime_lifecycle_factory: (
        Callable[[AsyncSession, RuntimeClientBundle], LifecycleReminderService] | None
    ) = None,
    today_provider: Callable[[], date] | None = None,
    lifecycle_factory: (Callable[[AsyncSession], LifecycleReminderService] | None) = None,
    heartbeat_now: Callable[[], datetime] | None = None,
    sync_heartbeat: Callable[[datetime], None] | None = None,
    lifecycle_heartbeat: Callable[[datetime], None] | None = None,
) -> None:
    """定时补回遗漏订单，只有完整成功的轮次更新全局心跳。"""
    current_date = today_provider or (lambda: datetime.now(UTC).date())
    current_time = heartbeat_now or (lambda: datetime.now(UTC))
    while True:
        try:
            if registry is not None:
                async with registry.acquire() as bundle, factory() as session:
                    lifecycle = (
                        runtime_lifecycle_factory(session, bundle)
                        if runtime_lifecycle_factory is not None
                        else None
                    )
                    service = HostexSyncService(
                        bundle.hostex,
                        SQLAlchemyOperationsRepository(session),
                        lifecycle=lifecycle,
                        task_lifecycle=TaskLifecycleService(
                            SQLAlchemyOperationsRepository(session)
                        ),
                    )
                    today = current_date()
                    synced = await service.reconcile(
                        today - timedelta(days=1),
                        today + timedelta(days=15),
                    )
                    await session.commit()
            else:
                if hostex is None:
                    raise RuntimeError("百居易对账客户端尚未配置")
                async with factory() as session:
                    service = HostexSyncService(
                        hostex,
                        SQLAlchemyOperationsRepository(session),
                        lifecycle=(
                            lifecycle_factory(session) if lifecycle_factory is not None else None
                        ),
                        task_lifecycle=TaskLifecycleService(
                            SQLAlchemyOperationsRepository(session)
                        ),
                    )
                    today = current_date()
                    synced = await service.reconcile(
                        today - timedelta(days=1),
                        today + timedelta(days=15),
                    )
                    await session.commit()
            # 无冲突订单已经提交，但部分同步不证明全店房态是最新的。
            completed_at = current_time()
            if synced is not None and sync_heartbeat is not None:
                sync_heartbeat(completed_at)
            if synced is not None and lifecycle_heartbeat is not None:
                lifecycle_heartbeat(completed_at)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "百居易订单对账失败：error_type=%s",
                type(error).__name__,
                exc_info=error,
            )
        if registry is not None:
            async with registry.acquire() as interval_bundle:
                next_interval = interval_bundle.hostex_reconcile_interval_seconds
        elif interval_seconds is not None:
            next_interval = interval_seconds
        else:
            raise RuntimeError("百居易对账间隔尚未配置")
        await asyncio.sleep(next_interval)


def _conversation_chat_link(public_base_url: str, conversation: Conversation) -> str:
    """员工端对话记录链接；转人工与资料核实卡片共用。"""
    return (
        f"{public_base_url.rstrip('/')}/employee/customers/{conversation.customer_id}"
        "?tab=chat#chat-latest"
    )


async def _referral_card_for(
    session: AsyncSession,
    conversation: Conversation,
    referral_id: int,
    *,
    public_base_url: str,
) -> HandoffCard | None:
    """按转交记录组资料核实卡片；记录缺失、会话不符或已清空时返回 None。

    只读最小字段（原问、房源、状态），不读接手要点、偏好或聊天原文（修复 Spec 2026-10-08
    fix2 §2.6(2)，V6-R1、V7-R3）。数据库错误照常抛出。
    """
    referral = await SQLAlchemyKnowledgeReferralRepository(session).get(referral_id)
    if (
        referral is None
        or referral.conversation_id != conversation.id
        or referral.status is KnowledgeReferralStatus.CLEARED
    ):
        return None
    room = ""
    if referral.property_id is not None:
        profile = await session.get(PropertyProfile, referral.property_id)
        if profile is not None:
            room = profile.room_number or profile.title
    return referral_card(
        conversation_id=conversation.id,
        question=referral.question or "",
        room=room,
        link=_conversation_chat_link(public_base_url, conversation),
    )


async def _send_referral_card(
    session: AsyncSession,
    wecom: Any,
    payload: dict[str, Any],
    *,
    public_base_url: str,
) -> None:
    """资料核实卡片：按编号读转交记录，只有待处理才发；跳过要点整理与原文兜底。

    卡片只带记录里的最小内容（Spec 2026-10-08 fix2 §2.6(2)，V6-R1、R8）。
    """
    referral = await SQLAlchemyKnowledgeReferralRepository(session).get(
        int(payload["referral_id"])
    )
    if referral is None or referral.status is not KnowledgeReferralStatus.PENDING:
        # 已整理、已入库、已关闭或已清空：卡片不再有意义，也不能带出旧正文。
        logger.info("资料核实卡片不再发送：referral_id=%s", payload["referral_id"])
        return
    conversation = await session.get(Conversation, referral.conversation_id)
    if conversation is None:
        return
    card = await _referral_card_for(
        session, conversation, referral.id, public_base_url=public_base_url
    )
    if card is None:
        return
    try:
        await wecom.send_internal_template_card(
            agent_id=int(payload["agent_id"]),
            employee_userids=list(payload["employee_userids"]),
            template_card=build_handoff_card(
                card, stage="pending", task_id=str(payload["task_id"])
            ),
        )
    except httpx.ConnectError as error:
        raise RetrySafeJobError("企业微信连接尚未建立") from error
    except WeComApiError as error:
        if error.error_code == 45009:
            raise RetrySafeJobError("企业微信明确限流") from error
        raise


async def _handoff_card_for(
    session: AsyncSession,
    conversation: Conversation,
    task_id: str | None = None,
    *,
    identity_resolver: Any,
    public_base_url: str,
) -> HandoffCard | None:
    """按会话现状重建转人工卡片：原因取最近一次接管，要点与偏好取当前整理结果。

    点击按钮后更新卡片时使用；首次发出的卡片由会话服务带上客人原话和机器人回复。
    资料核实卡片（task_id 带转交前缀）按转交记录组卡，记录失效时返回 None。
    """
    referral_id = referral_id_from_task(task_id)
    if referral_id is not None:
        return await _referral_card_for(
            session, conversation, referral_id, public_base_url=public_base_url
        )
    confirmed = await SQLAlchemyConversationRepository(session).get_confirmed_stay(
        conversation.id,
        today=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
        lock=False,
    )
    brief = (
        await SQLAlchemyContextRepository(session).handover_brief(conversation.customer_id)
        if conversation.customer_id is not None
        else HandoverBrief()
    )
    stay = confirmed or brief.stay
    reason = await SQLAlchemyOperationsRepository(session).latest_handoff_reason(conversation.id)
    _account, guest = await resolve_notification_identity(
        conversation,
        identity_resolver=identity_resolver,
        customer_notification=SQLAlchemyCustomerRepository(session),
    )
    return HandoffCard(
        conversation_id=conversation.id,
        # complaint:refund、emergency:fire 这类代码只取冒号后的类别再换中文。
        reason="需要人工跟进："
        + describe_handoff_reason((reason or "manual_request_or_media").rsplit(":", 1)[-1]),
        guest=guest,
        link=_conversation_chat_link(public_base_url, conversation),
        room=(
            f"{stay.get('room_number') or stay.get('property_title') or '待核实'} · "
            f"{stay.get('check_in_date')} 入住"
            if stay
            else ""
        ),
        handover=brief.handover,
        preferences=brief.preferences,
    )


async def _notify_conversation_release(
    session: AsyncSession,
    *,
    registry: RuntimeClientRegistry,
    public_base_url: str,
    conversation_id: int,
    now: datetime,
) -> None:
    """自动交还后通知值班员工：只写员工 outbox，与交还同事务提交，不调用外部接口。"""
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None:
        raise RuntimeError("交还会话不存在")
    confirmed = await SQLAlchemyConversationRepository(session).get_confirmed_stay(
        conversation_id,
        today=now.astimezone(ZoneInfo("Asia/Shanghai")).date(),
        lock=False,
    )
    brief = (
        await SQLAlchemyContextRepository(session).handover_brief(conversation.customer_id)
        if conversation.customer_id is not None
        else HandoverBrief()
    )
    stay = confirmed or brief.stay
    room = (
        f"{stay.get('room_number') or stay.get('property_title') or '待核实'} · "
        f"{stay.get('check_in_date')} 入住"
        if stay
        else ""
    )
    operations = SQLAlchemyOperationsRepository(session)
    # 交还审计已在本事务先落库，读取本轮被交还的接管原因不能被 conversation_release 截断。
    pending = await operations.last_handoff_reason(conversation_id)
    # 管家接入过的会话由交还入口登记的任务结束原生会话并发结束语；没人接入过的，
    # 客人还停在「我会联系管家」，这里补一句说明（用户 2026-09-29 确认文案）。
    accepted = await operations.handoff_accepted(conversation_id)
    if not accepted:
        await TransactionalOutboxWeCom(
            session,
            source_message_id=f"release-guest:{conversation_id}:{now.isoformat()}",
            conversation_id=conversation_id,
        ).send_text(
            conversation.open_kfid,
            conversation.external_userid,
            TIMEOUT_TEXT,
            stale_exempt=True,
        )
    async with registry.acquire() as bundle:
        # 与转人工通知共用取名：客服账号名、CRM 备注优先（1.46.0 起）。
        account, guest = await resolve_notification_identity(
            conversation,
            identity_resolver=bundle.wecom,
            customer_notification=SQLAlchemyCustomerRepository(session),
        )
        await TransactionalOutboxWeCom(
            session, source_message_id=f"release:{conversation_id}:{now.isoformat()}"
        ).send_internal_markdown(
            agent_id=bundle.agent_id, employee_userids=list(bundle.duty_userids),
            content=format_employee_notification(
                # 原标题「员工空闲满 5 分钟」读起来像员工处理完了，实际是没人回复。
                reason=(
                    f"已交还机器人：接入后 {IDLE_RELEASE_MINUTES} 分钟内没有管家回复"
                    if accepted
                    else f"已交还机器人：{IDLE_RELEASE_MINUTES} 分钟内没有管家接入"
                ),
                account=account,
                guest=guest,
                room=room,
                link=(
                    f"{public_base_url}/employee/customers/{conversation.customer_id}"
                    "?tab=chat#chat-latest"
                ),
                original=(
                    f"转人工原因「{describe_handoff_reason(pending) if pending else '未记录'}」，"
                    "问题仍待处理；原有任务状态不变。"
                ),
                # 交还不涉及回复客人，不写「机器人已回」。
                replied=None,
                handover=brief.handover,
                preferences=brief.preferences,
            ),
        )


async def _notify_release_conversation_id(
    conversation_id: int,
    *,
    session: AsyncSession,
    registry: RuntimeClientRegistry,
    public_base_url: str,
    now: datetime,
) -> None:
    """交还通知的单参数适配：服务层只传会话编号。"""
    await _notify_conversation_release(
        session, registry=registry, public_base_url=public_base_url,
        conversation_id=conversation_id, now=now,
    )


async def _run_conversation_release_loop(
    factory: async_sessionmaker[AsyncSession],
    *,
    registry: RuntimeClientRegistry,
    public_base_url: str = "",
    interval_seconds: float = 60,
    now_provider: Callable[[], datetime] | None = None,
) -> None:
    """每分钟把空闲满时限的低风险人工会话交还机器人，并通知值班员工。

    从每小时的任务巡检里拆出来：交还时限改为 5 分钟后，放在每小时巡检里最坏要等
    一个多小时。只读数据库和写员工 outbox，不调用模型或外部接口。
    """
    current_time = now_provider or (lambda: datetime.now(UTC))
    while True:
        try:
            async with factory() as session:
                observed_at = current_time()
                repository = SQLAlchemyOperationsRepository(session)
                await TaskLifecycleService(
                    repository,
                    release_repository=repository,
                    # 通知写进本轮同一事务；partial 绑定本轮的会话与时间。
                    release_notifier=functools.partial(
                        _notify_release_conversation_id,
                        session=session, registry=registry,
                        public_base_url=public_base_url, now=observed_at,
                    ),
                ).release_idle_conversations(now=observed_at, limit=100)
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "人工会话交还巡检失败：error_type=%s",
                type(error).__name__,
                exc_info=error,
            )
        await asyncio.sleep(interval_seconds)


async def _run_task_lifecycle_loop(
    factory: async_sessionmaker[AsyncSession],
    *,
    interval_seconds: float = 3600,
    now_provider: Callable[[], datetime] | None = None,
    heartbeat: Callable[[datetime], None] | None = None,
    result_recorder: Callable[[TaskLifecycleSweepResult], None] | None = None,
) -> None:
    """每小时有限治理失去业务价值的任务，不调用模型或外部接口。

    人工会话交还由 _run_conversation_release_loop 每分钟单独执行。
    """
    current_time = now_provider or (lambda: datetime.now(UTC))
    while True:
        try:
            async with factory() as session:
                repository = SQLAlchemyOperationsRepository(session)
                result = await TaskLifecycleService(repository).sweep(
                    now=current_time(), limit=100
                )
                await session.commit()
            completed_at = current_time()
            if heartbeat is not None:
                heartbeat(completed_at)
            if result_recorder is not None:
                result_recorder(result)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "任务生命周期巡检失败：error_type=%s",
                type(error).__name__,
                exc_info=error,
            )
        await asyncio.sleep(interval_seconds)


def _next_wecom_poll_delay(
    *,
    current_delay: float,
    interval_seconds: float,
    error: Exception,
) -> float:
    """按错误类型计算补拉退避时间，并把等待上限控制在五分钟。"""
    minimum_delay = (
        60.0 if isinstance(error, WeComApiError) and error.error_code == 45009 else interval_seconds
    )
    return min(max(current_delay * 2, minimum_delay), 300.0)


async def _run_wecom_poll_loop(
    app: FastAPI,
    *,
    poller: WeComMessagePoller | None = None,
    interval_seconds: float | None = None,
    registry: RuntimeClientRegistry | None = None,
    runtime_poller_factory: Callable[[RuntimeClientBundle], WeComMessagePoller] | None = None,
) -> None:
    """周期补拉客服消息；失败时退避，成功时更新健康心跳。"""
    delay = interval_seconds
    backing_off = False
    while True:
        if registry is not None:
            async with registry.acquire() as interval_bundle:
                current_interval = interval_bundle.wecom_poll_interval_seconds
            if not backing_off:
                delay = current_interval
        elif interval_seconds is not None:
            current_interval = interval_seconds
        else:
            raise RuntimeError("企业微信补拉间隔尚未配置")
        if delay is None:
            delay = current_interval
        await asyncio.sleep(delay)
        try:
            if registry is not None:
                if runtime_poller_factory is None:
                    raise RuntimeError("运行时企业微信补拉工厂尚未配置")
                async with registry.acquire() as bundle:
                    current_interval = bundle.wecom_poll_interval_seconds
                    await runtime_poller_factory(bundle).run_once()
            else:
                if poller is None:
                    raise RuntimeError("企业微信补拉器尚未配置")
                await poller.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            delay = _next_wecom_poll_delay(
                current_delay=delay,
                interval_seconds=current_interval,
                error=error,
            )
            backing_off = True
            # 异常正文可能携带请求细节，由日志脱敏过滤器统一处理后再输出。
            logger.warning(
                "企业微信定时补拉失败，%s 秒后重试：%s",
                delay,
                type(error).__name__,
                exc_info=error,
            )
        else:
            app.state.wecom_poll_last_success = datetime.now(UTC)
            backing_off = False


LOCAL_ADMIN_WECOM_USERID = "local-admin-console"


async def _has_valid_existing_admin(session: AsyncSession) -> bool:
    """联合验证既有凭证、Argon2 基线和保留本地员工身份。"""
    row = (
        await session.execute(
            select(AdminCredential, Employee)
            .join(Employee, Employee.id == AdminCredential.employee_id)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return False
    credential, employee = row
    try:
        validate_admin_password_hash(credential.password_hash)
    except ValueError:
        return False
    return (
        employee.wecom_userid == LOCAL_ADMIN_WECOM_USERID
        and employee.is_active
        and employee.role is EmployeeRole.ADMIN
    )


async def _upsert_local_admin_employee(session: AsyncSession) -> int:
    """按保留 userid 原子创建或修复本地管理员员工，并返回主键。"""
    values = {
        "wecom_userid": LOCAL_ADMIN_WECOM_USERID,
        "name": "本地后台管理员",
        "role": EmployeeRole.ADMIN,
        "is_active": True,
    }
    dialect_name = session.get_bind().dialect.name
    statement: Any
    if dialect_name == "sqlite":
        statement = sqlite_insert(Employee).values(**values)
    elif dialect_name == "postgresql":
        statement = postgresql_insert(Employee).values(**values)
    else:
        raise RuntimeError(f"不支持的管理员引导数据库方言: {dialect_name}")
    employee_id = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=[Employee.wecom_userid],
            set_={
                "name": values["name"],
                "role": values["role"],
                "is_active": values["is_active"],
            },
        ).returning(Employee.id)
    )
    if employee_id is None:
        raise RuntimeError("本地后台管理员员工引导后无法读取")
    return int(employee_id)


async def _bootstrap_admin_auth(
    factory: async_sessionmaker[AsyncSession],
    *,
    username: str | None,
    password_hash: str | None,
) -> bool:
    """优先复用既有凭证；首次引导只绑定明确的本地审计员工。"""
    async with factory() as session:
        existing = await session.scalar(select(AdminCredential).limit(1))
        if existing is not None:
            return await _has_valid_existing_admin(session)
        if username is None or password_hash is None:
            return False
        try:
            employee_id = await _upsert_local_admin_employee(session)
            await SQLAlchemyAdminCredentialRepository(session).bootstrap(
                employee_id=employee_id,
                username=username,
                password_hash=password_hash,
            )
            await session.commit()
        except IntegrityError:
            # 多实例唯一键竞争后回滚本事务，再以获胜实例提交的状态为准。
            await session.rollback()
        return await _has_valid_existing_admin(session)


async def _resolve_runtime_snapshot(
    factory: async_sessionmaker[AsyncSession],
    *,
    cipher: RuntimeConfigCipher | None,
    environment_snapshot: RuntimeConfigSnapshot | None,
) -> tuple[RuntimeConfigSnapshot | None, str, bool]:
    """按数据库优先规则解析启动快照，并把安全回退标为降级。"""
    async with factory() as session:
        _, active = await SQLAlchemyRuntimeConfigRepository(session).get_activation_context()
        await session.commit()
    if active is None:
        source = "environment" if environment_snapshot is not None else "unconfigured"
        return environment_snapshot, source, cipher is None
    if cipher is not None:
        try:
            return cipher.decrypt(bytes(active.encrypted_payload)), "database", False
        except (InvalidToken, RuntimeConfigPayloadError, ValueError) as error:
            logger.warning("激活运行配置不可解密，已进入安全修复模式：%s", type(error).__name__)
    else:
        logger.warning("配置主密钥缺失，激活运行配置不可读取，已进入安全修复模式")
    source = "environment_fallback" if environment_snapshot is not None else "repair_only"
    return environment_snapshot, source, True


def _clear_lifespan_state(app: FastAPI) -> None:
    """清除生命周期注入对象，避免同进程测试重启复用已关闭资源。"""
    for state_name in (
        "admin_auth_service",
        "admin_auth_available",
        "admin_login_rate_limiter",
        "miniprogram_auth_service",
        "miniprogram_content_service",
        "miniprogram_home_admin",
        "admin_argon2_semaphore",
        "admin_csrf_service",
        "employee_access_verifier",
        "approval_page_service",
        "admin_dashboard_service",
        "admin_operations_service",
        "admin_debug_service",
        "admin_debug_rate_limiter",
        "admin_diagnostics_service",
        "task_page_service",
        "private_file_service",
        "property_admin_service",
        "customer_admin_service",
        "knowledge_admin_service",
        "complaint_admin_service",
        "runtime_config_service",
        "runtime_config_source",
        "runtime_config_writes_available",
        "runtime_configuration_consistent",
        "runtime_resources_healthy",
        "runtime_client_registry",
        "wecom_callback_service",
        "hostex_webhook_service",
        "health_service",
        "started_at",
        "worker_last_heartbeat",
        "wecom_poll_last_success",
        "hostex_sync_last_success",
        "hostex_data_last_success",
        "context_maintenance_last_success",
        "lifecycle_scheduler_last_success",
        "task_lifecycle_last_success",
        "task_lifecycle_last_result",
    ):
        if hasattr(app.state, state_name):
            delattr(app.state, state_name)


async def build_application_runtime_bundle(
    snapshot: RuntimeConfigSnapshot,
    *,
    revision: int,
    factory: async_sessionmaker[AsyncSession],
    callback_queue: Any,
    hostex_event_recorder: Any,
    knowledge: Any,
    safety_hmac_key: bytes,
    web_search_status_setter: Callable[[Any], None],
    external_call_recorder: Any = None,
) -> RuntimeClientBundle:
    """生产唯一的运行时 bundle 装配：两份 FAQ 候选上下文在这里按用途绑定。

    客人 assistant 用 `SessionFaqCandidateRepository`（读取时提交到期重开）；调试预览
    assistant 用 `ReadOnlySessionFaqCandidateRepository`（只读，兑现调试台零知识写入）。
    抽成模块级函数是为了让副作用测试直接走这条真实装配，而不是在测试里复刻一份
    `build_runtime_client_bundle` 调用，避免装配写错（交错传参或漏传）时无测试发现。
    """
    return await build_runtime_client_bundle(
        snapshot,
        revision=revision,
        callback_queue=callback_queue,
        hostex_event_recorder=hostex_event_recorder,
        knowledge=knowledge,
        faq_candidate_context=FaqCandidateContextService(SessionFaqCandidateRepository(factory)),
        debug_faq_candidate_context=FaqCandidateContextService(
            ReadOnlySessionFaqCandidateRepository(factory)
        ),
        safety_hmac_key=safety_hmac_key,
        web_search_status_setter=web_search_status_setter,
        external_call_recorder=external_call_recorder,
        knowledge_vectors=SessionKnowledgeVectorStore(factory),
    )


@asynccontextmanager
async def application_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """先装配安全后台，再按数据库优先来源启用外部客户端和 worker。"""
    try:
        bootstrap = BootstrapSettings()  # type: ignore[call-arg]
    except ValidationError:
        # 基础配置不完整时数据库和登录都不可安全构造，只保留公开降级健康页。
        yield
        return

    # 私有附件和数据库引用必须同时可靠；目录不可写时在任何业务资源启动前失败。
    private_file_storage = PrivateFileStorage(bootstrap.private_upload_dir)
    private_file_storage.verify_writable()
    attachment_cleanup_handler = _build_attachment_cleanup_handler(private_file_storage)

    try:
        runtime_environment = RuntimeEnvironmentSettings()  # type: ignore[call-arg]
    except ValidationError:
        environment_snapshot = None
    else:
        # 环境只在启动时捕获一次，后续页面操作不得重新读取变化中的进程环境。
        environment_snapshot = RuntimeConfigSnapshot.from_settings(runtime_environment)

    runtime_cipher: RuntimeConfigCipher | None = None
    if bootstrap.config_encryption_key is not None:
        try:
            runtime_cipher = RuntimeConfigCipher(bootstrap.config_encryption_key)
        except ValueError as error:
            logger.warning("配置主密钥不可用，设置页已切换只读：%s", type(error).__name__)

    engine = create_engine(bootstrap.database_url)
    factory = create_session_factory(engine)
    try:
        admin_auth_available = await _bootstrap_admin_auth(
            factory,
            username=bootstrap.admin_bootstrap_username,
            password_hash=bootstrap.admin_bootstrap_password_hash,
        )
    except Exception as error:
        # 后台引导失败不能阻断企业微信、客服和 worker 主链路；栈由脱敏过滤器处理。
        admin_auth_available = False
        logger.warning(
            "管理员后台引导不可用：%s",
            type(error).__name__,
            exc_info=error,
        )

    runtime_snapshot, runtime_source, runtime_degraded = await _resolve_runtime_snapshot(
        factory,
        cipher=runtime_cipher,
        environment_snapshot=environment_snapshot,
    )
    app.state.runtime_config_source = runtime_source
    app.state.admin_auth_available = admin_auth_available
    app.state.admin_login_rate_limiter = AdminLoginRateLimiter()
    # 小程序登录只依赖数据库与可选凭据，不随运行配置激活；凭据缺失或无效时只停用
    # 本组接口。微信客户端按次建立连接，没有需要在关闭阶段回收的资源。
    miniprogram_credentials = load_miniprogram_credentials(
        bootstrap.miniprogram_app_id,
        bootstrap.miniprogram_app_secret,
    )
    if miniprogram_credentials is not None:
        app.state.miniprogram_auth_service = MiniProgramAuthService(
            factory,
            exchanger=WeChatMiniProgramClient(miniprogram_credentials),
        )
    elif bootstrap.miniprogram_app_id or bootstrap.miniprogram_app_secret:
        logger.warning("小程序登录配置不完整或格式无效，小程序登录接口已停用")
    # 公开内容只读数据库，不依赖小程序登录凭据：未配置登录时房间介绍和入住指南照常可用。
    app.state.miniprogram_content_service = MiniProgramContentService(
        factory, private_file_storage
    )
    # 后台维护首页门店信息与横幅；上传上限与房间照片共用私有上传配置。
    app.state.miniprogram_home_admin = SessionMiniProgramHomeAdmin(
        factory, private_file_storage, bootstrap.private_upload_max_bytes
    )
    argon2_executor: ThreadPoolExecutor | None = None
    argon2_semaphore: asyncio.Semaphore | None = None
    dummy_hash: str | None = None
    if admin_auth_available:
        # 虚拟哈希在应用生命周期仅生成一次，登录和设置复核共享有界线程池。
        argon2_semaphore = asyncio.Semaphore(2)
        argon2_executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="admin-argon2",
        )
        async with argon2_semaphore:
            dummy_hash = await asyncio.get_running_loop().run_in_executor(
                argon2_executor,
                ADMIN_PASSWORD_HASHER.hash,
                "admin-auth-dummy-password",
            )
        app.state.admin_argon2_semaphore = argon2_semaphore
        app.state.admin_auth_service = SessionAdminAuthService(
            factory,
            password_hasher=ADMIN_PASSWORD_HASHER,
            dummy_hash=dummy_hash,
            argon2_semaphore=argon2_semaphore,
            argon2_executor=argon2_executor,
        )
        app.state.admin_csrf_service = SessionAdminCsrfService(factory)
        app.state.employee_access_verifier = SessionEmployeeAccessVerifier(factory)

    runtime_writable = runtime_cipher is not None and admin_auth_available
    app.state.runtime_config_writes_available = runtime_writable
    runtime_config_service = SessionRuntimeConfigService(
        factory,
        cipher=runtime_cipher,
        environment_snapshot=environment_snapshot,
        password_hasher=ADMIN_PASSWORD_HASHER,
        dummy_hash=dummy_hash,
        argon2_semaphore=argon2_semaphore,
        argon2_executor=argon2_executor,
        writable=runtime_writable,
        # 只有生产生命周期显式装配真实外联测试器；直接构造服务默认零网络。
        tester=RuntimeConfigTester(),
    )
    app.state.runtime_config_service = runtime_config_service

    sensitive_data = SensitiveDataCipher(bootstrap.data_encryption_key)
    approval_sensitive_data = ApprovalSensitiveData(sensitive_data)
    app.state.admin_dashboard_service = SessionAdminDashboardService(factory)
    app.state.admin_operations_service = SessionAdminOperationsService(factory)
    app.state.lifecycle_reminder_admin = SessionLifecycleReminderAdmin(factory)
    app.state.task_page_service = SessionTaskPageService(
        factory,
        private_file_storage,
        bootstrap.private_upload_max_bytes,
    )
    app.state.private_file_service = app.state.task_page_service
    app.state.room_readiness_service = SessionRoomReadinessService(factory)
    app.state.property_admin_service = SessionPropertyAdminService(
        factory,
        sensitive_data,
        private_file_storage,
        bootstrap.private_upload_max_bytes,
    )
    app.state.customer_admin_service = SessionCustomerAdminService(
        factory,
        sensitive_data,
        tag_sync_enabled=(
            runtime_snapshot is not None and runtime_snapshot.wecom_contact_secret is not None
        ),
    )
    app.state.knowledge_admin_service = SessionKnowledgeAdminService(
        factory,
        private_file_storage,
        bootstrap.private_upload_max_bytes,
    )
    app.state.complaint_admin_service = SessionComplaintAdminService(factory)

    async def database_probe() -> bool:
        """执行无副作用 SELECT 1 检查数据库连接。"""
        try:
            async with factory() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def runtime_revision_provider() -> int:
        """以短只读会话返回当前数据库激活指针revision。"""
        async with factory() as session:
            state = await SQLAlchemyRuntimeConfigRepository(session).get_state()
            await session.commit()
            return int(state.revision)

    startup_time = datetime.now(UTC)
    app.state.started_at = startup_time
    app.state.worker_last_heartbeat = startup_time
    app.state.wecom_poll_last_success = startup_time
    app.state.hostex_sync_last_success = startup_time
    # 页面只接受完成过真实订单同步的时间，不能把启动宽限期冒充数据新鲜度。
    app.state.hostex_data_last_success = None
    # Webhook 心跳同理，而且更严格：从未收到过就应当一直是 None，健康检查据此
    # 报 never_received。用启动时间初始化会让「回调从没接通」永远看不出来。
    app.state.hostex_webhook_last_success = None
    app.state.context_maintenance_last_success = startup_time
    app.state.lifecycle_scheduler_last_success = startup_time
    app.state.task_lifecycle_last_success = startup_time
    app.state.task_lifecycle_last_result = {
        "scanned": 0,
        "expired": 0,
        "skipped": 0,
    }
    app.state.runtime_configuration_consistent = True
    app.state.runtime_resources_healthy = True
    web_search_state = WebSearchState()
    app.state.health_service = OperationalHealthService(
        database_probe=database_probe,
        heartbeat_getter=lambda: app.state.worker_last_heartbeat,
        poll_heartbeat_getter=lambda: app.state.wecom_poll_last_success,
        hostex_heartbeat_getter=lambda: app.state.hostex_sync_last_success,
        hostex_webhook_heartbeat_getter=lambda: app.state.hostex_webhook_last_success,
        context_heartbeat_getter=lambda: app.state.context_maintenance_last_success,
        lifecycle_heartbeat_getter=lambda: app.state.lifecycle_scheduler_last_success,
        task_lifecycle_heartbeat_getter=(lambda: app.state.task_lifecycle_last_success),
        configuration_ok=False,
        web_search_status_getter=web_search_state.get,
        contact_sync_configured=False,
    )
    app_version = get_app_version()
    diagnostics_repository = SessionAdminDiagnosticsRepository(factory)
    app.state.admin_diagnostics_service = AdminDiagnosticsService(
        health=app.state.health_service,
        repository=diagnostics_repository,
        registry=None,
        started_at=startup_time,
        version=app_version,
    )

    queue = DurableJobQueue(factory)
    knowledge = KnowledgeService(SessionKnowledgeRepository(factory))
    event_recorder = SessionHostexEventRecorder(factory)
    runtime_registry: RuntimeClientRegistry | None = None
    background_tasks: list[asyncio.Task[None]] = []
    runtime_start_lock = asyncio.Lock()
    runtime_closing = False

    async def build_candidate_bundle(
        snapshot: RuntimeConfigSnapshot,
        revision: int,
    ) -> RuntimeClientBundle:
        """复用启动期稳定依赖构造一个可原子发布的候选bundle。"""
        return await build_application_runtime_bundle(
            snapshot,
            revision=revision,
            factory=factory,
            callback_queue=queue,
            hostex_event_recorder=event_recorder,
            knowledge=knowledge,
            safety_hmac_key=bootstrap.session_secret.encode(),
            web_search_status_setter=web_search_state.set,
            external_call_recorder=record_external_call,
        )

    async def handle_message(
        message: IncomingMessage,
        bundle: RuntimeClientBundle,
        *,
        deferred: bool = False,
        deferred_phase: str = "final",
    ) -> None:
        """在独立事务中处理入站消息或执行已提交的最终回复任务。

        后台作业经 `_run_deferred_source` 查收据与来源清空，收据与业务副作用同一事务提交。
        """
        async with factory() as session:
            faq_candidates = SQLAlchemyFaqCandidateRepository(session)
            context_repository = SQLAlchemyContextRepository(session)
            customer_repository = SQLAlchemyCustomerRepository(session)
            service = ConversationService(
                verification=GuestVerificationService(session),
                savepoint_factory=session.begin_nested,
                conversations=SQLAlchemyConversationRepository(session),
                messages=MessageService(SQLAlchemyMessageRepository(session)),
                assistant=bundle.assistant,
                emergency_service=EmergencyService(),
                wecom=TransactionalOutboxWeCom(
                    session,
                    source_message_id=message.msgid,
                    source_guest_message_id=message.msgid,
                    delivery_phase=_guest_delivery_phase(
                        deferred=deferred,
                        deferred_phase=deferred_phase,
                    ),
                ),
                agent_id=bundle.agent_id,
                duty_employee_userids=list(bundle.duty_userids),
                approvals=ApprovalService(
                    SQLAlchemyApprovalRepository(session),
                    sensitive_data=approval_sensitive_data,
                ),
                approval_base_url=bootstrap.public_base_url,
                frequent_faq=FrequentFaqService(
                    candidates=faq_candidates,
                    jobs=SQLAlchemyJobRepository(session),
                    savepoint_factory=session.begin_nested,
                ),
                customer_profiles=CustomerService(
                    customer_repository,
                    sensitive_data,
                ),
                customer_context=context_repository,
                customer_notification=customer_repository,
                business_tasks=BusinessTaskService(SQLAlchemyOperationsRepository(session)),
                audit_events=SQLAlchemyOperationsRepository(session),
                jobs=SQLAlchemyJobRepository(session),
                identity_resolver=bundle.wecom,
                complaint_service=ComplaintService(),
                complaint_reviews=SQLAlchemyComplaintRepository(session),
                # 紧急情况后续的固定处置答复取「紧急处置」审核知识，缺失时回退为安全提示。
                emergency_knowledge=SQLAlchemyKnowledgeRepository(session),
                knowledge_referrals=SQLAlchemyKnowledgeReferralRepository(session),
                defer_model=not deferred,
                # 后台作业同样注入提交边界：软判定规划前后需要提交释放活动锁，规划与主回复
                # 等待都不持锁（Spec §2.3 V6-R2）；作业仍为 RUNNING，中断后由 recover_stale 重放。
                commit_boundary=session.commit,
            )
            if deferred:
                await _run_deferred_source(session, service, message, phase=deferred_phase)
            else:
                await service.handle_message(message)
            await session.commit()

    async def handle_deferred_message(
        payload: dict[str, Any],
        bundle: RuntimeClientBundle,
    ) -> None:
        """执行已提交入站消息的最终模型回复。"""
        message = _deferred_message_from_payload(payload)
        await handle_message(
            message,
            bundle,
            deferred=True,
            deferred_phase=str(payload.get("phase", "final")),
        )

    def build_lifecycle_service(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> LifecycleReminderService:
        """用同一事务装配提醒状态、任务队列、发送器和人工任务。"""
        return LifecycleReminderService(
            SQLAlchemyLifecycleReminderRepository(session),
            SQLAlchemyJobRepository(session),
            bundle.wecom,
            BusinessTaskService(SQLAlchemyOperationsRepository(session)),
            weather=bundle.reminder_weather,
            before_external=session.commit,
        )

    async def handle_session_end(
        open_kfid: str,
        external_userid: str,
        msg_code: str,
        occurred_at: datetime | None,
        bundle: RuntimeClientBundle,
    ) -> None:
        """管家在企业微信点「结束聊天」：独立事务交还机器人并发结束语。"""
        async with factory() as session:
            await HumanSessionService(
                session, bundle.wecom, agent_id=bundle.agent_id,
                duty_userids=bundle.duty_userids,
            ).on_servicer_ended(open_kfid, external_userid, msg_code, occurred_at)
            await session.commit()

    async def handle_send_failure(
        external_message_id: str,
        fail_type: int,
        open_kfid: str,
        bundle: RuntimeClientBundle,
    ) -> None:
        """在独立事务消费企业微信异步发送失败事件；提交早于同步保存游标。"""
        async with factory() as session:
            await _consume_send_failure(
                session,
                external_message_id,
                fail_type,
                open_kfid,
                agent_id=bundle.agent_id,
                duty_userids=bundle.duty_userids,
                lifecycle=build_lifecycle_service(session, bundle),
            )
            await session.commit()

    def build_sync_handler(bundle: RuntimeClientBundle) -> WeComSyncJobHandler:
        """为单次poll或job固定同一revision的消息与失败处理器。"""
        return WeComSyncJobHandler(
            api=bundle.wecom,
            handle_message=lambda message: handle_message(message, bundle),
            handle_send_failure=lambda message_id, fail_type, open_kfid: handle_send_failure(
                message_id,
                fail_type,
                open_kfid,
                bundle,
            ),
            handle_session_end=lambda open_kfid, external_userid, msg_code, occurred_at: (
                handle_session_end(open_kfid, external_userid, msg_code, occurred_at, bundle)
            ),
            enqueue=queue.enqueue,
            # 回调同步与定时补拉共用数据库游标，不再每次从头读、重放旧事件。
            cursor_store=SQLAlchemySyncCursorStore(factory),
        )

    def build_faq_draft_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为当前 worker 会话创建可原子保存草稿和通知的处理器。"""

        async def handle_faq_draft(payload: dict[str, Any]) -> None:
            """按候选代次生成草稿，并把管理员通知写入同一事务。"""
            candidate_id = int(payload["candidate_id"])
            generation = int(payload["generation"])
            service = FaqDraftJobService(
                candidates=SQLAlchemyFaqCandidateRepository(session),
                drafter=bundle.faq_drafter,
                knowledge=KnowledgeService(
                    cast(
                        Any,
                        SQLAlchemyKnowledgeRepository(session),
                    )
                ),
                administrators=SQLAlchemyEmployeeRepository(session),
                notifications=TransactionalOutboxWeCom(
                    session,
                    source_message_id=(f"faq-draft:{candidate_id}:{generation}"),
                ),
                agent_id=bundle.agent_id,
                knowledge_admin_url=(f"{bootstrap.public_base_url.rstrip('/')}/employee/knowledge"),
            )
            await service.handle(payload)

        return handle_faq_draft

    def build_context_refresh_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为管理员手动触发的摘要与记忆重算装配上下文维护服务。"""

        async def handle(payload: dict[str, Any]) -> None:
            """重算单个客户的分层摘要与结构化记忆。

            与后台每小时的维护循环调用同一个 maintain_customer，不另立一套逻辑：
            手动入口只是换了触发方式，生成规则、记忆审核状态都必须完全一致。
            """
            service = ContextRetentionService(
                SQLAlchemyContextRepository(session),
                bundle.context_summarizer,
                before_external=session.commit,
            )
            await service.maintain_customer(
                int(payload["customer_id"]),
                datetime.now(UTC),
            )

        return handle

    def build_complaint_review_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为客诉后台任务装配分析、脱敏上下文和员工通知。"""

        async def handle_complaint_review(payload: dict[str, Any]) -> None:
            """生成客诉分析并把后台编辑入口写入事务型发件箱。"""
            reviews = SQLAlchemyComplaintRepository(session)
            # 每次人工退回都必须生成一张新的复核卡。老队列没有版本时从记录读取，
            # 同一轮重试始终复用幂等键，首次分析保持旧键。
            review = await reviews.get(int(payload["review_id"]))
            version = review.version if review is not None else 0
            service = ComplaintReviewJobService(
                reviews=reviews,
                analyzer=bundle.complaint_analyzer,
                messages=SQLAlchemyComplaintMessageContext(SQLAlchemyMessageRepository(session)),
                notifications=TransactionalOutboxWeCom(
                    session,
                    source_message_id=f"complaint-review:{payload['review_id']}",
                    delivery_phase=f"analysis-{version}" if version else None,
                ),
                employee_userids=list(bundle.duty_userids),
                agent_id=bundle.agent_id,
                edit_url=(f"{bootstrap.public_base_url.rstrip('/')}/employee/complaints"),
                atomic=session.begin_nested,
            )
            await service.handle(payload)

        return handle_complaint_review

    def build_referral_draft_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """资料核实草稿：读取冻结的管家消息，按代次条件写回（Spec 2026-10-08 fix2 §2.6(3)）。"""

        async def handle_referral_draft(payload: dict[str, Any]) -> None:
            """在 worker 事务内整理一次草稿。"""
            await ReferralDraftJobService(
                referrals=SQLAlchemyKnowledgeReferralRepository(session),
                drafter=bundle.faq_drafter,
            ).handle(payload)

        return handle_referral_draft

    def build_hostex_event_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为当前 worker 事务创建百居易事件同步处理器。"""
        service = HostexSyncService(
            bundle.hostex,
            SQLAlchemyOperationsRepository(session),
            lifecycle=build_lifecycle_service(session, bundle),
            task_lifecycle=TaskLifecycleService(SQLAlchemyOperationsRepository(session)),
            before_external=session.commit,
        )

        async def handle_hostex_event(payload: dict[str, Any]) -> None:
            """按事件键同步一笔订单。"""
            await service.handle_event(str(payload["event_key"]))

        return handle_hostex_event

    def build_lifecycle_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为当前 worker 事务创建主动提醒发送处理器。"""
        service = build_lifecycle_service(session, bundle)

        async def handle_lifecycle(payload: dict[str, Any]) -> None:
            """按提醒编号执行发送前复核与状态回写。"""
            await service.deliver(int(payload["reminder_id"]))

        return handle_lifecycle

    def build_credential_part_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为当前 worker 事务创建禁止盲目重放的凭证部件发送器。"""
        sender = CredentialPartSender(
            SQLAlchemyCredentialDeliveryRepository(session),
            bundle.wecom,
            sensitive_data,
            private_file_storage,
            before_external=session.commit,
        )
        return sender.handle

    def build_customer_tag_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为当前 worker 事务创建幂等客户标签同步处理器。"""
        if bundle.contact_client is None:
            raise RuntimeError("企业微信客户联系尚未配置")
        service = CustomerTagSyncService(
            SQLAlchemyCustomerRepository(session),
            bundle.contact_client,
        )
        return service.handle

    def build_delivery_rewrite_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为首次安全拦截创建一次无工具改写处理器。"""

        async def compensate_unavailable(message_id: int) -> None:
            """上下文缺失时清 pending 并登记脱敏人工跟进。"""
            await _compensate_guest_delivery_failure(
                session,
                message_id,
                agent_id=bundle.agent_id,
                employee_userids=list(bundle.duty_userids),
            )

        service = GuestDeliveryRewriteJobService(
            repository=SQLAlchemyMessageRepository(session),
            rewriter=bundle.delivery_rewriter,
            outbox_factory=lambda message_id, guest_message_id: TransactionalOutboxWeCom(
                session,
                source_message_id=f"delivery-rewrite:{message_id}",
                delivery_phase="guest",
                source_guest_message_id=guest_message_id,
            ),
            before_model=session.commit,
            on_unavailable=compensate_unavailable,
            agent_id=bundle.agent_id,
            duty_employee_userids=list(bundle.duty_userids),
        )
        return service.handle

    def build_delivery_compensation_handler(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> JobHandler:
        """为改写或二次发送终态失败创建脱敏员工补偿处理器。"""

        async def handle(payload: dict[str, Any]) -> None:
            """清除原消息 pending 并登记一次去重人工通知。"""
            await _compensate_guest_delivery_failure(
                session,
                int(payload["message_id"]),
                agent_id=bundle.agent_id,
                employee_userids=list(bundle.duty_userids),
            )

        return handle

    def build_handoff_handlers(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> dict[str, JobHandler]:
        """转人工卡片发送、卡片按钮点击、结束原生会话三个处理器。"""

        def human_sessions() -> HumanSessionService:
            """同一 worker 事务内的人工会话服务；更新卡片时按会话现状重建内容。"""
            return HumanSessionService(
                session, bundle.wecom, agent_id=bundle.agent_id,
                duty_userids=bundle.duty_userids,
                card_for=lambda conversation, task_id: _handoff_card_for(
                    session, conversation, task_id, identity_resolver=bundle.wecom,
                    public_base_url=bootstrap.public_base_url,
                ),
                closed_card_for=lambda conversation: closed_referral_card(
                    conversation_id=conversation.id,
                    link=_conversation_chat_link(bootstrap.public_base_url, conversation),
                ),
            )

        async def send_handoff_card(payload: dict[str, Any]) -> None:
            """先按最新对话整理接手要点，再发卡片；整理失败时附客人最近原话。

            2026-09-29 用户审查：要点只随每小时维护更新，转人工那一刻常常还没整理，
            员工只看到「客人刚说：转人工」。整理规则与每小时维护完全相同，只是提前触发。
            资料核实卡片走单独分支，只用转交记录里的最小内容（Spec 2026-10-08 fix2 §2.6(2)）。
            """
            if payload.get("purpose") == REFERRAL_PURPOSE:
                await _send_referral_card(
                    session, bundle.wecom, payload, public_base_url=bootstrap.public_base_url
                )
                return
            card = HandoffCard(**payload["card"])
            customer_id = payload.get("customer_id")
            handover: tuple[str, ...] = ()
            preferences: tuple[str, ...] = ()
            if customer_id is not None:
                try:
                    await ContextRetentionService(
                        SQLAlchemyContextRepository(session),
                        bundle.context_summarizer,
                        before_external=session.commit,
                    ).maintain_customer(int(customer_id), datetime.now(UTC))
                except Exception as error:
                    # 整理失败不能挡住通知：丢弃半截写入，用已有要点或客人原话兜底。
                    logger.warning("转人工前整理要点失败：error_type=%s", type(error).__name__)
                    await session.rollback()
                brief = await SQLAlchemyContextRepository(session).handover_brief(
                    int(customer_id)
                )
                handover, preferences = brief.handover, brief.preferences
            title = "接手要点"
            if not handover:
                recent = (await session.scalars(
                    select(Message.content).where(
                        Message.conversation_id == card.conversation_id,
                        Message.origin == MessageOrigin.GUEST,
                        Message.content != "",
                    ).order_by(Message.id.desc()).limit(3)
                )).all()
                handover = tuple(str(item) for item in reversed(recent) if item)
                title = "客人最近说"
            card = replace(
                card, handover=handover, preferences=preferences, handover_title=title
            )
            try:
                await bundle.wecom.send_internal_template_card(
                    agent_id=int(payload["agent_id"]),
                    employee_userids=list(payload["employee_userids"]),
                    template_card=build_handoff_card(
                        card, stage="pending", task_id=str(payload["task_id"])
                    ),
                )
            except httpx.ConnectError as error:
                raise RetrySafeJobError("企业微信连接尚未建立") from error
            except WeComApiError as error:
                if error.error_code == 45009:
                    raise RetrySafeJobError("企业微信明确限流") from error
                raise

        async def handle_card_action(payload: dict[str, Any]) -> None:
            """员工点了「接入人工」或「交还 AI 助手」。"""
            try:
                await human_sessions().handle_card_action(payload)
            except httpx.ConnectError as error:
                raise RetrySafeJobError("企业微信连接尚未建立") from error

        async def end_native_session(payload: dict[str, Any]) -> None:
            """交还后结束仍在人工接待的原生会话，客人收到结束语、机器人恢复发送。"""
            try:
                # 1.61.1 之前登记的任务没有接管编号，按原方式执行（上线时生产没有排队中的）。
                handoff_id = payload.get("handoff_id")
                await human_sessions().end_native_session(
                    int(payload["conversation_id"]),
                    handoff_id=int(handoff_id) if handoff_id is not None else None,
                )
            except httpx.ConnectError as error:
                raise RetrySafeJobError("企业微信连接尚未建立") from error

        return {
            HANDOFF_CARD_JOB_TYPE: send_handoff_card,
            CARD_ACTION_JOB_TYPE: handle_card_action,
            KF_SESSION_END_JOB_TYPE: end_native_session,
        }

    async def record_external_call(record: Any) -> None:
        """把一次外部调用结果写入独立短事务。

        与业务事务分开：调用记录是可观测性，不该因为它写不进去而回滚一次成功
        的同步，也不该反过来被业务回滚抹掉——排障时最想看的恰恰是失败那一次。
        """
        async with factory() as session:
            session.add(
                ExternalRequest(
                    provider=record.provider,
                    method=record.method,
                    path=record.path,
                    request_id=record.request_id or None,
                    business_code=record.business_code,
                    succeeded=record.succeeded,
                )
            )
            await session.commit()

    async def build_worker_bindings(
        session: AsyncSession,
        bundle: RuntimeClientBundle,
    ) -> RuntimeWorkerBindings:
        """为一个已领取job一次性组装全部同revision处理器。"""
        handlers: dict[str, JobHandler] = {
            "faq_draft_generate": build_faq_draft_handler(session, bundle),
            KNOWLEDGE_REFERRAL_DRAFT_JOB_TYPE: build_referral_draft_handler(session, bundle),
            "complaint_review_generate": build_complaint_review_handler(session, bundle),
            "hostex_event": build_hostex_event_handler(session, bundle),
            "credential_send_part": build_credential_part_handler(session, bundle),
            GUEST_IMAGE_JOB_TYPE: _build_guest_image_handler(
                session,
                bundle.wecom,
                private_file_storage,
            ),
            "lifecycle_send": build_lifecycle_handler(session, bundle),
            "guest_delivery_rewrite": build_delivery_rewrite_handler(
                session,
                bundle,
            ),
            "guest_delivery_failure_compensate": (
                build_delivery_compensation_handler(session, bundle)
            ),
            "guest_reply_chain_undelivered": _build_reply_chain_undelivered_handler(
                session,
                bundle,
            ),
            SEND_FAILURE_REMATCH_JOB_TYPE: _build_send_failure_rematch_handler(
                session,
                bundle,
                lifecycle=build_lifecycle_service(session, bundle),
            ),
            "customer_context_refresh": build_context_refresh_handler(
                session,
                bundle,
            ),
            "wecom_process_message": lambda payload: handle_deferred_message(
                payload,
                bundle,
            ),
        }
        handlers.update(build_handoff_handlers(session, bundle))
        if bundle.contact_client is not None:
            handlers["customer_tag_sync"] = build_customer_tag_handler(session, bundle)
        return RuntimeWorkerBindings(
            sync_handler=build_sync_handler(bundle),
            wecom=bundle.wecom,
            handlers=handlers,
        )

    async def start_runtime_services(
        snapshot: RuntimeConfigSnapshot,
        revision: int,
        *,
        configuration_healthy: bool = True,
    ) -> None:
        """串行执行首次完整装配或后续swap，失败时不发布半成品运行时。"""
        nonlocal runtime_registry
        async with runtime_start_lock:
            if runtime_closing:
                raise RuntimeError("应用运行时正在关闭")
            candidate = await build_candidate_bundle(snapshot, revision)
            if runtime_closing:
                await complete_cleanup(candidate.aclose())
                raise RuntimeError("应用运行时正在关闭")
            if runtime_registry is not None:
                try:
                    await runtime_registry.swap(candidate)
                except BaseException:
                    with contextlib.suppress(BaseException):
                        await candidate.aclose()
                    raise
                return

            candidate_registry = RuntimeClientRegistry(
                candidate,
                resource_health_setter=lambda value: setattr(
                    app.state,
                    "runtime_resources_healthy",
                    value,
                ),
                configuration_healthy=configuration_healthy,
            )
            approval_service = SessionApprovalPageService(
                factory=factory,
                registry=candidate_registry,
                sensitive_data=approval_sensitive_data,
            )
            customer_service = SessionCustomerAdminService(
                factory,
                sensitive_data,
                registry=candidate_registry,
            )
            # 启动宽限期避免首次补拉前被误报；真实心跳会覆盖初始时间。
            health_service = OperationalHealthService(
                database_probe=database_probe,
                heartbeat_getter=lambda: app.state.worker_last_heartbeat,
                poll_heartbeat_getter=lambda: app.state.wecom_poll_last_success,
                hostex_heartbeat_getter=(lambda: app.state.hostex_sync_last_success),
                context_heartbeat_getter=(lambda: app.state.context_maintenance_last_success),
                lifecycle_heartbeat_getter=(lambda: app.state.lifecycle_scheduler_last_success),
                task_lifecycle_heartbeat_getter=(lambda: app.state.task_lifecycle_last_success),
                configuration_ok=admin_auth_available and runtime_writable,
                web_search_status_getter=web_search_state.get,
                runtime_status_provider=candidate_registry.status,
                runtime_revision_provider=runtime_revision_provider,
            )
            started_tasks: list[asyncio.Task[None]] = []

            def record_hostex_reconcile_success(value: datetime) -> None:
                """同时刷新健康心跳与房态数据来源时间。"""
                app.state.hostex_sync_last_success = value
                app.state.hostex_data_last_success = value

            try:
                started_tasks.append(
                    _create_runtime_task(
                        _run_worker_loop(
                            app,
                            factory=factory,
                            registry=candidate_registry,
                            runtime_handler_factory=build_worker_bindings,
                            attachment_cleanup_handler=attachment_cleanup_handler,
                            excluded_job_types=_MODEL_JOB_TYPES,
                            recover_stale=True,
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(
                        _run_worker_loop(
                            app,
                            factory=factory,
                            registry=candidate_registry,
                            runtime_handler_factory=build_worker_bindings,
                            included_job_types=_MODEL_JOB_TYPES,
                            recover_stale=True,
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(
                        _run_wecom_poll_loop(
                            app,
                            registry=candidate_registry,
                            runtime_poller_factory=lambda bundle: WeComMessagePoller(
                                api=bundle.wecom,
                                handler=build_sync_handler(bundle),
                            ),
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(_run_faq_maintenance_loop(factory=factory))
                )
                started_tasks.append(_create_runtime_task(_run_retention_loop(factory)))
                started_tasks.append(
                    _create_runtime_task(
                        _run_knowledge_embedding_loop(
                            factory=factory,
                            registry=candidate_registry,
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(
                        _run_context_maintenance_loop(
                            factory=factory,
                            registry=candidate_registry,
                            heartbeat=lambda value: setattr(
                                app.state,
                                "context_maintenance_last_success",
                                value,
                            ),
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(
                        _run_hostex_reconcile_loop(
                            factory=factory,
                            registry=candidate_registry,
                            runtime_lifecycle_factory=build_lifecycle_service,
                            sync_heartbeat=record_hostex_reconcile_success,
                            lifecycle_heartbeat=lambda value: setattr(
                                app.state,
                                "lifecycle_scheduler_last_success",
                                value,
                            ),
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(
                        _run_task_lifecycle_loop(
                            factory,
                            heartbeat=lambda value: setattr(
                                app.state,
                                "task_lifecycle_last_success",
                                value,
                            ),
                            result_recorder=lambda result: setattr(
                                app.state,
                                "task_lifecycle_last_result",
                                {
                                    "scanned": result.scanned,
                                    "expired": result.expired,
                                    "skipped": result.skipped,
                                },
                            ),
                        )
                    )
                )
                started_tasks.append(
                    _create_runtime_task(
                        _run_conversation_release_loop(
                            factory, registry=candidate_registry,
                            public_base_url=bootstrap.public_base_url,
                        )
                    )
                )
            except BaseException:
                for task in started_tasks:
                    task.cancel()
                for task in started_tasks:
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                with contextlib.suppress(BaseException):
                    await candidate_registry.close()
                raise

            # create_task在下一次让出事件循环前不会运行，故此处原子发布完整state。
            app.state.approval_page_service = approval_service
            app.state.customer_admin_service = customer_service
            app.state.health_service = health_service
            app.state.runtime_client_registry = candidate_registry
            debug_limiter = AdminDebugRateLimiter(limit=10)
            app.state.admin_debug_rate_limiter = debug_limiter
            app.state.admin_debug_service = AdminDebugService(
                registry=candidate_registry,
                properties=SessionDebugPropertyRepository(factory),
                audits=SessionDebugAuditRepository(factory),
                limiter=debug_limiter,
                local_date_provider=lambda: datetime.now(ZoneInfo("Asia/Shanghai")).date(),
            )
            app.state.admin_diagnostics_service = AdminDiagnosticsService(
                health=health_service,
                repository=diagnostics_repository,
                registry=candidate_registry,
                started_at=startup_time,
                version=app_version,
            )
            runtime_registry = candidate_registry
            background_tasks.extend(started_tasks)

    runtime_config_service.configure_runtime_activation(
        runtime_activator=start_runtime_services,
    )

    async def shutdown_runtime() -> None:
        """等待配置操作与运行装配退出后，再清理全部生命周期资源。"""
        # 配置操作可在tester、补偿或提交阶段，须先等待整个临界区退出。
        await runtime_config_service.wait_for_activation_idle()
        # closing在外层同步置位；锁仅作为在途构造/发布完成的屏障。
        async with runtime_start_lock:
            pass
        try:
            for task in background_tasks:
                task.cancel()
            for task in background_tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        finally:
            try:
                if runtime_registry is not None:
                    await runtime_registry.close()
            finally:
                _clear_lifespan_state(app)
                if argon2_executor is not None:
                    # 等待仍在执行的 Argon2 线程退出，并取消尚未开始的排队任务。
                    await asyncio.to_thread(
                        argon2_executor.shutdown,
                        wait=True,
                        cancel_futures=True,
                    )
                await engine.dispose()

    try:
        if runtime_snapshot is not None:
            async with factory() as revision_session:
                runtime_state = await SQLAlchemyRuntimeConfigRepository(
                    revision_session
                ).get_state()
                initial_revision = int(runtime_state.revision)
                await revision_session.commit()
            await start_runtime_services(
                runtime_snapshot,
                initial_revision,
                configuration_healthy=not runtime_degraded,
            )
        yield
    except asyncio.CancelledError as error:
        runtime_closing = True
        runtime_config_service.begin_closing()
        await complete_cleanup(shutdown_runtime(), pending_cancel=error)
        raise error
    except BaseException:
        runtime_closing = True
        runtime_config_service.begin_closing()
        await complete_cleanup(shutdown_runtime())
        raise
    else:
        runtime_closing = True
        runtime_config_service.begin_closing()
        await complete_cleanup(shutdown_runtime())
