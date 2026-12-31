"""maishou88 上游 API 封装。

对外暴露三个语义化方法（``search`` / ``detail`` / ``target_url``），内部统一处理：
- 请求头伪装（App UA / Web UA / Referer / openid / version）
- 超时、指数退避重试、并发信号量与最小请求间隔限流
- 上游返回结构差异（``data`` 为 list 或 dict）与 ``utf-8-sig`` BOM 解析
- 统一的错误包装 ``UpstreamError``
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from typing import Any

import httpx

from ..config import SOURCE_NAMES, settings


class UpstreamError(RuntimeError):
    """上游不可用或返回异常结构。

    ``retryable`` 说明这个错误**值不值得重试**：

    * ``True`` —— 超时、网络错误、429、5xx：瞬时故障，退避重试有意义；
    * ``False`` —— 4xx（401/403/404…）、响应体结构不对、上游业务码拒绝
      （如京东详情 ``code 202 jd未授权``）：**重试多少次结果都一样**，
      重试只是白等 3 轮并放大风控风险。

    默认 ``True`` 是为了兼容"上游偶发返回非 JSON"这类瞬时情况；构造时按具体
    场景显式传 ``retryable=False`` 更准确。
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        payload: Any = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.payload = payload
        self.retryable = retryable


# --------------------------------------------------------------------------- #
# 限流器：保证对上游的最小请求间隔，避免触发风控
# --------------------------------------------------------------------------- #
class _RateLimiter:
    def __init__(self, min_interval: float) -> None:
        self._min_interval = max(0.0, min_interval)
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def acquire(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            wait = self._last + self._min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = loop.time()
            self._last = now


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class MaishouClient:
    """异步上游客户端，进程内复用一个 ``httpx.AsyncClient``。"""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._semaphore = asyncio.Semaphore(settings.upstream_concurrency)
        self._limiter = _RateLimiter(settings.upstream_min_interval)

    # -- 生命周期 ---------------------------------------------------------- #
    async def startup(self) -> None:
        if self._client is None or self._client.is_closed:
            timeout = httpx.Timeout(
                settings.upstream_timeout, connect=settings.upstream_connect_timeout
            )
            self._client = httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                headers={"Accept": "application/json", "Accept-Encoding": "gzip, deflate"},
            )

    async def shutdown(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            raise UpstreamError("上游客户端尚未初始化，请先在 startup 中创建")
        return self._client

    # -- 请求头 ------------------------------------------------------------ #
    def _app_headers(self) -> dict[str, str]:
        return {
            "User-Agent": settings.upstream_app_ua,
            "Referer": settings.upstream_referer,
            "openid": settings.upstream_openid,
            "version": settings.upstream_version,
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def _web_headers(self) -> dict[str, str]:
        return {
            "User-Agent": settings.upstream_web_ua,
            "Referer": settings.upstream_referer,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    # -- 通用请求 ---------------------------------------------------------- #
    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retries: int | None = None,
        timeout: float | None = None,
        bypass_gate: bool = False,
    ) -> dict[str, Any]:
        """发一次上游请求并返回解析后的 JSON。

        ``retries`` / ``timeout`` 是**按调用**覆盖默认策略的入口，供扇出使用：
        扇出把 7 家的超时风险压进同一个总预算里，所以每一家都必须更紧
        （见 ``settings.fanout_upstream_timeout`` / ``fanout_upstream_retries``），
        而 ``detail`` 等路径继续用全局的宽松值。传 ``None`` = 用全局配置。

        ``bypass_gate`` 供扇出路径使用：跳过**共用**的 ``self._semaphore``，由扇出
        自己的闸门限流。这样做的理由是一个具体的失效模式——共用的
        ``upstream_concurrency`` 默认 5，而扇出要"7 家一起发出"，两家会被压在门外
        排队；更糟的是队列前还有人（并发的 ``detail`` 请求也抢这 5 个名额），
        于是"7 家同时发出"退化成"7 家排成一列"，慢渠道吃掉的时间全落在总预算里。
        **出口速率仍由全局 ``_RateLimiter``（``upstream_min_interval``）兜住**，
        所以放宽的只是并发数，不是请求速率。
        """
        await self.startup()
        last_exc: Exception | None = None
        max_attempts = settings.upstream_retries if retries is None else max(1, retries)

        for attempt in range(1, max_attempts + 1):
            try:
                if bypass_gate:
                    await self._limiter.acquire()
                    response = await self.client.request(
                        method,
                        url,
                        headers=headers,
                        data=data,
                        json=json_body,
                        **({"timeout": timeout} if timeout is not None else {}),
                    )
                else:
                    async with self._semaphore:
                        await self._limiter.acquire()
                        response = await self.client.request(
                            method,
                            url,
                            headers=headers,
                            data=data,
                            json=json_body,
                            **({"timeout": timeout} if timeout is not None else {}),
                        )
                if response.status_code >= 500 or response.status_code == 429:
                    # 瞬时故障：值得退避重试
                    raise UpstreamError(
                        f"上游返回 {response.status_code}",
                        status=response.status_code,
                        payload=response.text[:500],
                    )
                if response.status_code >= 400:
                    # 4xx：401/403/404 这类重试多少次都一样，只会白等并把请求量放大
                    raise UpstreamError(
                        f"上游返回 {response.status_code}",
                        status=response.status_code,
                        payload=response.text[:500],
                        retryable=False,
                    )
                # 上游有时返回带 BOM 的 JSON
                text = response.content.decode("utf-8-sig", errors="replace")
                try:
                    payload = json.loads(text)
                except ValueError as exc:
                    raise UpstreamError(
                        "上游返回非 JSON 内容", status=response.status_code, payload=text[:500]
                    ) from exc
                if not isinstance(payload, dict):
                    raise UpstreamError(
                        "上游返回顶层结构不是对象",
                        status=response.status_code,
                        payload=str(payload)[:500],
                        retryable=False,
                    )
                # 上游的**业务错误码**：HTTP 200 但 code != 200（实测京东详情返回
                # ``{"status":"error","code":202,"message":"jd未授权","data":null}``）。
                # 这是确定性拒绝，重试无意义——而且要**立即**报错，不能让它一路走到
                # 上层把 ``data: null`` 当成"上游没数据"。
                code = payload.get("code")
                if code not in (None, 200, "200", 0, "0"):
                    raise UpstreamError(
                        f"上游业务码 {code}：{payload.get('message') or '未提供原因'}",
                        status=response.status_code,
                        payload=text[:500],
                        retryable=False,
                    )
                return payload
            except (httpx.TimeoutException, httpx.TransportError, UpstreamError) as exc:
                last_exc = exc
                if isinstance(exc, UpstreamError) and not exc.retryable:
                    # 确定性失败：第一次就停，不退避也不重试
                    break
                if attempt >= max_attempts:
                    break
                # 指数退避 + 抖动，避免重试风暴
                delay = settings.upstream_backoff * (2 ** (attempt - 1))
                await asyncio.sleep(delay + random.uniform(0, delay * 0.3))

        if isinstance(last_exc, UpstreamError):
            raise last_exc
        raise UpstreamError(f"上游请求失败: {last_exc}")

    # -- 业务方法 ---------------------------------------------------------- #
    async def search(
        self,
        keyword: str,
        source: int = 0,
        page: int = 1,
        *,
        retries: int | None = None,
        timeout: float | None = None,
        bypass_gate: bool = False,
    ) -> list[dict[str, Any]]:
        """搜索商品，返回原始行列表（上游 ``data`` 字段）。

        ``retries`` / ``timeout`` / ``bypass_gate`` 透传给 ``_request_json``：
        扇出路径传紧的超时、更少的重试并跳过共用闸门（自己带闸门），
        其它路径不传、沿用全局配置。
        """
        payload = await self._request_json(
            "POST",
            settings.upstream_search_url,
            headers=self._app_headers(),
            data={
                "isCoupon": 0,
                "keyword": str(keyword),
                "openid": settings.upstream_openid,
                "order": "desc",
                "page": int(page),
                "pddListId": "",
                "sort": "",
                "sourceType": str(source),
                "user_id": "",
            },
            retries=retries,
            timeout=timeout,
            bypass_gate=bypass_gate,
        )
        rows = payload.get("data")
        if isinstance(rows, dict):
            # 少数渠道把结果包在 data.list / data.items 里
            rows = rows.get("list") or rows.get("items") or []
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    async def detail(self, goods_id: str, source: int) -> dict[str, Any]:
        """商品详情（原始 data 对象）。"""
        payload = await self._request_json(
            "POST",
            settings.upstream_detail_url,
            headers=self._web_headers(),
            json_body={
                "goodsId": str(goods_id),
                "sourceType": str(source),
                "inviteCode": settings.upstream_invite_code,
                "supplierCode": "",
                "activityId": "",
                "isShare": "1",
                "token": "",
                "keyword": "",
                "usageScene": 5,
            },
        )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def target_url(self, goods_id: str, source: int) -> dict[str, Any]:
        """转链信息（真实购买链接 / 淘口令）。"""
        payload = await self._request_json(
            "POST",
            settings.upstream_target_url,
            headers=self._web_headers(),
            json_body={
                "goodsId": str(goods_id),
                "sourceType": str(source),
                "inviteCode": settings.upstream_invite_code,
                "supplierCode": "",
                "activityId": "",
                "isShare": "1",
                "token": "",
                "isDirectDetail": 0,
            },
        )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    # -- 清洗 -------------------------------------------------------------- #
    @staticmethod
    def clean_search_rows(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        """把上游原始行裁剪为统一结构，并计算券后到手价参考。

        ``limit`` 是**跨渠道合计**的上限，而上游是按相关度把各渠道结果交错
        返回的，所以截断会按渠道偏斜（实测「戴尔 PowerEdge R750」京东腿从
        20 条被砍到 2 条，纯原装行则整体落在头部之后）。调用方请给足
        ``settings.max_items_per_query``，不要指望在小 limit 下「采样」到全渠道。

        **只输出比价用得上的字段**：上游行里还有 ``commission``（本平台的推广
        佣金）、``commissionRate``、``provinceMoney``、``shopLogo`` 等几十个字段，
        它们既不参与比价，也不该出现在给采购用户的响应里，一律不落。
        """
        cleaned: list[dict[str, Any]] = []
        for raw in rows[:limit]:
            source = raw.get("sourceType")
            try:
                source_int = int(source)
            except (TypeError, ValueError):
                source_int = 0
            item = {
                "goodsId": str(raw.get("goodsId") or ""),
                "source": source_int,
                "platform": SOURCE_NAMES.get(source_int, f"渠道{source_int}"),
                "title": raw.get("title") or "",
                "shopName": raw.get("shopName") or "",
                "originalPrice": _to_float(raw.get("originalPrice")),
                "actualPrice": _to_float(raw.get("actualPrice")),
                "couponPrice": _to_float(raw.get("couponPrice")),
                "monthSales": _to_int(raw.get("monthSales")),
                "picUrl": raw.get("picUrl") or "",
            }
            item["coupon_desc"] = _coupon_desc(item)
            cleaned.append(item)
        return cleaned

    @staticmethod
    def clean_detail(
        goods_id: str,
        source: int,
        detail: dict[str, Any],
        target: dict[str, Any],
    ) -> dict[str, Any]:
        """解析详情：购买链接、淘口令。

        **不保留上游原始结构**（``raw_detail`` / ``raw_target``）：detail 有 69~70
        个字段，客户端一个都用不上，而其中 ``commission``（推广佣金）、``shopLogo``、
        ``supplierCode`` 之类更不该外流。留一行日志即可，不要随响应出去。

        ``pic_url`` 保留在结构里，但**调用方（detail 路由）会把它 pop 掉**：它现在
        只作为服务端缩略图探测的输入，不再随响应出去（客户端拿它没有任何用处，
        少了这个字段，"退回原图"也就结构性不可能发生了）。
        """
        title = detail.get("title") or ""
        blob = title + " " + str(detail.get("description") or "") + " " + str(
            detail.get("shopName") or ""
        )
        return {
            "goodsId": str(goods_id),
            "source": int(source),
            "platform": SOURCE_NAMES.get(int(source), f"渠道{source}"),
            "title": title,
            "shopName": detail.get("shopName") or "",
            "buy_url": target.get("appUrl") or target.get("schemaUrl") or "",
            "coupon_code": target.get("kl") or "",
            "original_price": _to_float(
                detail.get("originalPrice") or detail.get("reservePrice")
            ),
            "actual_price": _to_float(
                detail.get("actualPrice") or detail.get("zkFinalPrice")
            ),
            "coupon_price": _to_float(detail.get("couponPrice")),
            "month_sales": _to_int(detail.get("monthSales") or detail.get("volume")),
            "pic_url": detail.get("picUrl") or detail.get("pictUrl") or "",
            "invoice": parse_invoice(blob),
            "warranty": parse_warranty(blob),
        }


def _to_float(value: Any) -> float | None:
    if value in (None, "", "null"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number <= 0 else round(number, 2)


def _to_int(value: Any) -> int | None:
    if value in (None, "", "null"):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _coupon_desc(item: dict[str, Any]) -> str:
    original = item.get("originalPrice")
    actual = item.get("actualPrice")
    if original and actual and original > actual:
        return f"原价 ¥{original}，券后 ¥{actual}，省 ¥{round(original - actual, 2)}"
    return ""


# --------------------------------------------------------------------------- #
# 专票 / 质保解析
# --------------------------------------------------------------------------- #
INVOICE_SIGNALS = ("增值税专用发票", "专票", "可开专票", "开具专票", "增值税发票", "13%专票")
INVOICE_NEGATIVE = ("不开发票", "不开专票", "无发票", "仅开普票", "普通发票")

#: 质保说明：先抓「质保类型 + 期限」，期限缺失时也能给出类型
WARRANTY_RE = re.compile(
    r"(全国联保|整机质保|整机保修|质保|保修|上门服务|上门安装|以换代修|三包)"
    r"\s*[:：]?\s*(\d{1,3}\s*(?:年|个月|月))?"
)


def parse_invoice(text: str) -> dict[str, Any]:
    """解析增值税专用发票开具能力。

    只在有明确信号词时给出 ``supported``；仅出现"发票"而无法判断类型时返回
    ``None``，由客户端如实标注"专票未标注"，不得默认按支持处理。

    注意：上游详情接口**不提供开票资质字段**。实测扫描 detail 全部 69~70 个
    字段（京东/拼多多/天猫）均无「发票/专票/质保/保修/联保/三包」信号，``desc``
    是标题回显、``shopInfo`` 恒为空数组。所以这里喂进来的 ``blob`` 只是标题+
    店铺名的拼接，本函数对真实数据**必然**落在「未标注」分支——它的价值在于
    一旦上游补上该字段就能立即生效，以及宿主 AI 拿到合成文本时的行为可测
    （见 tests/test_detail.py 的 TestInvoiceParsing）。
    """
    blob = text or ""
    for neg in INVOICE_NEGATIVE:
        if neg in blob:
            return {"supported": False, "evidence": neg, "confidence": "high"}
    for sig in INVOICE_SIGNALS:
        if sig in blob:
            return {"supported": True, "evidence": sig, "confidence": "high"}
    if "发票" in blob:
        return {
            "supported": None,
            "evidence": "标题/详情提及发票但未明确类型",
            "confidence": "low",
        }
    return {
        "supported": None,
        "evidence": "上游详情接口未提供开票资质字段（已扫描全部返回字段）",
        "confidence": "none",
    }


def parse_warranty(text: str) -> dict[str, Any]:
    """解析商家质保说明，返回质保类型与期限。"""
    match = WARRANTY_RE.search(text or "")
    if not match:
        return {"text": "未标注", "term": None, "kind": None, "confidence": "none"}
    term = (match.group(2) or "").strip().replace(" ", "")
    return {
        "text": match.group(0).strip(),
        "term": term or None,
        "kind": match.group(1),
        "confidence": "high",
    }


#: 进程内单例
maishou = MaishouClient()
