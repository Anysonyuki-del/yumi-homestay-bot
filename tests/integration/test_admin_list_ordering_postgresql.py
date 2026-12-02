"""员工后台列表排序在 PostgreSQL 上的专项回归（Spec 2026-12-02 验证段）。

生产是 PostgreSQL，本地多用 SQLite。两库在枚举成员名比较、可空列降序时空值位置、
JSON 取值上的行为不同，所以把 SQLite 版的全部仓储级用例原样放到隔离 PostgreSQL 上
再跑一遍，而不是另写一套容易与之偏离的断言。
"""

from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tests.integration import test_admin_list_ordering as cases
from tests.integration.test_retention_postgresql import pg_engine  # noqa: F401

type OrderingCase = Callable[[async_sessionmaker[AsyncSession]], Awaitable[None]]

_CASES: tuple[OrderingCase, ...] = (
    cases.test_complaint_list_and_attention_share_the_same_work_order,
    cases.test_complaint_groups_risk_tiers_and_fifo,
    cases.test_attention_orders_kinds_and_groups_by_earliest_wait,
    cases.test_customer_main_list_puts_open_work_first_then_latest_guest_message,
    cases.test_customer_pages_split_cleanly_at_the_50_51_boundary,
    cases.test_merge_search_visible_set_keeps_legacy_order,
    cases.test_customer_detail_tabs_put_open_work_and_review_first,
    cases.test_open_tasks_order_same_day_by_role,
    cases.test_task_history_views_show_most_recently_closed_first,
    cases.test_approvals_put_review_first_then_nearest_check_in,
    cases.test_knowledge_entries_enabled_then_category_then_recent,
    cases.test_knowledge_candidates_by_occurrences_then_recent_nulls_last,
    cases.test_referrals_wait_for_people_first_and_fifo_within_status,
    cases.test_properties_active_first_then_title,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _CASES, ids=lambda case: case.__name__.removeprefix("test_"))
async def test_ordering_case_on_postgresql(
    pg_engine: AsyncEngine,  # noqa: F811
    case: OrderingCase,
) -> None:
    """在已迁移到 head 的隔离库上执行同一个排序用例；pg_engine 每例前清空业务表。"""
    await case(async_sessionmaker(pg_engine, expire_on_commit=False))
