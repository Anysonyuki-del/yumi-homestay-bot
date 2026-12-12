from typing import Any, Protocol


class CustomerTagSyncRepository(Protocol):
    """定义客户标签同步所需的最小身份和状态操作。"""

    async def verified_contact_id(self, customer_id: int) -> str | None:
        """返回已验证企业微信客户联系身份。"""

    async def current_tag_changes(
        self, customer_id: int, tag_ids: list[int]
    ) -> tuple[list[str], list[str]]:
        """按最新关联拆分本轮需要添加和移除的企业微信标签。"""

    async def mark_sync_completed(self, customer_id: int, tag_ids: list[int]) -> None:
        """只确认当前作业涉及的标签。"""

    async def mark_sync_failed(
        self,
        customer_id: int,
        error_code: str,
        tag_ids: list[int],
    ) -> None:
        """保留待同步状态并记录安全错误类型。"""


class CustomerTagContactApi(Protocol):
    """定义企业微信客户标签写接口。"""

    async def mark_tags(
        self,
        external_userid: str,
        *,
        add_tag_ids: list[str],
        remove_tag_ids: list[str],
    ) -> None:
        """增删一个外部联系人的标签。"""


class CustomerTagSyncService:
    """只同步已验证客户联系身份，失败不回滚本地标签。"""

    def __init__(
        self,
        repository: CustomerTagSyncRepository,
        contact_api: CustomerTagContactApi,
    ) -> None:
        """注入标签仓储和可选客户联系客户端。"""
        self._repository = repository
        self._contact_api = contact_api

    async def handle(self, payload: dict[str, Any]) -> None:
        """新旧任务均只取涉及的标签范围，实际增删方向以当前本地关联为准。"""
        tag_ids = sorted({
            int(item) for key in ("add_tag_ids", "remove_tag_ids")
            for item in payload.get(key, [])
        })
        customer_id = int(payload["customer_id"])
        external_userid = await self._repository.verified_contact_id(
            customer_id
        )
        if external_userid is None:
            await self._repository.mark_sync_completed(customer_id, tag_ids)
            return
        add_tag_ids, remove_tag_ids = await self._repository.current_tag_changes(
            customer_id, tag_ids
        )
        try:
            await self._contact_api.mark_tags(
                external_userid,
                add_tag_ids=add_tag_ids,
                remove_tag_ids=remove_tag_ids,
            )
            # 外调期间可以再次编辑；方向已变化时交由现有有界重试重新收敛。
            if await self._repository.current_tag_changes(customer_id, tag_ids) != (
                add_tag_ids, remove_tag_ids
            ):
                raise RuntimeError("同步期间客户标签已变化")
        except Exception as error:
            await self._repository.mark_sync_failed(
                customer_id,
                type(error).__name__,
                tag_ids,
            )
            raise
        await self._repository.mark_sync_completed(customer_id, tag_ids)
