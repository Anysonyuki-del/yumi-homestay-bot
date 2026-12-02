"""客户、客诉、任务三个主列表的真实装配路由验收（Spec 2026-12-02 验证段）。

仓储级用例证明排序表达式正确；这里走正式会话门面（Session*Service）和真实路由，
断言渲染出的页面行顺序，防止「仓储排对了、入口没把开关传下去」。
"""

import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime

import pytest
from admin_auth_helpers import configure_admin_auth, login_admin
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from homestay_bot.application import (
    SessionComplaintAdminService,
    SessionCustomerAdminService,
    SessionTaskPageService,
)
from homestay_bot.db import create_engine, create_session_factory
from homestay_bot.domain.enums import (
    BusinessTaskStatus,
    BusinessTaskType,
    ComplaintReviewStatus,
    EmployeeRole,
    MessageOrigin,
)
from homestay_bot.domain.errors import OperationRefused
from homestay_bot.domain.models import (
    AdminCredential,
    Base,
    BusinessTask,
    ComplaintReview,
    Conversation,
    Customer,
    Employee,
    Message,
    PropertyProfile,
)
from homestay_bot.routes.complaints import router as complaints_router
from homestay_bot.routes.customers import router as customers_router
from homestay_bot.routes.employee_auth import router as employee_auth_router
from homestay_bot.routes.page_errors import handle_operation_refused
from homestay_bot.routes.tasks import router as tasks_router
from homestay_bot.services.private_file_storage import PrivateFileStorage
from homestay_bot.services.sensitive_data import SensitiveDataCipher

SERVICE_DAY = date(2026, 12, 3)


def _row_order(html: str, prefix: str) -> list[int]:
    """按首次出现取页面里指向详情页的编号序列；桌面表格与移动卡片重复出现只记一次。"""
    seen: list[int] = []
    for match in re.finditer(rf'href="{re.escape(prefix)}(\d+)["?]', html):
        record_id = int(match.group(1))
        if record_id not in seen:
            seen.append(record_id)
    return seen


@pytest.fixture
def ordering_client(tmp_path):
    """合成数据：每个列表的编号顺序都与期望业务次序相反。"""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'ordering.db'}")
    factory = create_session_factory(engine)

    async def seed() -> None:
        """写入三组列表样例。"""
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory() as session:
            session.add_all(
                [
                    Employee(id=1, wecom_userid="synthetic-admin", name="管理员",
                             role=EmployeeRole.ADMIN),
                    PropertyProfile(id=101, title="合成房间", is_active=True),
                    # 客户：1 没有来信、主档最新；2 周一来信；3 周三来信。
                    Customer(id=1, display_name="静默客户",
                             updated_at=datetime(2026, 12, 9, tzinfo=UTC)),
                    Customer(id=2, display_name="周一来信",
                             updated_at=datetime(2026, 12, 8, tzinfo=UTC)),
                    Customer(id=3, display_name="周三来信",
                             updated_at=datetime(2026, 12, 7, tzinfo=UTC)),
                ]
            )
            await session.flush()
            session.add(AdminCredential(id=1, employee_id=1, username="synthetic-admin",
                                        password_hash="synthetic-unused"))
            for customer_id, day in ((2, 1), (3, 3)):
                session.add(Conversation(id=customer_id, open_kfid="kf",
                                         external_userid=f"u{customer_id}",
                                         customer_id=customer_id))
                await session.flush()
                session.add(Message(conversation_id=customer_id,
                                    external_message_id=f"m{customer_id}",
                                    origin=MessageOrigin.GUEST, message_type="text",
                                    content="你好",
                                    sent_at=datetime(2026, 12, day, tzinfo=UTC)))
            # 客诉：11 一般投递失败、12 严重待复核。
            for review_id, status, risk in (
                (11, ComplaintReviewStatus.DELIVERY_FAILED, "normal"),
                (12, ComplaintReviewStatus.READY_FOR_REVIEW, "critical"),
            ):
                session.add(ComplaintReview(id=review_id, conversation_id=2,
                                            source_message_id=f"c{review_id}",
                                            reason="设施", risk_level=risk, status=status))
            # 任务：同一服务日，21 已分派、22 待分派。
            for task_id, status in (
                (21, BusinessTaskStatus.ASSIGNED),
                (22, BusinessTaskStatus.PENDING_ASSIGNMENT),
            ):
                session.add(BusinessTask(id=task_id, task_type=BusinessTaskType.CLEANING,
                                         status=status, property_id=101,
                                         service_date=SERVICE_DAY, description="保洁",
                                         assigned_employee_id=1
                                         if status is BusinessTaskStatus.ASSIGNED else None))
            await session.commit()

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            worker.submit(asyncio.run, seed()).result()
            app = FastAPI()
            app.add_middleware(SessionMiddleware, secret_key="synthetic-ordering-session")
            for router in (employee_auth_router, customers_router, complaints_router,
                           tasks_router):
                app.include_router(router)
            app.add_exception_handler(OperationRefused, handle_operation_refused)
            configure_admin_auth(app, EmployeeRole.ADMIN)
            app.state.customer_admin_service = SessionCustomerAdminService(
                factory, SensitiveDataCipher(Fernet.generate_key().decode()),
            )
            app.state.complaint_admin_service = SessionComplaintAdminService(factory)
            app.state.task_page_service = SessionTaskPageService(
                factory, PrivateFileStorage(tmp_path / "files"), 1024,
            )
            with TestClient(app) as client:
                login_admin(client, next_path="/employee/tasks")
                yield client
        finally:
            worker.submit(asyncio.run, engine.dispose()).result()


def test_main_list_pages_render_work_order(ordering_client) -> None:
    """客户：有未结客诉的 2 号提前，其余按最近客人来信；客诉严重待复核先于一般投递失败；
    同日任务待分派先于已分派。"""
    customers = ordering_client.get("/employee/customers")
    complaints = ordering_client.get("/employee/complaints")
    tasks = ordering_client.get("/employee/tasks")

    assert customers.status_code == complaints.status_code == tasks.status_code == 200
    assert _row_order(customers.text, "/employee/customers/") == [2, 3, 1]
    assert _row_order(complaints.text, "/employee/complaints/") == [12, 11]
    assert _row_order(tasks.text, "/employee/tasks/") == [22, 21]
