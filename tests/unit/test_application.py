import asyncio
import contextlib
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.exc import IntegrityError, OperationalError

from homestay_bot import application
from homestay_bot.domain.enums import BusinessTaskStatus, EmployeeRole
from homestay_bot.services.private_file_storage import PrivateFileStorage


class StopWorkerRetry(RuntimeError):
    """表示测试已观察到 worker 在数据库锁冲突后继续重试。"""


class StopFaqMaintenance(RuntimeError):
    """表示测试已观察到一次 FAQ 周期维护。"""


class StopContextMaintenance(RuntimeError):
    """表示测试已观察到一次客户上下文周期维护。"""


class StopHostexReconcile(RuntimeError):
    """表示测试已观察到一次百居易对账。"""


class StopTaskLifecycle(RuntimeError):
    """表示测试已观察到一次任务生命周期巡检。"""


class StopRetentionLoop(RuntimeError):
    """表示测试已观察到一次历史记录清理。"""


def test_deferred_payload_restores_fast_ack_delivery_metadata() -> None:
    """worker 载荷必须完整恢复安抚摘要和 outbox 编号。"""
    message = application._deferred_message_from_payload(
        {
            "msgid": "msg-1",
            "open_kfid": "wk-1",
            "external_userid": "wm-1",
            "origin": "guest",
            "msgtype": "text",
            "content": "灯坏了修一下",
            "sent_at": "2026-08-14T02:23:51+08:00",
            "fast_ack_sha256": "a" * 64,
            "fast_ack_outbox_id": "outbox:fast-ack",
            "merged_guest_count": 3,
        }
    )

    assert message.metadata == {
        "fast_ack_sha256": "a" * 64,
        "fast_ack_outbox_id": "outbox:fast-ack",
        "merged_guest_count": "3",
    }


@pytest.mark.asyncio
async def test_deferred_dispatch_separates_debounce_and_final_phases() -> None:
    """同一 worker 必须把静默任务和最终回复任务分发到不同服务入口。"""
    calls: list[tuple[str, str]] = []

    class ConversationServiceStub:
        """记录延迟任务选择的会话服务入口。"""

        async def process_debounced_message(self, message) -> None:
            """记录静默阶段调用。"""
            calls.append(("debounce", message.msgid))

        async def process_recorded_message(self, message) -> None:
            """记录最终阶段调用。"""
            calls.append(("final", message.msgid))

    message = application._deferred_message_from_payload(
        {
            "msgid": "msg-1",
            "open_kfid": "wk-1",
            "external_userid": "wm-1",
            "origin": "guest",
            "msgtype": "text",
            "content": "灯坏了",
            "sent_at": "2026-08-14T02:23:51+08:00",
        }
    )
    service = ConversationServiceStub()

    await application._dispatch_deferred_message(
        service,
        message,
        phase="debounce",
    )
    await application._dispatch_deferred_message(
        service,
        message,
        phase="final",
    )

    assert calls == [("debounce", "msg-1"), ("final", "msg-1")]


def test_deferred_ack_and_final_use_distinct_outbox_delivery_phases() -> None:
    """静默阶段安抚与最终回复必须生成不同的事务 outbox 幂等键。"""
    assert application._guest_delivery_phase(
        deferred=True,
        deferred_phase="debounce",
    ) == "ack"
    assert application._guest_delivery_phase(
        deferred=True,
        deferred_phase="final",
    ) == "final"
    assert application._guest_delivery_phase(
        deferred=False,
        deferred_phase="final",
    ) is None


class _RetentionSession:
    """模拟一批清理使用的短会话，只记录是否提交。"""

    def __init__(self, index: int, log: list[tuple[str, int]]) -> None:
        """绑定会话序号和共享事件日志。"""
        self.index = index
        self.committed = False
        self._log = log

    async def commit(self) -> None:
        """记录本批提交。"""
        self.committed = True
        self._log.append(("commit", self.index))


class _RetentionSessionFactory:
    """每次调用给出一个新会话；未提交就退出视为回滚。"""

    def __init__(self) -> None:
        """初始化会话列表与提交/回滚日志。"""
        self.sessions: list[_RetentionSession] = []
        self.log: list[tuple[str, int]] = []

    def __call__(self) -> Any:
        """返回异步上下文管理器，模拟 `async with factory() as session`。"""
        session = _RetentionSession(len(self.sessions), self.log)
        self.sessions.append(session)
        log = self.log

        class Context:
            """退出时未提交则记为回滚，异常照常向外传播。"""

            async def __aenter__(self) -> _RetentionSession:
                """进入本批会话。"""
                return session

            async def __aexit__(self, exc_type, exc, traceback) -> None:
                """会话关闭即回滚未提交的写入。"""
                if not session.committed:
                    log.append(("rollback", session.index))

        return Context()


def _retention_repository(
    general: list[Any],
    archived: list[Any],
    seen: list[tuple[str, int, datetime]],
) -> type:
    """按脚本逐批返回计数或抛出异常的清理仓储替身，批量固定为 2。"""

    class RetentionRepositoryStub:
        """记录每次调用绑定的会话与轮次时间。"""

        PURGE_BATCH_SIZE = 2
        ARCHIVED_TASK_BATCH_SIZE = 2

        def __init__(self, session: _RetentionSession) -> None:
            """绑定当前批的短会话。"""
            self._session = session

        async def purge(self, *, now: datetime, batch_size: int) -> dict[str, int]:
            """按脚本返回通用清理计数。"""
            assert batch_size == 2
            seen.append(("general", self._session.index, now))
            outcome = general.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return cast(dict[str, int], outcome)

        async def purge_archived_tasks(self, *, now: datetime, batch_size: int) -> int:
            """按脚本返回归档清理数量。"""
            assert batch_size == 2
            seen.append(("archived", self._session.index, now))
            outcome = archived.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return cast(int, outcome)

    return RetentionRepositoryStub


def _general_counts(**overrides: int) -> dict[str, int]:
    """返回通用清理五类计数，未指定的为零。"""
    counts = {
        "booking_approval_pii": 0,
        "jobs": 0,
        "external_requests": 0,
        "hostex_webhook_events": 0,
        "audit_logs": 0,
    }
    counts.update(overrides)
    return counts


def _retention_summary(caplog) -> str:
    """取出本轮结束时的汇总日志。"""
    summaries = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("历史记录清理轮次结束")
    ]
    assert len(summaries) == 1
    return summaries[0]


@pytest.mark.asyncio
async def test_retention_round_commits_each_batch_until_short(
    monkeypatch,
    caplog,
) -> None:
    """每批一个短会话各自提交；任一类满批就继续，都不满才结束该阶段。"""
    seen: list[tuple[str, int, datetime]] = []
    monkeypatch.setattr(
        application,
        "SQLAlchemyRetentionRepository",
        _retention_repository(
            general=[_general_counts(jobs=2, audit_logs=1), _general_counts(jobs=1)],
            archived=[2, 1],
            seen=seen,
        ),
    )
    factory = _RetentionSessionFactory()
    now = datetime(2026, 9, 21, 3, tzinfo=UTC)

    with caplog.at_level(logging.INFO, logger="homestay_bot.application"):
        await application._run_retention_round(cast(Any, factory), now=now)

    # 四批四个会话，各自提交，没有任何回滚
    assert factory.log == [("commit", 0), ("commit", 1), ("commit", 2), ("commit", 3)]
    assert [(phase, index) for phase, index, _ in seen] == [
        ("general", 0),
        ("general", 1),
        ("archived", 2),
        ("archived", 3),
    ]
    assert {value for _, _, value in seen} == {now}
    summary = _retention_summary(caplog)
    assert "jobs=3" in summary
    assert "audit_logs=1" in summary
    assert "archived_tasks=3" in summary
    assert "general_batches=2" in summary
    assert "archived_batches=2" in summary
    assert "failed_phases=none" in summary
    assert "possibly_incomplete=none" in summary


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_phase", ["general", "archived_tasks"])
async def test_retention_batch_failure_keeps_committed_work_and_other_phase(
    monkeypatch,
    caplog,
    failing_phase: str,
) -> None:
    """某批失败只回滚当前批：此前批次保留，另一阶段照常用新会话执行。

    失败日志只留阶段、批次、异常类型与 SQLSTATE，不得带出异常正文里的 SQL
    语句和参数。
    """
    failure = OperationalError(
        "DELETE FROM business_tasks WHERE id IN (?)",
        {"file_ids": ["secret-file-id"]},
        sqlite3.OperationalError("database is locked"),
    )
    general: list[Any] = [_general_counts(jobs=2), _general_counts(jobs=1)]
    archived: list[Any] = [2, 1]
    if failing_phase == "general":
        general[1] = failure
    else:
        archived[1] = failure
    seen: list[tuple[str, int, datetime]] = []
    monkeypatch.setattr(
        application,
        "SQLAlchemyRetentionRepository",
        _retention_repository(general=general, archived=archived, seen=seen),
    )
    factory = _RetentionSessionFactory()

    with caplog.at_level(logging.INFO, logger="homestay_bot.application"):
        await application._run_retention_round(
            cast(Any, factory),
            now=datetime(2026, 9, 21, tzinfo=UTC),
        )

    # 每批都是新会话；失败批回滚，前后已提交的批次不受影响
    assert factory.log == [
        ("commit", 0),
        ("commit", 1) if failing_phase == "archived_tasks" else ("rollback", 1),
        ("commit", 2),
        ("rollback", 3) if failing_phase == "archived_tasks" else ("commit", 3),
    ]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert warnings == [
        f"历史记录清理阶段失败，已回滚当前批：phase={failing_phase} batch=2 "
        "error_type=OperationalError sqlstate=None"
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert "secret-file-id" not in caplog.text
    assert "DELETE FROM" not in caplog.text
    summary = _retention_summary(caplog)
    # 只统计已提交批次
    if failing_phase == "general":
        assert "jobs=2" in summary
        assert "archived_tasks=3" in summary
    else:
        assert "jobs=3" in summary
        assert "archived_tasks=2" in summary
    assert f"failed_phases={failing_phase}" in summary


@pytest.mark.asyncio
async def test_retention_phase_stops_at_batch_cap_and_flags_possible_backlog(
    monkeypatch,
    caplog,
) -> None:
    """持续满批时到上限即停并提示可能未完成，下一次每日调度再继续。"""
    monkeypatch.setattr(application, "RETENTION_MAX_BATCHES_PER_PHASE", 3)
    seen: list[tuple[str, int, datetime]] = []
    monkeypatch.setattr(
        application,
        "SQLAlchemyRetentionRepository",
        _retention_repository(
            general=[_general_counts(jobs=2) for _ in range(5)],
            archived=[0],
            seen=seen,
        ),
    )
    factory = _RetentionSessionFactory()

    with caplog.at_level(logging.INFO, logger="homestay_bot.application"):
        await application._run_retention_round(
            cast(Any, factory),
            now=datetime(2026, 9, 21, tzinfo=UTC),
        )

    assert [phase for phase, _, _ in seen] == ["general"] * 3 + ["archived"]
    summary = _retention_summary(caplog)
    assert "jobs=6" in summary
    assert "possibly_incomplete=general" in summary
    assert "failed_phases=none" in summary


@pytest.mark.asyncio
async def test_retention_round_fixes_one_now_across_midnight(monkeypatch) -> None:
    """一轮只取一次当前时间：批次跨过午夜也沿用同一组保留期边界。"""
    ticks = iter(
        datetime(2026, 9, 21, 23, 59, 59, tzinfo=UTC) + timedelta(seconds=offset)
        for offset in range(100)
    )

    class TickingDatetime(datetime):
        """每次取当前时间都前进一秒，暴露任何逐批重取 now 的实现。"""

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            """返回下一个时刻。"""
            return next(ticks)

    monkeypatch.setattr(application, "datetime", TickingDatetime)
    seen: list[tuple[str, int, datetime]] = []
    monkeypatch.setattr(
        application,
        "SQLAlchemyRetentionRepository",
        _retention_repository(
            general=[_general_counts(jobs=2), _general_counts(jobs=2), _general_counts()],
            archived=[2, 0],
            seen=seen,
        ),
    )

    await application._run_retention_round(cast(Any, _RetentionSessionFactory()))

    assert len(seen) == 5
    assert {value for _, _, value in seen} == {
        datetime(2026, 9, 21, 23, 59, 59, tzinfo=UTC)
    }


@pytest.mark.asyncio
async def test_retention_cancellation_propagates_without_commit(monkeypatch) -> None:
    """停机取消必须立即向外传播，不能被当作普通失败吞掉后继续下一阶段。"""
    seen: list[tuple[str, int, datetime]] = []
    monkeypatch.setattr(
        application,
        "SQLAlchemyRetentionRepository",
        _retention_repository(
            general=[asyncio.CancelledError()],
            archived=[0],
            seen=seen,
        ),
    )
    factory = _RetentionSessionFactory()

    with pytest.raises(asyncio.CancelledError):
        await application._run_retention_round(
            cast(Any, factory),
            now=datetime(2026, 9, 21, tzinfo=UTC),
        )

    assert factory.log == [("rollback", 0)]
    assert [phase for phase, _, _ in seen] == ["general"]


@pytest.mark.asyncio
async def test_retention_loop_runs_a_round_then_waits_one_day(monkeypatch) -> None:
    """启动后立即清理一轮，之后按一天间隔调度。"""
    calls: list[object] = []

    async def record_round(factory) -> None:
        """记录一轮清理。"""
        calls.append(("round", factory))

    async def stop_after_cycle(delay: float) -> None:
        """观察到一天调度间隔后终止无限循环。"""
        calls.append(("sleep", delay))
        raise StopRetentionLoop

    monkeypatch.setattr(application, "_run_retention_round", record_round)
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_cycle)
    factory = object()

    with pytest.raises(StopRetentionLoop):
        await application._run_retention_loop(cast(Any, factory))

    assert calls == [("round", factory), ("sleep", 86_400)]


@pytest.mark.asyncio
async def test_complaint_delivery_callback_ignores_non_complaint_sources(monkeypatch) -> None:
    """普通客人回复不得误更新客诉投递状态。"""
    calls: list[object] = []

    class RepositoryStub:
        """记录客诉状态仓储是否被调用。"""

        def __init__(self, session) -> None:
            """保留注入会话。"""
            calls.append(session)

    monkeypatch.setattr(application, "SQLAlchemyComplaintRepository", RepositoryStub)

    await application._record_complaint_delivery(
        object(),
        "guest-message-1",
        delivered=True,
    )

    assert calls == []


@pytest.mark.asyncio
async def test_complaint_delivery_callback_updates_real_result(monkeypatch) -> None:
    """客诉出站任务成功和失败都应通过来源编号回写状态。"""
    calls: list[tuple[str, int, str | None]] = []

    class RepositoryStub:
        """捕获客诉实际投递状态更新。"""

        def __init__(self, session) -> None:
            """接受当前 worker 事务。"""

        async def mark_delivery_sent(
            self, review_id: int, *, sent_at, external_message_id: str, outbox_id=None
        ) -> None:
            """记录成功投递。"""
            calls.append(("sent", review_id, external_message_id))

        async def mark_delivery_failed(
            self, review_id: int, *, error_code: str, outbox_id=None
        ) -> None:
            """记录失败投递。"""
            calls.append(("failed", review_id, error_code))

    monkeypatch.setattr(application, "SQLAlchemyComplaintRepository", RepositoryStub)

    await application._record_complaint_delivery(
        object(),
        "complaint:17",
        delivered=False,
        error_code="WeComApiError",
    )
    await application._record_complaint_delivery(
        object(),
        "complaint:17",
        delivered=True,
        external_message_id="wecom-17",
    )
    await application._record_complaint_delivery(
        object(),
        "complaint:17:retry-2",
        delivered=False,
        error_code="RetryableDeliveryError",
    )

    assert calls == [
        ("failed", 17, "WeComApiError"),
        ("sent", 17, "wecom-17"),
        ("failed", 17, "RetryableDeliveryError"),
    ]


def test_committed_hostex_job_only_updates_webhook_heartbeat() -> None:
    """一笔成功回调不能把过期的全店数据或停止的轮询标成最新。"""
    old = datetime(2026, 7, 30, 8, tzinfo=UTC)
    app = SimpleNamespace(state=SimpleNamespace(
        hostex_sync_last_success=old, hostex_data_last_success=old,
        lifecycle_scheduler_last_success=old,
    ))
    completed_at = datetime(2026, 7, 31, 8, tzinfo=UTC)

    application._record_committed_job_heartbeat(
        app,
        SimpleNamespace(job_type="hostex_event"),
        now_provider=lambda: completed_at,
    )

    assert app.state.hostex_webhook_last_success == completed_at
    assert app.state.hostex_sync_last_success == old
    assert app.state.hostex_data_last_success == old
    assert app.state.lifecycle_scheduler_last_success == old


@pytest.mark.asyncio
async def test_context_maintenance_processes_customers_hourly(monkeypatch) -> None:
    """应用应每小时维护有消息的客户摘要并提交成功结果。"""
    session = SimpleNamespace(committed=False)
    maintained: list[tuple[int, datetime]] = []

    async def commit() -> None:
        """记录维护事务已提交。"""
        session.committed = True

    session.commit = commit

    class SessionContext:
        """返回固定维护会话。"""

        async def __aenter__(self):
            """进入维护会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出维护会话。"""

    class RepositoryStub:
        """返回一个需要维护的正式客户。"""

        def __init__(self, selected_session) -> None:
            """验证仓储绑定维护会话。"""
            assert selected_session is session

        async def list_customer_ids_with_messages(self):
            """返回固定客户主键。"""
            return [7]

    class ServiceStub:
        """记录上下文维护调用。"""

        def __init__(self, repository, summarizer, *, before_external=None) -> None:
            """验证依赖已经装配。"""
            assert isinstance(repository, RepositoryStub)
            assert summarizer == "summarizer"
            assert before_external == session.commit

        async def maintain_customer(self, customer_id: int, now: datetime) -> None:
            """记录客户与统一维护时间。"""
            maintained.append((customer_id, now))

    async def stop_after_cycle(delay: float) -> None:
        """验证一小时间隔并结束无限循环。"""
        assert delay == 3600
        raise StopContextMaintenance

    now = datetime(2026, 7, 31, 8, tzinfo=UTC)
    completed_at = datetime(2026, 7, 31, 8, 5, tzinfo=UTC)
    heartbeats: list[datetime] = []
    monkeypatch.setattr(application, "SQLAlchemyContextRepository", RepositoryStub)
    monkeypatch.setattr(application, "ContextRetentionService", ServiceStub)
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopContextMaintenance):
        await application._run_context_maintenance_loop(
            factory=cast(Any, lambda: SessionContext()),
            summarizer="summarizer",
            now_provider=lambda: now,
            heartbeat_now=lambda: completed_at,
            heartbeat=heartbeats.append,
        )

    assert maintained == [(7, now)]
    assert session.committed is True
    assert heartbeats == [completed_at]


@pytest.mark.asyncio
async def test_context_maintenance_isolates_customer_failures(monkeypatch) -> None:
    """单个客户摘要失败不得阻断后续客户或成功心跳。"""
    sessions: list[SimpleNamespace] = []
    maintained: list[int] = []
    commits: list[int] = []

    class SessionContext:
        """为发现和每个客户维护返回独立会话。"""

        async def __aenter__(self):
            """创建可记录提交的独立会话。"""
            session = SimpleNamespace(index=len(sessions))

            async def commit() -> None:
                """记录当前客户会话提交。"""
                commits.append(session.index)

            session.commit = commit
            sessions.append(session)
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """关闭本轮维护会话。"""

    class RepositoryStub:
        """首个会话返回两个需要维护的客户。"""

        def __init__(self, session) -> None:
            """绑定当前会话。"""
            self.session = session

        async def list_customer_ids_with_messages(self):
            """返回两个客户。"""
            return [1, 2]

    class ServiceStub:
        """让第一个客户失败，验证第二个客户仍继续。"""

        def __init__(self, repository, summarizer, *, before_external=None) -> None:
            """接受每客户独立仓储，并验证事务边界来自当前会话。"""
            assert before_external == repository.session.commit

        async def maintain_customer(self, customer_id: int, now: datetime) -> None:
            """记录客户并对第一个客户模拟模型失败。"""
            maintained.append(customer_id)
            if customer_id == 1:
                raise RuntimeError("summary failed")

    async def stop_after_cycle(delay: float) -> None:
        """验证周期仍按一小时运行。"""
        assert delay == 3600
        raise StopContextMaintenance

    monkeypatch.setattr(application, "SQLAlchemyContextRepository", RepositoryStub)
    monkeypatch.setattr(application, "ContextRetentionService", ServiceStub)
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_cycle)
    heartbeats: list[datetime] = []

    with pytest.raises(StopContextMaintenance):
        await application._run_context_maintenance_loop(
            factory=cast(Any, lambda: SessionContext()),
            summarizer="summarizer",
            now_provider=lambda: datetime(2026, 7, 31, 8, tzinfo=UTC),
            heartbeat_now=lambda: datetime(2026, 7, 31, 8, 5, tzinfo=UTC),
            heartbeat=heartbeats.append,
        )

    assert maintained == [1, 2]
    assert commits == [2]
    assert heartbeats == [datetime(2026, 7, 31, 8, 5, tzinfo=UTC)]


@pytest.mark.asyncio
async def test_hostex_reconcile_updates_sync_and_lifecycle_heartbeats(
    monkeypatch,
) -> None:
    """成功对账后应同时证明订单同步和提醒调度仍在运行。"""
    now = datetime(2026, 7, 31, 8, tzinfo=UTC)
    session = SimpleNamespace(committed=False)
    sync_heartbeats: list[datetime] = []
    lifecycle_heartbeats: list[datetime] = []

    async def commit() -> None:
        """记录对账事务提交。"""
        session.committed = True

    session.commit = commit

    class SessionContext:
        """返回固定对账会话。"""

        async def __aenter__(self):
            """进入对账会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出对账会话。"""

    class SyncServiceStub:
        """记录对账窗口并验证生命周期服务已注入。"""

        def __init__(
            self,
            hostex,
            operations,
            *,
            lifecycle=None,
            task_lifecycle=None,
        ) -> None:
            """验证运行时装配了提醒调度与任务治理服务。"""
            assert hostex == "hostex"
            assert lifecycle == "lifecycle"
            assert isinstance(task_lifecycle, application.TaskLifecycleService)

        async def reconcile(self, start_date, end_date) -> int:
            """验证一期十五天补漏窗口。"""
            assert start_date == date(2026, 7, 30)
            assert end_date == date(2026, 8, 15)
            return 1

    async def stop_after_cycle(delay: float) -> None:
        """完成首轮对账后结束无限循环。"""
        assert delay == 900
        raise StopHostexReconcile

    monkeypatch.setattr(application, "HostexSyncService", SyncServiceStub)
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopHostexReconcile):
        await application._run_hostex_reconcile_loop(
            factory=cast(Any, lambda: SessionContext()),
            hostex=cast(Any, "hostex"),
            interval_seconds=900,
            today_provider=lambda: date(2026, 7, 31),
            lifecycle_factory=lambda selected: (
                "lifecycle" if selected is session else "wrong"
            ),
            heartbeat_now=lambda: now,
            sync_heartbeat=sync_heartbeats.append,
            lifecycle_heartbeat=lifecycle_heartbeats.append,
        )

    assert session.committed is True
    assert sync_heartbeats == [now]
    assert lifecycle_heartbeats == [now]


@pytest.mark.asyncio
async def test_task_lifecycle_loop_commits_result_and_heartbeat(monkeypatch) -> None:
    """任务生命周期循环应按小时提交有限扫描并记录心跳。"""
    session = SimpleNamespace(committed=False)
    observed_at = datetime(2026, 8, 29, 8, tzinfo=UTC)
    heartbeats: list[datetime] = []
    results: list[object] = []

    async def commit() -> None:
        """记录生命周期事务已提交。"""
        session.committed = True

    session.commit = commit

    class SessionContext:
        """提供固定生命周期会话。"""

        async def __aenter__(self):
            """进入测试会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class RepositoryStub:
        """验证生命周期仓储绑定当前事务。"""

        def __init__(self, selected_session) -> None:
            """保存仓储会话。"""
            assert selected_session is session

    class ServiceStub:
        """返回固定有限扫描结果。"""

        def __init__(self, repository, **kwargs) -> None:
            """验证使用统一运营仓储。"""
            assert isinstance(repository, RepositoryStub)

        async def sweep(self, *, now: datetime, limit: int):
            """验证巡检时间和批次边界。"""
            assert now == observed_at
            assert limit == 100
            return application.TaskLifecycleSweepResult(3, 2, 1)

    async def stop_after_cycle(delay: float) -> None:
        """验证每小时兜底周期后结束循环。"""
        assert delay == 3600
        raise StopTaskLifecycle

    monkeypatch.setattr(application, "SQLAlchemyOperationsRepository", RepositoryStub)
    monkeypatch.setattr(application, "TaskLifecycleService", ServiceStub)
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopTaskLifecycle):
        await application._run_task_lifecycle_loop(
            cast(Any, lambda: SessionContext()),
            now_provider=lambda: observed_at,
            heartbeat=heartbeats.append,
            result_recorder=results.append,
        )

    assert session.committed is True
    assert heartbeats == [observed_at]
    assert results == [application.TaskLifecycleSweepResult(3, 2, 1)]


@pytest.mark.asyncio
async def test_faq_candidate_catalog_uses_short_session_and_commits_reopen(
    monkeypatch,
) -> None:
    """模型候选目录应使用独立短会话，并提交关闭期满的重开状态。"""
    session = SimpleNamespace(committed=False)

    async def commit() -> None:
        """记录短会话提交。"""
        session.committed = True

    session.commit = commit

    class SessionContext:
        """返回固定短会话。"""

        async def __aenter__(self):
            """进入测试会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class RepositoryStub:
        """返回一个最小候选目录。"""

        def __init__(self, selected_session) -> None:
            """验证仓储绑定独立会话。"""
            assert selected_session is session

        async def list_context(self, *, now: datetime):
            """返回固定候选。"""
            return [SimpleNamespace(id=7, canonical_question="能否寄存行李？")]

    monkeypatch.setattr(
        application,
        "SQLAlchemyFaqCandidateRepository",
        RepositoryStub,
    )
    adapter = application.SessionFaqCandidateRepository(
        cast(Any, lambda: SessionContext())
    )

    result = await adapter.list_context(
        now=datetime(2026, 7, 30, tzinfo=UTC)
    )

    assert result[0].id == 7
    assert session.committed is True


@pytest.mark.asyncio
async def test_session_knowledge_admin_service_delegates_candidate_actions(
    monkeypatch,
) -> None:
    """短会话管理服务应完整转发候选查看、转知识和关闭操作。"""
    session = object()
    calls: list[tuple[str, tuple, dict]] = []

    class SessionContext:
        """返回固定管理会话。"""

        async def __aenter__(self):
            """进入测试会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class AdminServiceStub:
        """记录候选管理调用。"""

        def __init__(self, selected_session) -> None:
            """验证服务绑定当前短会话。"""
            assert selected_session is session

        async def list_candidates(self, *, offset: int, limit: int):
            """返回固定候选。"""
            calls.append(("list", (), {"offset": offset, "limit": limit}))
            return ["candidate"]

        async def convert_candidate(
            self,
            candidate_id: int,
            employee_id: int,
            **fields,
        ):
            """记录转知识参数。"""
            calls.append(
                ("convert", (candidate_id, employee_id), fields)
            )
            return "knowledge"

        async def snooze_candidate(
            self,
            candidate_id: int,
            employee_id: int,
        ) -> None:
            """记录关闭参数。"""
            calls.append(("snooze", (candidate_id, employee_id), {}))

    monkeypatch.setattr(
        application,
        "KnowledgeAdminService",
        AdminServiceStub,
    )
    service = application.SessionKnowledgeAdminService(
        cast(Any, lambda: SessionContext())
    )

    assert await service.list_candidates(offset=0, limit=51) == ["candidate"]
    assert (
        await service.convert_candidate(
            7,
            11,
            category="停车",
        )
        == "knowledge"
    )
    await service.snooze_candidate(7, 11)

    assert calls == [
        ("list", (), {"offset": 0, "limit": 51}),
        ("convert", (7, 11), {"category": "停车"}),
        ("snooze", (7, 11), {}),
    ]


def test_worker_handlers_register_faq_draft_factory() -> None:
    """worker 装配应为当前事务注册 FAQ 草稿处理器。"""
    session = object()

    async def faq_handler(payload: dict[str, Any]) -> None:
        """提供固定测试处理器。"""

    def factory(selected_session):
        """验证处理器绑定当前 worker 会话。"""
        assert selected_session is session
        return faq_handler

    handlers: dict[str, Any] = {"wecom_sync": object()}

    application._register_faq_draft_handler(
        handlers,
        cast(Any, session),
        cast(Any, factory),
    )

    assert handlers["faq_draft_generate"] is faq_handler


@pytest.mark.asyncio
async def test_complaint_page_session_adapter_forwards_message_cursor(
    monkeypatch,
) -> None:
    """客诉页面适配器必须把历史消息游标传到真实页面服务。"""
    session = object()
    calls: list[tuple[int, int | None]] = []

    class SessionContext:
        """提供不访问数据库的短会话。"""

        async def __aenter__(self):
            """返回固定会话标记。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class ComplaintServiceStub:
        """记录应用适配层传入的历史消息游标。"""

        def __init__(self, selected_session, outbox) -> None:
            """验证服务绑定固定短会话。"""
            assert selected_session is session

        async def get_detail(self, review_id: int, *, before_message_id=None):
            """记录详情编号和游标。"""
            calls.append((review_id, before_message_id))
            return {"review_id": review_id}

    monkeypatch.setattr(application, "ComplaintAdminService", ComplaintServiceStub)
    service = application.SessionComplaintAdminService(
        cast(Any, lambda: SessionContext())
    )

    result = await service.get_detail(7, before_message_id=301)

    assert result == {"review_id": 7}
    assert calls == [(7, 301)]


def test_worker_handlers_register_lifecycle_factory() -> None:
    """worker 装配应为当前事务注册生命周期发送处理器。"""
    session = object()

    async def lifecycle_handler(payload: dict[str, Any]) -> None:
        """提供固定测试处理器。"""

    def factory(selected_session):
        """验证处理器绑定当前 worker 会话。"""
        assert selected_session is session
        return lifecycle_handler

    handlers: dict[str, Any] = {"wecom_sync": object()}

    application._register_lifecycle_handler(
        handlers,
        cast(Any, session),
        cast(Any, factory),
    )

    assert handlers["lifecycle_send"] is lifecycle_handler


@pytest.mark.asyncio
async def test_faq_maintenance_runs_without_new_guest_question(monkeypatch) -> None:
    """应用后台应周期清理 FAQ 明细，不依赖客人再次触发统计服务。"""
    session = SimpleNamespace(committed=False)
    maintained_at: list[datetime] = []

    async def commit() -> None:
        """记录维护事务提交。"""
        session.committed = True

    session.commit = commit

    class SessionContext:
        """返回固定维护会话。"""

        async def __aenter__(self):
            """进入维护会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出维护会话。"""

    class RepositoryStub:
        """记录应用调用的周期维护时间。"""

        def __init__(self, selected_session) -> None:
            """验证仓储绑定维护会话。"""
            assert selected_session is session

        async def maintain(self, *, now: datetime) -> tuple[int, int]:
            """记录维护并返回清理数量。"""
            maintained_at.append(now)
            return 2, 1

    async def stop_after_first_cycle(delay: float) -> None:
        """验证维护间隔后结束无限循环。"""
        assert delay == 3600
        raise StopFaqMaintenance

    now = datetime(2026, 7, 30, 8, tzinfo=UTC)
    monkeypatch.setattr(
        application,
        "SQLAlchemyFaqCandidateRepository",
        RepositoryStub,
    )
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_first_cycle)

    with pytest.raises(StopFaqMaintenance):
        await application._run_faq_maintenance_loop(
            factory=cast(Any, lambda: SessionContext()),
            now_provider=lambda: now,
        )

    assert maintained_at == [now]
    assert session.committed is True


@pytest.mark.asyncio
async def test_worker_loop_survives_transient_sqlite_lock(monkeypatch) -> None:
    """SQLite 短暂锁冲突不应永久终止消息发送 worker。"""

    class LockedSessionContext:
        """模拟进入数据库会话时遇到一次 SQLite 写锁。"""

        async def __aenter__(self):
            """抛出与真实运行日志一致的锁异常。"""
            raise OperationalError(
                "UPDATE jobs",
                {},
                sqlite3.OperationalError("database is locked"),
            )

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """上下文进入失败时无需额外清理。"""

    def locked_factory():
        """每次创建会话都返回锁冲突上下文。"""
        return LockedSessionContext()

    async def stop_after_retry(delay: float) -> None:
        """观察到短暂等待即终止无限循环测试。"""
        assert delay == 1
        raise StopWorkerRetry

    monkeypatch.setattr(application.asyncio, "sleep", stop_after_retry)

    with pytest.raises(StopWorkerRetry):
        await application._run_worker_loop(
            SimpleNamespace(state=SimpleNamespace()),
            factory=cast(Any, locked_factory),
            handler=cast(Any, object()),
            wecom=cast(Any, object()),
        )


@pytest.mark.asyncio
async def test_worker_loop_survives_non_lock_database_failure(monkeypatch) -> None:
    """数据库提交类故障不得永久终止后台 worker。"""

    class FailedSessionContext:
        """模拟数据库连接在 worker 周期开始时中断。"""

        async def __aenter__(self):
            """抛出非连接型数据库完整性错误。"""
            raise IntegrityError(
                "COMMIT",
                {},
                sqlite3.IntegrityError("constraint failed"),
            )

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """上下文进入失败时无需额外清理。"""

    async def stop_after_retry(delay: float) -> None:
        """观察到有限退避即终止无限循环测试。"""
        assert delay == 1
        raise StopWorkerRetry

    monkeypatch.setattr(application.asyncio, "sleep", stop_after_retry)

    with pytest.raises(StopWorkerRetry):
        await application._run_worker_loop(
            SimpleNamespace(state=SimpleNamespace()),
            factory=cast(Any, lambda: FailedSessionContext()),
            handler=cast(Any, object()),
            wecom=cast(Any, object()),
        )


@pytest.mark.asyncio
async def test_failed_attachment_transaction_removes_private_file(
    monkeypatch,
    tmp_path,
) -> None:
    """附件数据库写入失败时不得遗留可被误用的孤儿文件。"""
    task = SimpleNamespace(
        id=7,
        assigned_employee_id=2,
        status=BusinessTaskStatus.IN_PROGRESS,
    )

    class SessionContext:
        """提供不实际访问数据库的短会话。"""

        async def __aenter__(self):
            """返回测试会话标记。"""
            return SimpleNamespace()

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class RepositoryStub:
        """授权任务后模拟附件引用写入失败。"""

        def __init__(self, session) -> None:
            """接受应用注入的测试会话。"""

        async def get_task(self, task_id: int):
            """返回分派给当前员工的任务。"""
            assert task_id == task.id
            return task

        async def add_task_attachment(self, **fields):
            """模拟数据库约束或连接异常。"""
            raise RuntimeError("database write failed")

    monkeypatch.setattr(
        application,
        "SQLAlchemyOperationsRepository",
        RepositoryStub,
    )
    storage = PrivateFileStorage(tmp_path)
    service = application.SessionTaskPageService(
        cast(Any, lambda: SessionContext()),
        storage,
        1024,
    )
    employee = SimpleNamespace(
        id=2,
        role=EmployeeRole.STAFF,
        is_active=True,
    )
    png = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        b"\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00"
        b"\x90wS\xde"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    with pytest.raises(RuntimeError, match="database write failed"):
        await service.upload_photo(
            task.id,
            cast(Any, employee),
            BytesIO(png),
            "image/png",
        )

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_failed_credential_transaction_removes_private_qr(
    monkeypatch,
    tmp_path,
) -> None:
    """凭证落库失败时必须删除刚保存的私有二维码。"""

    class SessionContext:
        """提供不实际访问数据库的凭证短会话。"""

        async def __aenter__(self):
            """返回测试会话标记。"""
            return SimpleNamespace()

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class PropertyServiceStub:
        """通过权限校验后模拟凭证数据库写入失败。"""

        def __init__(self, session, cipher) -> None:
            """接受应用注入依赖。"""

        @staticmethod
        def require_admin(employee) -> None:
            """确认测试员工是管理员。"""
            assert employee.role is EmployeeRole.ADMIN

        async def replace_credentials(self, *args, **kwargs):
            """模拟凭证版本写入失败。"""
            raise RuntimeError("credential write failed")

    monkeypatch.setattr(
        application,
        "PropertyAdminService",
        PropertyServiceStub,
    )
    storage = PrivateFileStorage(tmp_path)
    cipher = application.SensitiveDataCipher(
        Fernet.generate_key().decode("ascii")
    )
    service = application.SessionPropertyAdminService(
        cast(Any, lambda: SessionContext()),
        cipher,
        storage,
        1024,
    )
    employee = SimpleNamespace(
        id=1,
        role=EmployeeRole.ADMIN,
        is_active=True,
    )
    png = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        b"\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00"
        b"\x90wS\xde"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    with pytest.raises(RuntimeError, match="credential write failed"):
        await service.replace_credentials(
            101,
            cast(Any, employee),
            "839201",
            "入住指南",
            BytesIO(png),
            "image/png",
        )

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_runtime_task_failure_is_logged_with_traceback(caplog) -> None:
    """常驻后台task意外结束必须留下可定位的错误日志。

    task 由 background_tasks 强引用，异常永远不会被 retrieve，asyncio 的
    "Task exception was never retrieved" 也不会触发；没有主动记录时，运维只能
    看到 /health 转 degraded 而拿不到任何原因。
    """

    async def failing_loop() -> None:
        """模拟常驻循环遇到未预料异常后退出。"""
        raise RuntimeError("运行客户端注册表已关闭")

    with caplog.at_level(logging.ERROR, logger="homestay_bot.application"):
        task = application._create_runtime_task(failing_loop())
        with contextlib.suppress(RuntimeError):
            await task

    records = [item for item in caplog.records if item.levelno >= logging.ERROR]
    assert records, "后台task异常结束必须记录 ERROR 日志"
    # 脱敏过滤器会把 exc_info 渲染进 exc_text 再清空，两种形态都必须能定位。
    rendered = "\n".join(
        logging.Formatter("%(message)s").format(item) for item in records
    )
    assert "RuntimeError" in rendered
    assert "failing_loop" in rendered


@pytest.mark.asyncio
async def test_runtime_task_cancellation_is_not_reported_as_failure(caplog) -> None:
    """正常关停取消不得污染错误日志，否则告警会失去意义。"""

    async def cancellable_loop() -> None:
        """模拟关停期间被取消的常驻循环。"""
        await asyncio.sleep(3600)

    with caplog.at_level(logging.WARNING, logger="homestay_bot.application"):
        task = application._create_runtime_task(cancellable_loop())
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_runtime_task_normal_completion_is_not_reported(caplog) -> None:
    """正常结束的后台task不得记录异常。"""

    async def finishing_loop() -> None:
        """模拟一次性后台任务正常结束。"""
        return None

    with caplog.at_level(logging.WARNING, logger="homestay_bot.application"):
        await application._create_runtime_task(finishing_loop())

    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


def test_session_facades_implement_every_route_port_method() -> None:
    """路由从 app.state 取到的会话门面必须实现 Port 声明的全部方法。

    路由通过 app.state 获取服务，静态类型在该处是松的，因此「Port 与内层
    服务都加了方法、生产门面漏加」不会被 mypy 发现，只会在真实请求时抛
    AttributeError 并被错误处理压成状态码。v1.5.0 的批量归档就是这样上线的：
    TaskPageService 和 TaskPageServicePort 都有 archive_filtered，
    SessionTaskPageService 没有。这里逐个方法名比对，堵住整类问题而非三个方法。
    """
    from homestay_bot import application
    from homestay_bot.routes import approvals as approvals_routes
    from homestay_bot.routes import customers as customers_routes
    from homestay_bot.routes import properties as properties_routes
    from homestay_bot.routes import tasks as tasks_routes

    pairs = [
        (tasks_routes.TaskPageServicePort, application.SessionTaskPageService),
        (
            approvals_routes.ApprovalPageServicePort,
            application.SessionApprovalPageService,
        ),
        (
            properties_routes.PropertyAdminServicePort,
            application.SessionPropertyAdminService,
        ),
        (
            customers_routes.CustomerAdminServicePort,
            application.SessionCustomerAdminService,
        ),
    ]

    missing: dict[str, list[str]] = {}
    for port, facade in pairs:
        required = {
            name
            for name in vars(port)
            if not name.startswith("_") and callable(vars(port)[name])
        }
        absent = sorted(name for name in required if not hasattr(facade, name))
        if absent:
            missing[facade.__name__] = absent

    assert missing == {}, f"会话门面缺少 Port 声明的方法：{missing}"


def test_every_app_state_service_read_by_routes_is_actually_assigned() -> None:
    """路由从 app.state 读取的每个服务都必须在装配处真正赋值。

    路由用 getattr(request.app.state, "x", None) 或 request.app.state.x 取服务，
    静态类型在该处是松的，装配缺失不会被 mypy 或桩化的集成测试发现，只会在真实
    请求时返回 503 或抛 AttributeError。房态直改就是这样上线的：路由、服务和
    模板都齐了，唯独没人给 app.state.room_readiness_service 赋值，功能从未可用。
    """
    import re
    from pathlib import Path

    root = Path(application.__file__).resolve().parent
    assigned = set(
        re.findall(
            r"app\.state\.([a-z_][a-z0-9_]*)\s*=",
            (root / "application.py").read_text(encoding="utf-8"),
        )
    )

    missing: dict[str, list[str]] = {}
    for route_file in sorted((root / "routes").glob("*.py")):
        source = route_file.read_text(encoding="utf-8")
        read = set(
            re.findall(r'getattr\(\s*request\.app\.state,\s*"([a-z_][a-z0-9_]*)"', source)
        ) | set(re.findall(r"request\.app\.state\.([a-z_][a-z0-9_]*)", source))
        # 这些不在装配处静态赋值：started_at 由启动钩子写入；两个 clock 是测试
        # 注入缝，读取处均有 callable 判断并回落到真实 UTC 时钟，缺失是预期状态。
        read -= {"started_at", "admin_dashboard_clock", "admin_auth_clock"}
        if absent := sorted(name for name in read if name not in assigned):
            missing[route_file.name] = absent

    assert missing == {}, f"路由读取了未装配的 app.state 服务：{missing}"


def test_real_app_registers_business_refusal_handler() -> None:
    """真实应用必须注册业务拒绝处理器。

    处理器只在 main.py 上注册，而集成测试各自建裸应用；漏注册时业务拒绝会直接
    冒泡成 500，且这在桩化测试里发现不了。本轮已经因为「装配那一层缺失」返工
    过三次，这里把它锁住。
    """
    from homestay_bot.domain.errors import OperationRefused
    from homestay_bot.main import app

    assert OperationRefused in app.exception_handlers


@pytest.mark.asyncio
async def test_queued_guest_reply_is_checked_for_staleness_before_it_goes_out() -> None:
    """排队中的客人回复在真正出站前必须再判一次是否已被取代。

    生成阶段的过时判定管不到排队期间：入队时有效的回复，可能在真正出站前已经
    被新的客人消息或人工回复取代，发出去就会打断人工、或回答一个已经不成立的
    问题。这条只覆盖已经入库的活动——外部请求一旦发起无法撤回，不承诺消除全部
    并发时间窗。
    """
    from homestay_bot.application import _guest_reply_is_stale

    class RepositoryStub:
        """按预设结果回答会话查找与过时判定。"""

        def __init__(self, conversation_id, stale):
            self.conversation_id = conversation_id
            self.stale = stale
            self.calls = []

        async def find_conversation_id(self, open_kfid, external_userid):
            self.calls.append((open_kfid, external_userid))
            return self.conversation_id

        async def source_cleared(self, external_message_id):
            return False

        async def has_newer_conversation_activity(self, conversation_id, boundary):
            return self.stale

    class NativeSessionStub:
        """原生人工会话是否进行中。"""

        def __init__(self, active):
            self.active = active

        async def native_session_active(self, conversation_id):
            return self.active

    payload = {
        "open_kfid": "wk-1",
        "external_userid": "wm-1",
        "source_guest_message_id": "guest-1",
    }

    with patch(
        "homestay_bot.application.SQLAlchemyOperationsRepository",
        return_value=NativeSessionStub(False),
    ), patch(
        "homestay_bot.application.SQLAlchemyMessageRepository",
        return_value=RepositoryStub(7, True),
    ):
        assert await _guest_reply_is_stale(object(), payload) is True

    # 管家已接入原生人工会话：平台会拒绝机器人消息，连紧急提示这类豁免回复也跳过。
    with patch(
        "homestay_bot.application.SQLAlchemyOperationsRepository",
        return_value=NativeSessionStub(True),
    ), patch(
        "homestay_bot.application.SQLAlchemyMessageRepository",
        return_value=RepositoryStub(7, False),
    ):
        assert await _guest_reply_is_stale(object(), {**payload, "stale_exempt": True}) is True

    with patch(
        "homestay_bot.application.SQLAlchemyOperationsRepository",
        return_value=NativeSessionStub(False),
    ), patch(
        "homestay_bot.application.SQLAlchemyMessageRepository",
        return_value=RepositoryStub(7, False),
    ):
        assert await _guest_reply_is_stale(object(), payload) is False

    # 没有来源客人消息的出站不参与判定：重试、客诉投递和员工通知各有自己的边界。
    with patch(
        "homestay_bot.application.SQLAlchemyMessageRepository",
        return_value=RepositoryStub(7, True),
    ):
        assert await _guest_reply_is_stale(object(), {"open_kfid": "wk-1"}) is False


def test_only_a_real_webhook_event_refreshes_the_webhook_heartbeat() -> None:
    """Webhook 心跳只能由真实 Webhook 事件任务刷新，且启动时必须是空的。

    用启动时间初始化，或者让对账轮询顺手刷新它，都会让「回调从没接通」永远看不
    出来——生产实测 `hostex_webhook_events` 表 0 行，而健康检查一直报 ok。
    """
    from homestay_bot.application import _record_committed_job_heartbeat

    app = SimpleNamespace(state=SimpleNamespace())
    app.state.hostex_webhook_last_success = None
    app.state.hostex_sync_last_success = None
    app.state.hostex_data_last_success = None
    app.state.lifecycle_scheduler_last_success = None
    moment = datetime(2026, 9, 8, 12, tzinfo=UTC)

    # 别的任务类型提交，绝不能顺手把 Webhook 说成通了。
    _record_committed_job_heartbeat(
        app,
        SimpleNamespace(job_type="credential_send_part"),
        now_provider=lambda: moment,
    )
    assert app.state.hostex_webhook_last_success is None

    _record_committed_job_heartbeat(
        app,
        SimpleNamespace(job_type="hostex_event"),
        now_provider=lambda: moment,
    )
    assert app.state.hostex_webhook_last_success == moment


class StopEmbeddingLoop(RuntimeError):
    """表示测试已观察到一轮知识向量补齐。"""


class _RegistryStub:
    """按固定 bundle 模拟运行客户端注册表。"""

    def __init__(self, bundle: Any) -> None:
        """保存要交出的 bundle。"""
        self.bundle = bundle

    @contextlib.asynccontextmanager
    async def acquire(self):
        """交出 bundle。"""
        yield self.bundle


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_embedding_loop_only_syncs_when_semantic_retrieval_is_on(
    monkeypatch,
    enabled: bool,
) -> None:
    """语义检索关闭时这一轮什么都不做；开启时用当前配置版本的客户端补齐。"""
    calls: list[tuple[object, str]] = []

    class SyncStub:
        """记录补齐调用。"""

        def __init__(self, entries, store, embedder, model) -> None:
            """记录装配参数。"""
            calls.append((embedder, model))

        async def sync_once(self):
            """返回空报告。"""
            return SimpleNamespace(pending=0, embedded=0, saved=0)

    async def stop(delay: float) -> None:
        """观察到一小时间隔后结束循环。"""
        assert delay == 3600
        raise StopEmbeddingLoop

    embedder = object()
    bundle = SimpleNamespace(
        knowledge_embedder=embedder if enabled else None,
        embedding_model="BAAI/bge-m3" if enabled else None,
    )
    monkeypatch.setattr(application, "KnowledgeEmbeddingSync", SyncStub)
    monkeypatch.setattr(application.asyncio, "sleep", stop)

    with pytest.raises(StopEmbeddingLoop):
        await application._run_knowledge_embedding_loop(
            factory=cast(Any, object()),
            registry=cast(Any, _RegistryStub(bundle)),
        )

    assert calls == ([(embedder, "BAAI/bge-m3")] if enabled else [])


@pytest.mark.asyncio
async def test_embedding_loop_failure_is_logged_by_type_and_retried(monkeypatch, caplog) -> None:
    """补齐出错只记异常类型，循环照常进入下一小时，不带出正文。"""

    class FailingSync:
        """补齐时抛出带敏感正文的异常。"""

        def __init__(self, *args) -> None:
            """忽略装配参数。"""

        async def sync_once(self):
            """模拟服务商报错。"""
            raise RuntimeError("provider said 13812345678")

    async def stop(delay: float) -> None:
        """第一次等待时结束循环。"""
        raise StopEmbeddingLoop

    bundle = SimpleNamespace(knowledge_embedder=object(), embedding_model="BAAI/bge-m3")
    monkeypatch.setattr(application, "KnowledgeEmbeddingSync", FailingSync)
    monkeypatch.setattr(application.asyncio, "sleep", stop)

    with (
        caplog.at_level(logging.WARNING, logger="homestay_bot.application"),
        pytest.raises(StopEmbeddingLoop),
    ):
        await application._run_knowledge_embedding_loop(
            factory=cast(Any, object()),
            registry=cast(Any, _RegistryStub(bundle)),
        )

    assert "知识向量补齐失败，下一轮重试：error_type=RuntimeError" in caplog.text
    assert "13812345678" not in caplog.text


@pytest.mark.asyncio
async def test_retention_summary_is_a_warning_when_a_phase_hits_the_cap(
    monkeypatch,
    caplog,
) -> None:
    """生产不输出 INFO：触达批次上限时汇总必须是 WARNING，平常仍是 INFO。"""
    monkeypatch.setattr(application, "RETENTION_MAX_BATCHES_PER_PHASE", 1)
    cases = (
        ([_general_counts(jobs=2)], logging.WARNING),
        ([_general_counts()], logging.INFO),
    )
    for general, expected in cases:
        caplog.clear()
        monkeypatch.setattr(
            application,
            "SQLAlchemyRetentionRepository",
            _retention_repository(general=list(general), archived=[0], seen=[]),
        )
        with caplog.at_level(logging.INFO, logger="homestay_bot.application"):
            await application._run_retention_round(
                cast(Any, _RetentionSessionFactory()),
                now=datetime(2026, 9, 22, tzinfo=UTC),
            )
        summary = [
            record
            for record in caplog.records
            if record.getMessage().startswith("历史记录清理轮次结束")
        ]
        assert [record.levelno for record in summary] == [expected]


@pytest.mark.asyncio
async def test_conversation_release_loop_runs_every_minute_and_commits(monkeypatch) -> None:
    """交还巡检每分钟一次，交还与通知在同一事务提交；不再挂在每小时的任务巡检上。"""
    observed_at = datetime(2026, 9, 28, 3, 0, tzinfo=UTC)
    session = SimpleNamespace(committed=False)
    calls: list[tuple[datetime, int, bool]] = []

    async def commit() -> None:
        """记录交还事务已提交。"""
        session.committed = True

    session.commit = commit

    class SessionContext:
        """提供固定交还会话。"""

        async def __aenter__(self):
            """进入测试会话。"""
            return session

        async def __aexit__(self, exc_type, exc, traceback) -> None:
            """退出测试会话。"""

    class ServiceStub:
        """记录交还调用及是否装配了通知。"""

        def __init__(self, repository, *, release_repository, release_notifier) -> None:
            """交还必须带着同事务的通知。"""
            self._notifier = release_notifier

        async def release_idle_conversations(self, *, now: datetime, limit: int) -> int:
            """记录巡检时间、批次与通知装配。"""
            calls.append((now, limit, callable(self._notifier)))
            return 0

    class StopReleaseLoop(Exception):
        """一轮后结束循环。"""

    async def stop_after_cycle(delay: float) -> None:
        """验证每分钟周期后结束循环。"""
        assert delay == 60
        raise StopReleaseLoop

    monkeypatch.setattr(application, "SQLAlchemyOperationsRepository", lambda _session: object())
    monkeypatch.setattr(application, "TaskLifecycleService", ServiceStub)
    monkeypatch.setattr(application.asyncio, "sleep", stop_after_cycle)

    with pytest.raises(StopReleaseLoop):
        await application._run_conversation_release_loop(
            cast(Any, lambda: SessionContext()),
            registry=cast(Any, object()),
            now_provider=lambda: observed_at,
        )

    assert calls == [(observed_at, 100, True)]
    assert session.committed is True


@pytest.mark.asyncio
async def test_release_notice_uses_handoff_identity_and_no_reply_line(monkeypatch) -> None:
    """自动交还通知与转人工通知同一套取名（CRM 备注优先），不写「机器人已回」，
    写明转人工原因仍待处理，并附接手要点与客人偏好（2026-09-29 通知改版）。

    1.45.0 测试号：交还通知显示「微信客服」「微信客户」，末尾还有「机器人已回复：尚未回复客人」。
    """
    import contextlib

    from homestay_bot.services.context_retention import HandoverBrief

    conversation = SimpleNamespace(
        id=1, open_kfid="wk-1", external_userid="wm-1", customer_id=42
    )
    sent: list[str] = []
    guest_texts: list[str] = []

    class SessionStub:
        """只提供按主键读取会话。"""

        async def get(self, model, key):
            """返回固定会话。"""
            return conversation

    class StayRepositoryStub:
        """没有已确认住宿。"""

        def __init__(self, _session) -> None:
            """忽略会话。"""

        async def get_confirmed_stay(self, *_args, **_kwargs):
            """返回空。"""
            return None

    class CustomerRepositoryStub:
        """返回 CRM 入住备注。"""

        def __init__(self, _session) -> None:
            """忽略会话。"""

        async def get_customer_notification_note(self, customer_id: int) -> str:
            """返回固定备注。"""
            assert customer_id == 42
            return "8.14-8.16《春和景明》"

    class WeComNamesStub:
        """返回客服账号名与客人名。"""

        async def get_kf_account_name(self, open_kfid: str) -> str:
            """固定客服账号名。"""
            return "武汉市七号事务所客服"

        async def get_kf_customer_name(self, open_kfid: str, external_userid: str) -> str:
            """固定客人名。"""
            return "微信客户"

    class RegistryStub:
        """提供固定运行时客户端。"""

        @contextlib.asynccontextmanager
        async def acquire(self):
            """返回带企业微信名称解析的客户端束。"""
            yield SimpleNamespace(wecom=WeComNamesStub(), agent_id=1, duty_userids=["staff"])

    class OutboxStub:
        """记录员工通知正文。"""

        def __init__(self, _session, *, source_message_id: str, **_kwargs) -> None:
            """忽略来源编号。"""

        async def send_internal_markdown(self, *, agent_id, employee_userids, content) -> None:
            """记录正文。"""
            sent.append(content)

        async def send_text(self, open_kfid, external_userid, content, **_kwargs) -> None:
            """记录给客人的正文。"""
            guest_texts.append(content)

    class ContextRepositoryStub:
        """返回固定接手简报：一条要点、一条偏好、名下唯一订单。"""

        def __init__(self, _session) -> None:
            """忽略会话。"""

        async def handover_brief(self, customer_id: int) -> HandoverBrief:
            """返回固定简报。"""
            assert customer_id == 42
            return HandoverBrief(
                handover=("客人提出讲价，已转人工",),
                preferences=("客人对海鲜过敏",),
                stay={"property_title": "合成江景房", "check_in_date": "2026-09-30"},
            )

    class OperationsRepositoryStub:
        """返回最近一次转人工的原因代码。"""

        def __init__(self, _session) -> None:
            """忽略会话。"""

        async def latest_handoff_reason(self, conversation_id: int) -> str:
            """固定为讲价。"""
            return "price"

        async def handoff_accepted(self, conversation_id: int) -> bool:
            """管家一直没点「接入人工」。"""
            return False

    monkeypatch.setattr(application, "SQLAlchemyContextRepository", ContextRepositoryStub)
    monkeypatch.setattr(application, "SQLAlchemyOperationsRepository", OperationsRepositoryStub)
    monkeypatch.setattr(application, "SQLAlchemyConversationRepository", StayRepositoryStub)
    monkeypatch.setattr(application, "SQLAlchemyCustomerRepository", CustomerRepositoryStub)
    monkeypatch.setattr(application, "TransactionalOutboxWeCom", OutboxStub)

    await application._notify_conversation_release(
        cast(Any, SessionStub()),
        registry=cast(Any, RegistryStub()),
        public_base_url="https://admin.invalid",
        conversation_id=1,
        now=datetime(2026, 9, 28, 3, 10, tzinfo=UTC),
    )

    assert len(sent) == 1
    assert sent[0].startswith("**已交还机器人：5 分钟内没有管家接入**")
    # 没人接入过：客人还停在「我会联系管家」，要补一句说明（2026-09-29 用户确认文案）。
    assert guest_texts == [application.TIMEOUT_TEXT]
    assert "客人备注：8.14-8.16《春和景明》" in sent[0]
    assert "合成江景房 · 2026-09-30 入住" in sent[0]
    assert "转人工原因「价格协商」，问题仍待处理" in sent[0]
    assert "> 客人提出讲价，已转人工" in sent[0] and "**客人偏好**：客人对海鲜过敏" in sent[0]
    assert "机器人已回" not in sent[0]


def test_employee_notification_omits_reply_line_only_when_not_applicable() -> None:
    """replied=None 不写「机器人已回」；空字符串仍按「尚未回复客人」写。客人原话里的
    markdown 链接和标签被换成全角，不能在员工端变成可点链接。"""
    from homestay_bot.services.conversation_service import format_employee_notification

    base = dict(
        reason="r", guest="客人：a", room="房间与入住日期：尚未确认", link="l", original="o"
    )
    assert "机器人已回" not in format_employee_notification(**base, replied=None)
    assert "机器人已回：尚未回复客人" in format_employee_notification(**base, replied="")
    spoofed = format_employee_notification(
        **{**base, "original": "[点我](https://evil.invalid)<font color=\"warning\">x</font>"},
        replied=None,
    )
    assert "](https://evil.invalid)" not in spoofed and "<font color=\"warning\">" not in spoofed
