import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

HOSTEX_BASE_URL = "https://api.myhostex.com/v3"
HOSTEX_SUCCESS_CODES = {0, 200}
TRANSIENT_ERROR_CODES = {429, 500, 502, 503, 504}


logger = logging.getLogger(__name__)


class HostexBusinessError(RuntimeError):
    """表示百居易在 HTTP 200 信封中返回的业务错误。"""

    def __init__(
        self,
        error_code: int,
        request_id: str,
        message: str,
        retry_after: float | None = None,
    ) -> None:
        """保留稳定错误码和请求编号，供重试与审计使用。"""
        super().__init__(f"Hostex error {error_code}: {message}")
        self.error_code = error_code
        self.request_id = request_id
        self.retry_after = retry_after


class HostexTransportError(RuntimeError):
    """表示尚未得到明确业务结果的网络或协议错误。"""


class HostexModel(BaseModel):
    """允许百居易后续新增字段，同时严格校验当前使用字段。"""

    model_config = ConfigDict(extra="ignore")


class Channel(HostexModel):
    """表示物理房间或房型关联的渠道房源。"""

    channel_type: str
    listing_id: str
    currency: str | None = None


def reference_price_currency(channel_type: str, currency: str | None) -> str | None:
    """统一参考价币种：仅缺币种的直订沿用人民币兼容约定，显式币种优先。

    默认人民币是历史报价政策，不是上游币种证据；空字符串或未知 OTA 不适用。
    审批页和客人侧共用此规则，避免一处报人民币、另一处显示币种未确认。
    """
    if currency is None:
        return "CNY" if channel_type == "booking_site" else None
    return currency or None


class Property(HostexModel):
    """表示百居易中的一间物理房间。"""

    id: int
    title: str
    channels: list[Channel] = Field(default_factory=list)
    address: str | None = None


class RoomTypeProperty(HostexModel):
    """表示房型库存池中的物理房间摘要。"""

    id: int
    title: str


class RoomType(HostexModel):
    """表示百居易房型及其物理房间。"""

    id: int
    title: str
    properties: list[RoomTypeProperty]
    channels: list[Channel] = Field(default_factory=list)


class AvailabilityDay(HostexModel):
    """表示物理房间某一天的可用状态。"""

    date: date
    available: bool
    remarks: str = ""


class PropertyAvailability(HostexModel):
    """表示一间物理房间在日期范围内的房态。"""

    property_id: int
    days: list[AvailabilityDay]


class ListingCalendarDay(HostexModel):
    """表示一个渠道房源某天的参考价格和库存。"""

    listing_id: str
    channel_type: str
    date: date
    price: float
    inventory: int
    restrictions: dict[str, Any] = Field(default_factory=dict)

    @field_validator("restrictions", mode="before")
    @classmethod
    def normalize_optional_restrictions(cls, value: Any) -> Any:
        """把文档允许省略且真实接口可能返回的 null 统一为空字典。"""
        return {} if value is None else value


class Reservation(HostexModel):
    """表示用于订单查询和不确定写入核验的关键字段。"""

    reservation_code: str
    stay_code: str
    property_id: int
    check_in_date: date
    check_out_date: date
    status: str
    guest_name: str | None = None
    guest_phone: str | None = None
    created_at: str
    rates: dict[str, Any] = Field(default_factory=dict)


class _ReservationPage(HostexModel):
    """订单数组必须显式提供，不能把缺失字段解释为没有订单。"""

    reservations: list[Reservation]
    total: int | None = Field(default=None, ge=0)


class ReservationQuery(HostexModel):
    """定义第一期订单查询可用的安全过滤条件。"""

    reservation_code: str | None = None
    property_id: int | None = None
    status: str | None = None
    start_check_in_date: date | None = None
    end_check_in_date: date | None = None
    start_check_out_date: date | None = None
    end_check_out_date: date | None = None
    order_by: str = "created_at"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class IncomeMethod(HostexModel):
    """表示百居易可选的收入方式。"""

    id: int
    name: str


class CreateReservationRequest(HostexModel):
    """定义百居易创建直订订单所需的完整字段。"""

    property_id: int
    custom_channel_id: int
    check_in_date: date
    check_out_date: date
    number_of_guests: int
    guest_name: str
    email: str | None = None
    mobile: str
    currency: str = "CNY"
    rate_amount: int
    commission_amount: int = 0
    received_amount: int
    income_method_id: int
    remarks: str | None = None


class CreateReservationResult(HostexModel):
    """保留创建请求编号；订单编号需要写后查询核验。"""

    request_id: str


@dataclass(frozen=True, slots=True)
class ExternalCallRecord:
    """一次外部调用的非敏感结果，字段与 external_requests 表逐一对应。

    刻意不含请求参数、请求体和响应正文：这张表是为了回答「这次调用成功了吗」，
    不是为了留存业务数据，把参数记进去就等于给日期、房号甚至令牌开了一条新的
    外泄路径。
    """

    provider: str
    method: str
    path: str
    request_id: str
    business_code: int | None
    succeeded: bool


class HostexClient:
    """封装百居易 OpenAPI，并统一处理信封响应和只读重试。"""

    def __init__(
        self,
        access_token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout_seconds: float = 10.0,
        record: Callable[[ExternalCallRecord], Awaitable[None]] | None = None,
    ) -> None:
        """创建不泄露 Token 的异步 API 客户端。"""
        self._sleeper = sleeper
        # 记录是可观测性而不是业务：没有注入时照常调用，注入后落盘失败也不能
        # 让业务调用跟着失败。
        self._record = record
        self._client = httpx.AsyncClient(
            base_url=HOSTEX_BASE_URL,
            headers={
                "Hostex-Access-Token": access_token.strip(),
                "User-Agent": "WuhanHomestayBot/0.1 (local-integration)",
            },
            timeout=timeout_seconds,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        """允许调用方通过异步上下文统一关闭连接。"""
        return self

    async def __aexit__(self, *_: object) -> None:
        """退出异步上下文时释放 HTTP 连接。"""
        await self.aclose()

    async def aclose(self) -> None:
        """显式释放底层 HTTP 连接池。"""
        await self._client.aclose()

    @property
    def is_closed(self) -> bool:
        """公开只读关闭状态，供候选测试和生命周期验收检查资源释放。"""
        return self._client.is_closed

    async def probe_read_only(self) -> None:
        """候选配置只读取房源列表，不触发订单、房态或任何写操作。"""
        await self.list_properties(retry_safe=False)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        retry_safe: bool = True,
    ) -> dict[str, Any]:
        """发送请求并按百居易业务错误码实施有限重试。"""
        max_attempts = 3 if retry_safe else 1

        for attempt in range(max_attempts):
            try:
                response = await self._client.request(method, path, params=params, json=json)
                response.raise_for_status()
                envelope: dict[str, Any] = response.json()
                # 结构损坏与非 JSON 一样没有明确业务结果，避免核验时抛出未处理的类型错误。
                if not isinstance(envelope, dict):
                    raise ValueError("百居易响应信封格式异常")
                error_code = int(str(envelope.get("error_code", -1)))
            except (httpx.HTTPError, ValueError) as error:
                if attempt + 1 >= max_attempts:
                    # 没拿到有效响应：没有 request_id 也没有业务码，仍然要留下
                    # 「这次调用失败了」的记录，否则排障时只能靠间接推断。
                    await self._note(method, path, "", None, False)
                    raise HostexTransportError("百居易请求未得到有效响应") from error
                await self._sleeper(float(2**attempt))
                continue

            request_id = str(envelope.get("request_id", ""))
            if error_code in HOSTEX_SUCCESS_CODES:
                await self._note(method, path, request_id, error_code, True)
                return envelope

            retry_after_header = response.headers.get("Retry-After")
            retry_after = float(retry_after_header) if retry_after_header is not None else None
            business_error = HostexBusinessError(
                error_code=error_code,
                request_id=str(envelope.get("request_id", "")),
                message=str(envelope.get("error_msg", "")),
                retry_after=retry_after,
            )
            if retry_safe and error_code in TRANSIENT_ERROR_CODES and attempt + 1 < max_attempts:
                await self._sleeper(retry_after or float(2**attempt))
                continue
            await self._note(method, path, request_id, error_code, False)
            raise business_error

        await self._note(method, path, "", None, False)
        raise HostexTransportError("百居易请求超过最大尝试次数")

    async def _note(
        self,
        method: str,
        path: str,
        request_id: str,
        business_code: int | None,
        succeeded: bool,
    ) -> None:
        """记录一次调用结果；记录本身出问题绝不影响业务调用。"""
        if self._record is None:
            return
        try:
            await self._record(
                ExternalCallRecord(
                    provider="hostex",
                    method=method,
                    path=path,
                    request_id=request_id,
                    business_code=business_code,
                    succeeded=succeeded,
                )
            )
        except Exception:
            logger.warning("外部调用记录写入失败：provider=hostex path=%s", path)

    async def list_properties(self, *, retry_safe: bool = True) -> list[Property]:
        """读取物理房间，供房型映射、房态查询和员工选房使用。"""
        envelope = await self._request(
            "GET",
            "/properties",
            params={"offset": 0, "limit": 100},
            retry_safe=retry_safe,
        )
        raw_properties = envelope["data"]["properties"]
        return [Property.model_validate(item) for item in raw_properties]

    async def list_availabilities(
        self,
        property_ids: Sequence[int],
        start_date: date | str,
        end_date: date | str,
    ) -> list[PropertyAvailability]:
        """读取主日历房态，不把渠道库存误当成物理房间房态。"""
        if not property_ids:
            return []
        envelope = await self._request(
            "GET",
            "/availabilities",
            params={
                "property_ids": ",".join(str(item) for item in property_ids),
                "start_date": str(start_date),
                "end_date": str(end_date),
            },
        )
        result: list[PropertyAvailability] = []
        for item in envelope["data"]["properties"]:
            result.append(
                PropertyAvailability(
                    property_id=item["id"],
                    days=[AvailabilityDay.model_validate(day) for day in item["availabilities"]],
                )
            )
        return result

    async def list_room_types(self) -> list[RoomType]:
        """读取房型及其关联物理房间。"""
        envelope = await self._request("GET", "/room_types", params={"offset": 0, "limit": 100})
        raw_room_types = envelope["data"]["room_types"]
        return [RoomType.model_validate(item) for item in raw_room_types]

    async def list_reference_prices(
        self,
        start_date: date | str,
        end_date: date | str,
        *,
        properties: Sequence[Property] | None = None,
    ) -> list[ListingCalendarDay]:
        """按房间优先读直订价；同轮已读取的房源（含空列表）直接用于选渠道。"""
        if properties is None:
            properties = await self.list_properties()
        # 优先级属于单间房：其它房间有直订渠道不能让本房静默漏价。
        selected_channels = []
        for item in properties:
            direct = [
                channel for channel in item.channels if channel.channel_type == "booking_site"
            ]
            selected_channels.extend(direct or item.channels)
        if not selected_channels:
            return []

        envelope = await self._request(
            "POST",
            "/listings/calendar",
            json={
                "start_date": str(start_date),
                "end_date": str(end_date),
                "listings": [
                    {
                        "channel_type": channel.channel_type,
                        "listing_id": channel.listing_id,
                    }
                    for channel in selected_channels
                ],
            },
        )
        result: list[ListingCalendarDay] = []
        for listing in envelope["data"]["listings"]:
            for day in listing["calendar"]:
                result.append(
                    ListingCalendarDay(
                        listing_id=listing["listing_id"],
                        channel_type=listing["channel_type"],
                        **day,
                    )
                )
        return result

    async def list_reservations(self, query: ReservationQuery) -> list[Reservation]:
        """按房间和日期查询订单，并自动读取完整 offset/limit 分页。"""
        params = query.model_dump(mode="json", exclude_none=True)
        page_size = int(params["limit"])
        offset = int(params.get("offset", 0))
        reservations: list[Reservation] = []
        seen_stays: set[tuple[str, str]] = set()
        expected_total = 0
        # 7 间房的正常窗口远低于该上限；异常情况下显式失败，禁止静默漏单。
        for _page_number in range(100):
            params["offset"] = offset
            envelope = await self._request("GET", "/reservations", params=params)
            try:
                data = _ReservationPage.model_validate(envelope.get("data"))
            except ValidationError:
                # 不向上层透传包含客人信息的校验错误。核验与审批回退均按查询失败处理。
                raise HostexTransportError("百居易订单响应格式异常") from None
            page = data.reservations
            # 末页可能省略总数。分页中同一住宿重复时，偏移量已不能证明没有漏单。
            expected_total = max(expected_total, data.total or 0)
            for item in page:
                key = (item.reservation_code, item.stay_code)
                if key in seen_stays:
                    raise HostexTransportError("百居易订单分页返回重复页面或重复住宿")
                seen_stays.add(key)
                reservations.append(item)
            if len(page) < page_size:
                if query.offset + len(reservations) < expected_total:
                    raise HostexTransportError("百居易订单分页结果不完整")
                return reservations
            offset += len(page)
        raise HostexTransportError("百居易订单分页超过安全上限")

    async def list_income_methods(self) -> list[IncomeMethod]:
        """读取员工审批订单时可选的百居易收款方式。"""
        envelope = await self._request("GET", "/income_methods")
        return [IncomeMethod.model_validate(item) for item in envelope["data"]["income_methods"]]

    async def create_reservation(
        self, request: CreateReservationRequest
    ) -> CreateReservationResult:
        """创建直订订单；任何网络失败都不得在本层自动重放。"""
        envelope = await self._request(
            "POST",
            "/reservations",
            json=request.model_dump(mode="json", exclude_none=True),
            retry_safe=False,
        )
        return CreateReservationResult(request_id=str(envelope["request_id"]))
