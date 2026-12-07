"""真实 PostgreSQL 上的后台 CSRF nonce 取锁顺序与无锁快拒验证。

SQLite 忽略 FOR UPDATE 且整库写锁串行，满额淘汰与并发消费的反向取锁死锁只能在
PostgreSQL 上复现。连接串复用 `test_retention_postgresql.pg_engine` 的本机专用测试库
校验；缺少 YUMI_TEST_POSTGRES_URL 时整组跳过，正式验收须确认 0 skipped。

交错由 `_GatedSession` 显式编排：在指定 SQL 执行前挂起某一事务，确认另一事务确实在
等行锁后再放行，不依赖 sleep 碰运气。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from homestay_bot.domain.enums import EmployeeRole
from homestay_bot.domain.models import AdminCredential, AdminCsrfNonce, AdminCsrfQuota, Employee
from homestay_bot.repositories.admin_csrf import SQLAlchemyAdminCsrfRepository
from homestay_bot.services.admin_csrf import AdminCsrfService, _hash_token
from tests.integration.test_retention_postgresql import pg_engine  # noqa: F401

PURPOSE = "admin-debug-preview"
ADMIN_ID = 1
# 等锁判定上限：远小于引擎 lock_timeout（5 秒），也大于 deadlock_timeout（1 秒）。
_WAIT_LIMIT_SECONDS = 4.0
# 无锁快拒的响应上限：持锁期间必须远快于这个时间返回。
_FAST_REJECT_SECONDS = 1.0


class _GatedSession:
    """包装 AsyncSession：执行首条匹配 SQL 前挂起，直到测试显式放行。

    只拦截仓储用到的 execute/scalar，其余属性原样委托，保证仓储走真实 SQL。
    """

    def __init__(self, session: AsyncSession, pattern: str) -> None:
        """保存被包装会话与挂起点 SQL 正则。"""
        self._session = session
        self._pattern = re.compile(pattern, re.IGNORECASE | re.DOTALL)
        self.paused = asyncio.Event()
        self.release = asyncio.Event()
        self._armed = True

    def __getattr__(self, name: str) -> Any:
        """未拦截的属性直接委托给真实会话。"""
        return getattr(self._session, name)

    async def _gate(self, statement: Any) -> None:
        """命中挂起点时通知测试并等待放行，只挂起一次。"""
        if self._armed and self._pattern.search(str(statement)):
            self._armed = False
            self.paused.set()
            await self.release.wait()

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        """先过挂起点再执行。"""
        await self._gate(statement)
        return await self._session.execute(statement, *args, **kwargs)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        """先过挂起点再执行。"""
        await self._gate(statement)
        return await self._session.scalar(statement, *args, **kwargs)


async def _seed_admin(factory: async_sessionmaker[AsyncSession]) -> None:
    """nonce 的 admin_id 外键指向后台凭证，先预种员工与凭证。"""
    async with factory() as session:
        session.add(
            Employee(id=ADMIN_ID, wecom_userid="admin", name="管理员", role=EmployeeRole.ADMIN)
        )
        await session.flush()
        session.add(
            AdminCredential(
                id=ADMIN_ID, employee_id=ADMIN_ID, username="admin", password_hash="x"
            )
        )
        await session.commit()


async def _issue_committed(factory: async_sessionmaker[AsyncSession], count: int) -> list[str]:
    """用真实服务逐个签发并提交 nonce，返回从旧到新的明文。"""
    tokens: list[str] = []
    for _ in range(count):
        async with factory() as session:
            tokens.append(
                await AdminCsrfService(SQLAlchemyAdminCsrfRepository(session)).issue(
                    PURPOSE, admin_id=ADMIN_ID, evict_oldest_in_scope=True
                )
            )
            await session.commit()
    return tokens


async def _quota_and_active(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    """读取配额计数与真实有效 nonce 行数。"""
    async with factory() as session:
        quota = int(
            await session.scalar(select(AdminCsrfQuota.active_count).where(AdminCsrfQuota.id == 1))
            or 0
        )
        active = int(
            await session.scalar(
                select(func.count(AdminCsrfNonce.id)).where(
                    AdminCsrfNonce.expires_at > datetime.now(UTC)
                )
            )
            or 0
        )
    return quota, active


async def _wait_for_lock_waiter(engine: AsyncEngine, task: asyncio.Task[Any]) -> bool:
    """轮询 pg_locks，确认有会话正在等行锁；任务提前结束则返回 False。"""
    deadline = asyncio.get_running_loop().time() + _WAIT_LIMIT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if task.done():
            return False
        async with engine.connect() as probe:
            waiting = await probe.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted"))
        if waiting:
            return True
        await asyncio.sleep(0.05)
    return False


async def _gated_run(
    session: AsyncSession,
    pattern: str,
    body: Callable[[SQLAlchemyAdminCsrfRepository], Awaitable[Any]],
) -> tuple[_GatedSession, asyncio.Task[Any]]:
    """在后台任务里用挂起会话执行仓储操作并提交。"""
    gated = _GatedSession(session, pattern)

    async def run() -> Any:
        """执行操作后提交，异常（含死锁）原样抛给 gather。"""
        repository = SQLAlchemyAdminCsrfRepository(gated)  # type: ignore[arg-type]
        result = await body(repository)
        await session.commit()
        return result

    return gated, asyncio.create_task(run())


def _issue_body(
    token: str, *, now: datetime | None = None
) -> Callable[[SQLAlchemyAdminCsrfRepository], Awaitable[bool]]:
    """构造一次签发（开启作用域淘汰）；`now` 可固定以编排过期边界。"""

    async def body(repository: SQLAlchemyAdminCsrfRepository) -> bool:
        """按生产默认参数签发。"""
        issued_at = now or datetime.now(UTC)
        return await repository.reserve_and_create(
            token_hash=_hash_token(token),
            purpose=PURPOSE,
            admin_id=ADMIN_ID,
            expires_at=issued_at + timedelta(minutes=15),
            now=issued_at,
            purge_limit=100,
            max_active=1000,
            max_active_per_scope=8,
            max_active_anonymous=200,
            evict_oldest_in_scope=True,
        )

    return body


def _consume_body(
    token: str, *, now: datetime | None = None
) -> Callable[[SQLAlchemyAdminCsrfRepository], Awaitable[bool]]:
    """构造一次消费；`now` 可固定以编排过期边界。"""

    async def body(repository: SQLAlchemyAdminCsrfRepository) -> bool:
        """按管理员主体消费。"""
        return await repository.consume(
            token_hash=_hash_token(token),
            purpose=PURPOSE,
            admin_id=ADMIN_ID,
            now=now or datetime.now(UTC),
        )

    return body


async def _assert_follow_up_submission_works(factory: async_sessionmaker[AsyncSession]) -> None:
    """交错结束后新签发的 nonce 仍能正常提交一次且只能一次。"""
    fresh = (await _issue_committed(factory, 1))[0]
    async with factory() as session:
        service = AdminCsrfService(SQLAlchemyAdminCsrfRepository(session))
        assert await service.consume(fresh, PURPOSE, admin_id=ADMIN_ID) is True
        await session.commit()
    async with factory() as session:
        service = AdminCsrfService(SQLAlchemyAdminCsrfRepository(session))
        assert await service.consume(fresh, PURPOSE, admin_id=ADMIN_ID) is False
        await session.commit()


@pytest.mark.asyncio
async def test_pg_invalid_nonce_consume_does_not_wait_on_quota_lock(pg_engine) -> None:  # noqa: F811
    """持配额锁期间，无效、过期、主体或用途不匹配的 nonce 都立即返回 False 且配额不变。"""
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    await _seed_admin(factory)
    valid = (await _issue_committed(factory, 1))[0]
    now = datetime.now(UTC)
    async with factory() as session:
        session.add(
            AdminCsrfNonce(
                token_hash=_hash_token("expired-token"),
                purpose=PURPOSE,
                admin_id=ADMIN_ID,
                expires_at=now - timedelta(minutes=1),
            )
        )
        await session.commit()
    before = await _quota_and_active(factory)

    holder = factory()
    await holder.execute(
        select(AdminCsrfQuota.id).where(AdminCsrfQuota.id == 1).with_for_update()
    )
    try:
        cases = (
            ("forged-token", PURPOSE, ADMIN_ID),
            ("expired-token", PURPOSE, ADMIN_ID),
            (valid, PURPOSE, ADMIN_ID + 1),
            (valid, "admin-login", ADMIN_ID),
        )
        for token, purpose, admin_id in cases:
            async with factory() as session:
                consumed = await asyncio.wait_for(
                    SQLAlchemyAdminCsrfRepository(session).consume(
                        token_hash=_hash_token(token),
                        purpose=purpose,
                        admin_id=admin_id,
                        now=datetime.now(UTC),
                    ),
                    timeout=_FAST_REJECT_SECONDS,
                )
                await session.commit()
            assert consumed is False

        # 有效 nonce 必须按「配额 → nonce」顺序排队，等持锁方提交后才消费成功。
        async with factory() as session:
            pending = asyncio.create_task(
                SQLAlchemyAdminCsrfRepository(session).consume(
                    token_hash=_hash_token(valid),
                    purpose=PURPOSE,
                    admin_id=ADMIN_ID,
                    now=datetime.now(UTC),
                )
            )
            assert await _wait_for_lock_waiter(pg_engine, pending) is True
            await holder.commit()
            assert await pending is True
            await session.commit()
    finally:
        await holder.close()

    after = await _quota_and_active(factory)
    assert after[0] == before[0] - 1
    assert after[0] == after[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["issue_locks_quota_first", "consume_deletes_nonce_first"])
async def test_pg_full_scope_concurrent_evict_and_consume_no_deadlock_both_orders(
    pg_engine,  # noqa: F811
    order: str,
) -> None:
    """满额淘汰与并发消费同一最旧 nonce：两种交错都不死锁，配额与有效行一致。"""
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    await _seed_admin(factory)
    tokens = await _issue_committed(factory, 8)
    oldest = tokens[0]
    issue_session = factory()
    consume_session = factory()
    tasks: list[asyncio.Task[Any]] = []
    try:
        if order == "issue_locks_quota_first":
            # 签发已持配额锁、即将淘汰最旧 nonce 时挂起；消费随后到来并去争锁。
            issue_gate, issue_task = await _gated_run(
                issue_session,
                r"DELETE FROM admin_csrf_nonces .*purpose",
                _issue_body("fresh-token-a"),
            )
            await asyncio.wait_for(issue_gate.paused.wait(), _WAIT_LIMIT_SECONDS)
            _, consume_task = await _gated_run(consume_session, r"$^", _consume_body(oldest))
            tasks = [issue_task, consume_task]
            assert await _wait_for_lock_waiter(pg_engine, consume_task) is True
            issue_gate.release.set()
        else:
            # 消费已拿到它的第一把锁、即将更新配额时挂起；签发随后满额淘汰同一 nonce。
            consume_gate, consume_task = await _gated_run(
                consume_session,
                r"UPDATE admin_csrf_quota",
                _consume_body(oldest),
            )
            await asyncio.wait_for(consume_gate.paused.wait(), _WAIT_LIMIT_SECONDS)
            _, issue_task = await _gated_run(issue_session, r"$^", _issue_body("fresh-token-b"))
            tasks = [issue_task, consume_task]
            assert await _wait_for_lock_waiter(pg_engine, issue_task) is True
            consume_gate.release.set()
        issued, consumed = await asyncio.wait_for(
            asyncio.gather(issue_task, consume_task), timeout=_WAIT_LIMIT_SECONDS * 2
        )
    finally:
        # 失败路径（例如死锁）下另一事务可能仍挂着锁：先取消再关会话，避免拖垮后续用例。
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await issue_session.close()
        await consume_session.close()

    assert issued is True
    quota, active = await _quota_and_active(factory)
    assert quota == active == 8
    # 最旧 nonce 至多被用掉一次：要么被消费成功，要么被淘汰；之后再交都失败。
    async with factory() as session:
        again = await SQLAlchemyAdminCsrfRepository(session).consume(
            token_hash=_hash_token(oldest),
            purpose=PURPOSE,
            admin_id=ADMIN_ID,
            now=datetime.now(UTC),
        )
        await session.commit()
    assert again is False
    if order == "consume_deletes_nonce_first":
        assert consumed is True
    else:
        assert consumed is False
    await _assert_follow_up_submission_works(factory)


@pytest.mark.asyncio
async def test_pg_expiry_boundary_issue_purge_and_consume_no_deadlock(pg_engine) -> None:  # noqa: F811
    """过期边界：签发视 nonce 为过期并清理、消费仍视其有效，两者交错不得死锁。

    签发入口若不先锁配额行，就会先持 nonce 行锁（过期清理）再等配额锁，而消费已按
    「配额 → nonce」持有配额锁在等 nonce 行，形成反向取锁死锁。满额淘汰交错里签发的
    配额 UPDATE 本就先于淘汰，测不出入口锁；只有这条过期清理路径能证明它不可缺。
    """
    factory = async_sessionmaker(pg_engine, expire_on_commit=False)
    await _seed_admin(factory)
    boundary = datetime.now(UTC) + timedelta(minutes=5)
    async with factory() as session:
        assert await SQLAlchemyAdminCsrfRepository(session).reserve_and_create(
            token_hash=_hash_token("edge-token"),
            purpose=PURPOSE,
            admin_id=ADMIN_ID,
            expires_at=boundary,
            now=datetime.now(UTC),
            purge_limit=100,
            max_active=1000,
            max_active_per_scope=8,
            max_active_anonymous=200,
            evict_oldest_in_scope=True,
        )
        await session.commit()
    issue_session = factory()
    consume_session = factory()
    tasks: list[asyncio.Task[Any]] = []
    try:
        # 签发已清理过期 nonce（持其行锁）、即将第一次更新配额时挂起。
        issue_gate, issue_task = await _gated_run(
            issue_session,
            r"UPDATE admin_csrf_quota",
            _issue_body("fresh-token-c", now=boundary + timedelta(seconds=1)),
        )
        await asyncio.wait_for(issue_gate.paused.wait(), _WAIT_LIMIT_SECONDS)
        _, consume_task = await _gated_run(
            consume_session,
            r"$^",
            _consume_body("edge-token", now=boundary - timedelta(seconds=1)),
        )
        tasks = [issue_task, consume_task]
        assert await _wait_for_lock_waiter(pg_engine, consume_task) is True
        issue_gate.release.set()
        issued, consumed = await asyncio.wait_for(
            asyncio.gather(issue_task, consume_task), timeout=_WAIT_LIMIT_SECONDS * 2
        )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await issue_session.close()
        await consume_session.close()

    # 签发先提交并清掉了边界 nonce，消费排队拿到配额锁后条件 DELETE 落空、不误减配额。
    assert (issued, consumed) == (True, False)
    quota, active = await _quota_and_active(factory)
    assert quota == active == 1
    await _assert_follow_up_submission_works(factory)
