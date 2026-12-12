import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from weakref import WeakKeyDictionary

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from homestay_bot.domain.enums import (
    ComplaintReviewStatus,
    CredentialDeliveryStatus,
    JobStatus,
    KnowledgeReferralStatus,
)
from homestay_bot.domain.models import (
    ComplaintReview,
    CredentialDelivery,
    CredentialDeliveryPart,
    Job,
    KnowledgeReferral,
)
from homestay_bot.repositories.complaints import SQLAlchemyComplaintRepository
from homestay_bot.repositories.conversations import SQLAlchemyMessageRepository
from homestay_bot.repositories.lifecycle_reminders import fail_scheduled_reminder
from homestay_bot.worker import DEFERRED_RETRY_MAX_ATTEMPTS, DeferredRetryJobError

GUEST_IMAGE_JOB_TYPE = "wecom_send_image"
_SQLITE_CLAIM_LOCKS: WeakKeyDictionary[AsyncEngine, asyncio.Lock] = WeakKeyDictionary()


class SQLAlchemyJobRepository:
    """使用数据库行锁实现可恢复的持久化任务队列。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        included_job_types: set[str] | None = None,
        excluded_job_types: set[str] | None = None,
    ) -> None:
        """绑定当前 worker 数据库会话。"""
        self._session = session
        self._included_job_types = included_job_types
        self._excluded_job_types = excluded_job_types or set()
        self._claim_lock: asyncio.Lock | None = None

    async def exists_dedupe_key(self, dedupe_key: str) -> bool:
        """判断幂等键是否已有任务，供分阶段出站避免重复写入。"""
        statement = select(Job.id).where(Job.dedupe_key == dedupe_key)
        return await self._session.scalar(statement) is not None

    async def status_for_dedupe_key(self, dedupe_key: str) -> JobStatus | None:
        """按幂等键只读返回任务状态，不读取已经清空或可能敏感的载荷。"""

        return cast(
            JobStatus | None,
            await self._session.scalar(
                select(Job.status).where(Job.dedupe_key == dedupe_key)
            ),
        )

    async def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        available_at: datetime | None = None,
        dedupe_key: str | None = None,
    ) -> Job:
        """创建待执行任务并立即刷新主键。"""
        if dedupe_key is not None:
            existing = cast(
                Job | None,
                await self._session.scalar(
                    select(Job).where(Job.dedupe_key == dedupe_key)
                ),
            )
            if existing is not None:
                return existing
        job = Job(
            job_type=job_type,
            dedupe_key=dedupe_key,
            payload=payload,
            status=JobStatus.PENDING,
            attempts=0,
            available_at=available_at or datetime.now(UTC),
        )
        # begin_nested 的隐式预刷新必须在捕获范围外完成，避免误吞外层事务错误。
        await self._session.flush()
        try:
            async with self._session.begin_nested():
                # 只把候选任务放进保存点，唯一键竞争不得回滚外层业务写入。
                self._session.add(job)
                await self._session.flush()
        except IntegrityError:
            if dedupe_key is None:
                raise
            existing = cast(
                Job | None,
                await self._session.scalar(
                    select(Job).where(Job.dedupe_key == dedupe_key)
                ),
            )
            if existing is None:
                raise
            return existing
        return job

    async def claim_next(self, *, now: datetime | None = None) -> Job | None:
        """使用行锁领取任务；SQLite 下持锁到 RUNNING 状态提交完成。"""
        claim_time = now or datetime.now(UTC)
        claim_lock = self._sqlite_claim_lock()
        if claim_lock is not None:
            # SQLite 不支持 FOR UPDATE，进程锁必须覆盖读取 PENDING 到提交 RUNNING；
            # handler 执行阶段无需持锁，不同任务可由两个 worker 并发处理。
            await claim_lock.acquire()
            self._claim_lock = claim_lock
        conditions = [
            Job.status == JobStatus.PENDING,
            Job.available_at <= claim_time,
        ]
        if self._included_job_types is not None:
            conditions.append(Job.job_type.in_(self._included_job_types))
        if self._excluded_job_types:
            conditions.append(Job.job_type.not_in(self._excluded_job_types))
        statement = (
            select(Job)
            .where(*conditions)
            .order_by(Job.available_at, Job.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        try:
            job = await self._session.scalar(statement)
            if job is None:
                await self.release_claim_lock()
                return None
            job.status = JobStatus.RUNNING
            job.attempts += 1
            job.locked_at = claim_time
            await self._session.flush()
            return job
        except BaseException:
            await self.release_claim_lock()
            raise

    def _sqlite_claim_lock(self) -> asyncio.Lock | None:
        """返回当前 SQLite 引擎的进程内领取锁，PostgreSQL 不需要该锁。"""
        bind = self._session.bind
        if bind is None or bind.dialect.name != "sqlite":
            return None
        engine = cast(AsyncEngine, bind)
        lock = _SQLITE_CLAIM_LOCKS.get(engine)
        if lock is None:
            lock = asyncio.Lock()
            _SQLITE_CLAIM_LOCKS[engine] = lock
        return lock

    async def release_claim_lock(self) -> None:
        """释放 SQLite 领取锁；由 worker 在领取提交后或异常退出时调用。"""
        if self._claim_lock is None:
            return
        lock, self._claim_lock = self._claim_lock, None
        if lock.locked():
            lock.release()

    def _job_type_conditions(self) -> list[Any]:
        """构造当前 worker 的任务类型过滤条件，供领取和恢复共用。"""
        conditions: list[Any] = []
        if self._included_job_types is not None:
            conditions.append(Job.job_type.in_(self._included_job_types))
        if self._excluded_job_types:
            conditions.append(Job.job_type.not_in(self._excluded_job_types))
        return conditions

    async def recover_stale(
        self,
        *,
        before: datetime,
        max_attempts: int = 3,
    ) -> int:
        """按 worker 类型恢复遗留任务，并在达到上限时终止重试。"""
        non_replayable_types = {
            "credential_send_part",
            GUEST_IMAGE_JOB_TYPE,
            "wecom_send_text",
            "wecom_send_internal_text",
            "wecom_send_internal_card",
            "hostex_create_reservation",
            "lifecycle_send",
        }
        await self._enqueue_stale_delivery_compensations(
            before=before,
            max_attempts=max_attempts,
        )
        # 必须在清空载荷之前：part_id 只存在于 payload 里，先把它抹掉再补偿，
        # 就再也找不到这条任务对应的是哪个凭证部件了。
        await self._compensate_stale_credential_parts(before)
        await self._fail_stale_referral_drafts(before, max(1, max_attempts))
        failed_statement = (
            update(Job)
            .where(
                Job.status == JobStatus.RUNNING,
                Job.locked_at < before,
                Job.job_type.in_(non_replayable_types),
                *self._job_type_conditions(),
            )
            .values(
                status=JobStatus.FAILED,
                locked_at=None,
                last_error_code="stale_non_replayable",
            )
            .returning(Job)
        )
        normalized_max_attempts = max(1, max_attempts)
        # 上一次以「长期等待」结束的作业（领取不会清掉 last_error_code）按等待上限
        # 判断，进程中断后回到 PENDING 并保留载荷；不可重放的外部发送不在此列
        # （Spec 2026-11-19 M6）。
        waiting = Job.last_error_code == DeferredRetryJobError.__name__
        deferred_retry_statement = (
            update(Job)
            .where(
                Job.status == JobStatus.RUNNING,
                Job.locked_at < before,
                Job.job_type.not_in(non_replayable_types),
                waiting,
                Job.attempts < DEFERRED_RETRY_MAX_ATTEMPTS,
                *self._job_type_conditions(),
            )
            .values(
                status=JobStatus.PENDING,
                locked_at=None,
                last_error_code="stale_lock_recovered",
            )
        )
        maxed_out_statement = (
            update(Job)
            .where(
                Job.status == JobStatus.RUNNING,
                Job.locked_at < before,
                Job.job_type.not_in(non_replayable_types),
                Job.attempts >= normalized_max_attempts,
                *self._job_type_conditions(),
            )
            .values(
                status=JobStatus.FAILED,
                locked_at=None,
                last_error_code="stale_retry_limit",
            )
            .returning(Job)
        )
        retry_statement = (
            update(Job)
            .where(
                Job.status == JobStatus.RUNNING,
                Job.locked_at < before,
                Job.job_type.not_in(non_replayable_types),
                Job.attempts < normalized_max_attempts,
                *self._job_type_conditions(),
            )
            .values(
                status=JobStatus.PENDING,
                locked_at=None,
                last_error_code="stale_lock_recovered",
            )
        )
        await self._mark_stale_complaint_deliveries(before)
        # 只为实际从 RUNNING 转为 FAILED 的图片登记核查，和清空敏感载荷同事务提交。
        failed_jobs = (await self._session.scalars(failed_statement)).all()
        # 必须先于下面两条普通恢复执行，否则等待中的作业会被三次上限抢先终止。
        deferred_retried = cast(
            CursorResult[Any], await self._session.execute(deferred_retry_statement)
        )
        # 只补偿本事务真正终结的作业，先用原载荷定位业务对象，再清空。
        maxed_out = (await self._session.scalars(maxed_out_statement)).all()
        for job in (*failed_jobs, *maxed_out):
            if job.job_type == GUEST_IMAGE_JOB_TYPE:
                await self.enqueue_unknown_image_review(job)
            await self._settle_failed_work(job)
            job.payload = {}
        retried = cast(
            CursorResult[Any], await self._session.execute(retry_statement)
        )
        await self._session.flush()
        return (
            len(failed_jobs)
            + int(deferred_retried.rowcount)
            + len(maxed_out)
            + int(retried.rowcount)
        )

    async def enqueue_unknown_image_review(self, job: Job) -> None:
        """按图片作业编号去重，给员工留下内部定位信息；旧载荷可用客服和客人编号反查会话。"""
        payload = job.payload
        conversation_id = payload.get("conversation_id")
        if conversation_id is None and payload.get("open_kfid") and payload.get("external_userid"):
            conversation_id = await SQLAlchemyMessageRepository(self._session).find_conversation_id(
                payload["open_kfid"], payload["external_userid"]
            )
        # 旧载荷可能缺少分组或段号，作业编号仍能独立定位，且不会把两张图的核查合并。
        group = f"image-job:{job.id}"
        review = {"group": group, "unknown_image_job_id": job.id}
        if conversation_id is not None:
            review["conversation_id"] = conversation_id
        chain = payload.get("reply_chain")
        if isinstance(chain, dict) and chain.get("index") and chain.get("total"):
            review.update(index=chain["index"], total=chain["total"])
        await self.enqueue(
            "guest_reply_chain_undelivered", review, dedupe_key=f"reply-chain-undelivered:{group}"
        )

    async def _enqueue_stale_delivery_compensations(
        self,
        *,
        before: datetime,
        max_attempts: int,
    ) -> None:
        """为遗留改写或二次发送登记去重人工补偿任务。"""
        stale_jobs = list(
            (
                await self._session.scalars(
                    select(Job).where(
                        Job.status == JobStatus.RUNNING,
                        Job.locked_at < before,
                        Job.job_type.in_(
                            {"guest_delivery_rewrite", "wecom_send_text"}
                        ),
                        *self._job_type_conditions(),
                    )
                )
            ).all()
        )
        normalized_max_attempts = max(1, max_attempts)
        for job in stale_jobs:
            message_id: int | None = None
            if (
                job.job_type == "guest_delivery_rewrite"
                and job.attempts >= normalized_max_attempts
            ):
                raw_message_id = job.payload.get("message_id")
                if isinstance(raw_message_id, int):
                    message_id = raw_message_id
            elif job.job_type == "wecom_send_text":
                raw_retry_id = job.payload.get("retry_of_message_id")
                try:
                    message_id = int(raw_retry_id) if raw_retry_id else None
                except (TypeError, ValueError):
                    message_id = None
            if message_id is None or message_id <= 0:
                continue
            await self.enqueue(
                "guest_delivery_failure_compensate",
                {"message_id": message_id},
                dedupe_key=f"delivery-compensate:{message_id}",
            )

    async def _fail_stale_referral_drafts(self, before: datetime, max_attempts: int) -> None:
        """超时耗尽的资料核实草稿作业：在清空载荷之前把对应转交写为草稿失败。

        `recover_stale` 对达到上限的 RUNNING 作业直接置 FAILED、清空载荷，不调用失败回调；
        载荷清空后就找不到转交编号与代次（Spec 2026-10-08 fix2 §2.6(3)，V8-R2）。只更新
        「整理中 + 当前代次」，数据库错误照常传播。
        """
        stale_jobs = (
            await self._session.scalars(
                select(Job).where(
                    Job.status == JobStatus.RUNNING,
                    Job.locked_at < before,
                    Job.job_type == "knowledge_referral_draft",
                    Job.attempts >= max_attempts,
                    *self._job_type_conditions(),
                )
            )
        ).all()
        for job in stale_jobs:
            referral_id = job.payload.get("referral_id")
            generation = job.payload.get("generation")
            if not isinstance(referral_id, int) or not isinstance(generation, int):
                continue
            await self._session.execute(
                update(KnowledgeReferral)
                .where(
                    KnowledgeReferral.id == referral_id,
                    KnowledgeReferral.status == KnowledgeReferralStatus.DRAFTING,
                    KnowledgeReferral.generation == generation,
                )
                .values(status=KnowledgeReferralStatus.DRAFT_FAILED)
                .execution_options(synchronize_session=False)
            )

    async def _compensate_stale_credential_parts(self, before: datetime) -> None:
        """worker 超时被判定失败前，先把凭证部件与整组落成明确状态并留下人工待办。

        `credential_send_part` 属于不可重放任务：外部调用可能已经发出，结果未知。
        原先只把 Job 置为 FAILED 并清空载荷，凭证部件仍停在 PENDING，人工任务为 0
        ——系统不再自动处理，却没有任何人能接手的业务待办。

        结果未知时不自动重发密码或二维码：整组转人工，尚未开始的同组部件一并暂停。
        """
        stale_jobs = list(
            (
                await self._session.scalars(
                    select(Job).where(
                        Job.status == JobStatus.RUNNING,
                        Job.locked_at < before,
                        Job.job_type == "credential_send_part",
                        *self._job_type_conditions(),
                    )
                )
            ).all()
        )
        for job in stale_jobs:
            raw_part_id = job.payload.get("part_id")
            if not isinstance(raw_part_id, int):
                continue
            part = await self._session.get(CredentialDeliveryPart, raw_part_id)
            if part is None or part.status is not CredentialDeliveryStatus.PENDING:
                continue
            part.status = CredentialDeliveryStatus.MANUAL_FOLLOWUP
            part.error_code = "stale_worker_result_unknown"
            delivery = await self._session.get(CredentialDelivery, part.delivery_id)
            if delivery is None:
                continue
            siblings = await self._session.scalars(
                select(CredentialDeliveryPart).where(
                    CredentialDeliveryPart.delivery_id == delivery.id
                )
            )
            for sibling in siblings:
                if sibling.status is CredentialDeliveryStatus.PENDING:
                    sibling.status = CredentialDeliveryStatus.MANUAL_FOLLOWUP
                    sibling.error_code = "sibling_part_result_unknown"
            delivery.status = CredentialDeliveryStatus.MANUAL_FOLLOWUP
            await self.enqueue(
                "credential_failure_review",
                {"delivery_id": delivery.id},
                dedupe_key=f"credential-failure-review:{delivery.id}",
            )
        await self._session.flush()

    async def _mark_stale_complaint_deliveries(self, before: datetime) -> None:
        """把遗留客诉发送任务同步回写为投递失败，避免状态永久排队。"""
        jobs = list(
            (
                await self._session.scalars(
                    select(Job).where(
                        Job.status == JobStatus.RUNNING,
                        Job.locked_at < before,
                        Job.job_type == "wecom_send_text",
                        *self._job_type_conditions(),
                    )
                )
            ).all()
        )
        for job in jobs:
            outbox_id = job.payload.get("outbox_id")
            if not isinstance(outbox_id, str) or not outbox_id:
                continue
            review = await self._session.scalar(
                select(ComplaintReview).where(
                    ComplaintReview.delivery_outbox_id == outbox_id
                )
            )
            if review is None or review.status is not ComplaintReviewStatus.SEND_QUEUED:
                continue
            review.status = ComplaintReviewStatus.DELIVERY_FAILED
            review.sent_at = None
            review.delivery_error_code = "stale_non_replayable"
            review.version += 1

    async def mark_completed(self, job: Job) -> None:
        """标记任务完成并清除锁时间。"""
        job.status = JobStatus.COMPLETED
        job.locked_at = None
        job.last_error_code = None
        # 1.41.0 起完成后保留载荷供排障：用户决定服务器可以记录客人信息。作业行本身
        # 仍按保留期清理（retention.JOB_RETENTION_DAYS）。
        await self._session.flush()

    async def _settle_failed_work(self, job: Job) -> None:
        """重试耗尽和进程中断共用终态补偿，业务记录与作业在同一事务中终结。"""
        if job.job_type == "lifecycle_send":
            reminder_id = job.payload.get("reminder_id")
            if type(reminder_id) is int:
                await fail_scheduled_reminder(self._session, reminder_id, "send_result_uncertain")
        elif job.job_type == "complaint_review_generate":
            review_id = job.payload.get("review_id")
            # 已有的首次分析任务带来源编号，旧版退回任务只有 review_id。
            version = job.payload.get("version", 0 if "source_message_id" in job.payload else None)
            if type(review_id) is int and (version is None or type(version) is int):
                await SQLAlchemyComplaintRepository(self._session).mark_analysis_failed(
                    review_id, version
                )

    async def mark_failed(
        self,
        job: Job,
        *,
        error_code: str,
        retry_allowed: bool,
        max_attempts: int,
    ) -> None:
        """按明确重试策略延迟重排，禁止写任务被自动重放。"""
        job.last_error_code = error_code[:64]
        job.locked_at = None
        if retry_allowed and job.attempts < max_attempts:
            job.status = JobStatus.PENDING
            job.available_at = datetime.now(UTC) + timedelta(
                # 长期等待管理员配置的任务按小时低频重试，避免指数溢出。
                seconds=min(2 ** min(max(job.attempts, 1), 12), 3600)
            )
        else:
            job.status = JobStatus.FAILED
            await self._settle_failed_work(job)
            # 失败终态同样保留载荷，排障时能看到发了什么（1.41.0）。
        await self._session.flush()
