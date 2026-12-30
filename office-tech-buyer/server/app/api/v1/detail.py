"""详情路由：解析真实购买链接、淘口令，并顺带产出可直接渲染的商品缩略图。

缩略图（``data.preview``）为什么在这里而不另开接口：客户端**本来就要为每一行要渲染
的商品调详情**（不调就没有购买链接）。校验挂在这一步，只探"这次真会显示的那几行"，
而不是 ``search`` 回来的 40×3 条——按答案量算省掉一个数量级的无效探测。

**一条硬契约：图片相关的任何失败都不能影响 ``buy_url`` / ``coupon_code``**。链接是
用户下一步就要点的东西；少一列图只是少一列图。因此这里：
- 超长／超限的 ``pic_url`` 不靠路由层 ``max_length`` 卡（那会 422），而在业务层降级；
- 三次外部调用（detail / target / 缩略图探测）彼此独立，用 ``gather`` 并发；
- 探测的任何异常都被捕获降级，绝不冒泡成 500。

**两个入口，共用同一段逐条逻辑**：

- ``POST /detail/batch``（**客户端唯一该用的**）：一次提交最多 ``_MAX_BATCH_ITEMS`` 行，
  服务端按 ``detail_batch_concurrency`` 并发处理。存在的理由不是"少几次往返"——
  而是宿主 AI 每调一次工具就要停下推理一轮，逐行调用会把一次问答拖成 N 轮；
  批量把 N 轮压成 1 轮。
- ``GET /detail``（**兼容保留**）：一次一行，行为与历史版本完全一致（既有测试与
  外部调用方仍依赖它）。skill 端已不再使用它，见 ``skill/scripts/main.py``。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ...config import SOURCE_NAMES, settings
from ...services.maishou88 import UpstreamError, maishou
from ...services.preview import preview_probe, snap_width

logger = logging.getLogger(__name__)

router = APIRouter(tags=["detail"])

#: 单次批量的行数上限。
#:
#: 取 20 而不是"先给大点以后再说"：这是**一次回答里真会渲染的行数**量级（表格一屏），
#: 而每行要打 2 个上游接口 + 1 次 CDN 探测。上限越大，一次请求能撬动的出口流量越大，
#: 上游风控与 CDN 封禁的风险也越集中。超过请由调用方自行分批。
_MAX_BATCH_ITEMS = 20


def _allowed_widths() -> list[int]:
    """允许的 ``preview_width`` 取值；配置为空时退回缺省值，避免把接口关死。"""
    return settings.preview_widths or [settings.preview_width]


def _resolve_width(requested: int | None) -> int:
    """把请求的边长定成一个**实际可用**的值；离谱的请求抛 400。

    支持集是服务端实测出来的（各 CDN 接受度不同），调用方不该背这张表。所以：
    - 缺省 → ``preview_width``（24 ≈ 一行文字高，本 skill 的表格模板里正好）；
    - 在支持集里 → 按请求来；
    - 不在集里但在合理范围内（如 28/44/56）→ **就近吸附**（见 ``preview.snap_width``），
      并在响应里如实回报实际尺寸；
    - 超出合理范围（1px / 100000px）→ 400，不做吸附。
    """
    if requested is None:
        return settings.preview_width
    snapped = snap_width(requested, _allowed_widths())
    if snapped is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"preview_width={requested} 超出支持范围（{settings.preview_width_min}~"
                f"{settings.preview_width_max}）；可选值："
                + "、".join(str(w) for w in _allowed_widths())
            ),
        )
    return snapped


async def _load_detail(goods_id: str, source: int) -> tuple[dict[str, Any], list[str]]:
    """拉上游详情；失败不抛，只返回一条 warning（**不影响转链与缩略图**）。"""
    try:
        return await maishou.detail(goods_id, source), []
    except UpstreamError as exc:
        return {}, [f"详情接口调用失败：{exc.message}"]


async def _load_target(goods_id: str, source: int) -> tuple[dict[str, Any], list[str]]:
    """拉上游转链；失败不抛，只返回一条 warning。"""
    try:
        return await maishou.target_url(goods_id, source), []
    except UpstreamError as exc:
        return {}, [f"转链接口调用失败：{exc.message}"]


async def _safe_preview(pic_url: str, width: int) -> tuple[dict[str, Any] | None, str | None]:
    """探测缩略图；**任何异常都降级为"没有图"**，绝不冒泡。

    探测是旁路：它失败只该让这一行少一列图。若不兜住，一次探测异常会把整个
    ``detail`` 打成 500，用户连购买链接都拿不到——那正是本接口最该避免的结果。
    """
    try:
        return await preview_probe.build_preview(pic_url, width)
    except Exception as exc:  # noqa: BLE001 — 旁路失败绝不影响主路径
        logger.warning("缩略图探测异常，已降级为无图：%s", exc)
        return None, "probe_error"


async def _resolve_row(
    goods_id: str, source: int, pic_url: str | None, width: int
    ) -> tuple[dict[str, Any], dict[str, Any]]:
    """处理**一行**商品，返回 ``(响应体, 日志用的业务字段)``。

    单条 ``GET /detail`` 与 ``POST /detail/batch`` 共用这一段，两者的返回值形状
    完全一致（批量只是把它包进数组）——这样两处契约不会各自漂移。

    调用方必须保证 ``width`` 已经过 ``_resolve_width`` 解析；批量的宽度是**整批
    统一**的，不在这里逐行解析（逐行不同的宽度会让表格行高参差，正是要避免的）。
    """
    warnings: list[str] = []

    # 三次外部调用**并发**。三者互相独立：
    #   * ``maishou.detail`` 与 ``maishou.target_url`` 各打一个上游接口；
    #   * 缩略图探测只依赖调用方传入的 ``pic_url``（京东等未授权渠道，上游 detail
    #     压根不给图片地址），**不依赖前两者的结果**。
    # 串行的话最坏情况是「15s 上游超时 + 15s + 3s 探测」全叠在一起，用户白等。
    # 只有「调用方没传 pic_url、需要回退到上游 detail 里的地址」时才有依赖，
    # 那条分支在下面单独补一次探测（正常路径不会走到）。
    (detail_data, detail_warnings), (target_data, target_warnings), preview_pair = (
        await asyncio.gather(
            _load_detail(goods_id, source),
            _load_target(goods_id, source),
            _safe_preview((pic_url or "").strip(), width),
        )
    )
    warnings.extend(detail_warnings)
    warnings.extend(target_warnings)
    preview, preview_reason = preview_pair

    if not detail_data and not target_data:
        return (
            {
                "status": "UPSTREAM_ERROR",
                "goodsId": str(goods_id),
                "source": int(source),
                "platform": SOURCE_NAMES.get(int(source), f"渠道{source}"),
                "warnings": warnings or ["上游未返回任何数据"],
                "data": None,
            },
            {
                "upstream_error": True,
                "has_link": False,
                "has_preview": False,
                "warnings": len(warnings),
            },
        )

    cleaned = maishou.clean_detail(str(goods_id), int(source), detail_data, target_data)
    # ``pic_url`` 只作为探测输入，**不随响应出去**：它唯一的用途是"构造缩略图地址"，
    # 而这件事现在就发生在下面几行。客户端拿一个原图地址没有用处，少了这个字段，
    # "退回原图"也就结构性不可能发生了。
    upstream_pic_url = cleaned.pop("pic_url", "")

    # 图片地址有两个来源，**调用方传入的优先**：
    #   1. ``search`` 结果里的 ``items[].picUrl``（调用方通过 ``pic_url`` 参数回传）——
    #      上面已经并发探过了；
    #   2. 上游 ``detail`` 自己返回的 picUrl —— 只在调用方没传时才需要，这里补一次。
    # 两者都是**第三方上游数据**，同等不可信，走同一套白名单与校验。
    if preview is None and not (pic_url or "").strip() and upstream_pic_url:
        preview, preview_reason = await _safe_preview(upstream_pic_url, width)

    if preview is None:
        # 只给原因枚举，不回传探测目标（warnings 会进到用户可见的回答里）
        warnings.append(f"缩略图未取得（{preview_reason}），该行按纯文字展示")
    cleaned["preview"] = preview

    if not cleaned["buy_url"] and not cleaned["coupon_code"]:
        warnings.append(
            f"【{cleaned['platform']}】接口可能未授权绑定，或该商品已下架/暂不支持转链，"
            "暂时无法提取直达购买链接，请在回复中如实说明并退守展示已授权的平台。"
        )

    return (
        {
            "status": "OK",
            "goodsId": str(goods_id),
            "source": int(source),
            "platform": cleaned["platform"],
            # 上游未提供开票资质字段：实测扫描 detail 全部 69~70 个字段（京东/拼多多/天猫）
            # 均无「发票/专票/质保/保修/联保/三包」信号，故 invoice/warranty 恒定落在
            # 「未标注」分支。这里给出显式开关，让宿主 AI 能整列抑制而不是逐行写「未标注」。
            "invoice_data_available": False,
            "warnings": warnings,
            "data": cleaned,
        },
        {
            "has_link": bool(cleaned["buy_url"] or cleaned["coupon_code"]),
            "has_preview": preview is not None,
            "preview_reason": preview_reason,
            "warnings": len(warnings),
        },
    )


@router.get("/detail", summary="商品详情（单条，兼容保留）")
async def detail(
    request: Request,
    source: int = Query(..., ge=0, le=99, description="渠道来源，与 search 结果中的 source 一致"),
    id: str = Query(..., min_length=1, max_length=64, description="商品 ID (goodsId)"),
    pic_url: str | None = Query(
        None,
        description=(
            "**缩略图的输入**：把该行在 `search` 结果里的 `items[].picUrl` 原样传进来。"
            "必须传——部分渠道（实测**京东**）的详情接口未授权，上游 `detail` 返回 "
            "`code 202 jd未授权 / data: null`，服务端拿不到图片地址，不传就永远出不了缩略图。"
            "它是**第三方上游数据、属不可信输入**，服务端会过白名单与四道校验，"
            "不合格一律降级为纯文字。"
            "**长度不在这里设 ``max_length``**：超长会先被路由层判 422，用户连购买链接都"
            "拿不到——长度限制放在业务层（超限则跳过探测、该行纯文字）。"
        ),
    ),
    preview_width: int | None = Query(
        None,
        description=(
            "缩略图边长（px）。**调用方按行文字高度估一个统一值传进来**"
            "（24px≈一行文字高），服务端不管前端是谁。缺省取服务端配置 24。"
            "取值不在服务端的支持集里时会**就近吸附**（如 28→30、96→100），并在 "
            "`data.preview.width` 里回报**实际**尺寸；超出合理范围（16~320）才返回 400。"
        ),
    ),
) -> dict[str, Any]:
    """返回该 goodsId 的购买链接、淘口令，以及可直接写进表格的缩略图。

    - ``buy_url`` / ``coupon_code`` 来自上游转链接口；若渠道未授权绑定，``buy_url``
      会为空并在 ``warnings`` 中说明，客户端应如实告知用户。
    - ``data.preview`` 是**已通过像素校验**的缩略图地址（``{"url": ..., "width": ...}``），
      为 ``null`` 表示"这一行没有可用缩略图，请降级为纯文字"。
      **它是 best-effort 字段**：依赖一次可能超时/被拦的外部探测，同一 ``goodsId``
      两次调用的取值可以不同，调用方不应据此做缓存或断言。
    - **探测失败绝不影响 ``buy_url``**：图片取不到只是少一列图，链接是用户下一步就要
      点的东西，两者必须解耦（原实现两次上游调用也是"失败互不影响"）。
    - **尺寸由调用方按行文字高度估**：``preview_width`` 缺省 24（≈一行文字高）。
      **同一张表要统一用一个值**——混用会让行高参差。不在支持集里的值会**就近吸附**，
      实际用哪个尺寸在 ``data.preview.width`` 里回报：**按那个字段渲染/布局，不要按请求值**。
    """
    width = _resolve_width(preview_width)
    body, log_fields = await _resolve_row(id, int(source), pic_url, width)
    # 给 API 访问日志留上下文（中间件负责落盘）：哪一行商品被查、有没有拿到链接与图
    request.state.api_log = log_fields
    return body


# --------------------------------------------------------------------------- #
# 批量详情（客户端唯一该用的入口）
# --------------------------------------------------------------------------- #
class BatchItem(BaseModel):
    """批量里的一行：就是单条 ``GET /detail`` 的那三个查询参数。"""

    #: 与 ``search`` 结果中的 ``source`` 一致；``ge=0 le=99`` 沿用单条接口的宽校验
    source: int = Field(..., ge=0, le=99)
    id: str = Field(..., min_length=1, max_length=64)
    #: ``search`` 结果里的 ``items[].picUrl``，原样传入。同上：**故意可选**——
    #: 漏传只该让这一行没图。长度不在这里卡（见单条接口的同名参数说明）。
    pic_url: str | None = None


class BatchRequest(BaseModel):
    """批量请求体。

    ``items`` 的长度上限由 ``_MAX_BATCH_ITEMS`` 在路由层卡（``min_length=1`` 留给
    Pydantic 挡空数组，超上限则用 400 带上"请分批"的指引，比 422 的默认体友好）。
    """

    items: list[BatchItem] = Field(..., min_length=1)
    #: 整批统一的缩略图边长。**刻意不支持逐行不同宽度**：同一张表用一个值，
    #: 混用会让行高参差——这也是客户端契约里写死的要求。
    preview_width: int | None = None


@router.post("/detail/batch", summary="商品详情（批量，客户端唯一入口）")
async def detail_batch(request: Request, payload: BatchRequest) -> dict[str, Any]:
    """一次取回多行的购买链接、淘口令与缩略图。

    为什么要有这个接口：宿主 AI **每调一次工具就要停下推理一轮**。逐行调用会把一次
    问答拖成 N 轮往返（实测一次 15 行的回答在客户端侧花掉约 2 分钟，其中大部分是
    轮次之间的推理空隙，而不是这些请求本身）。批量把 N 轮压成 1 轮。

    **与单条 ``GET /detail`` 的契约差异只有三点**：

    1. 单行失败**绝不影响整批**：那一行返回 ``status: UPSTREAM_ERROR`` + ``data: null``，
       整批仍是 200。用户少一行的链接是小事，整批失败是大事。
    2. 缩略图宽度**整批统一**，实际值（吸附后）在顶层 ``preview_width`` 回报。
    3. 响应是数组：``results[i]`` 与单条响应体**完全同构**，客户端渲染逻辑一字不改。

    ``results`` 的**顺序与请求 ``items`` 一一对应**（内部并发不影响顺序），调用方可以
    按下标回填表格行，不必靠 ``goodsId`` 去比对。
    """
    if len(payload.items) > _MAX_BATCH_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"一次最多 {_MAX_BATCH_ITEMS} 行，收到 {len(payload.items)} 行。"
                "请由调用方分批提交——本接口刻意不做服务端分批，那样响应与请求就不再"
                "一一对应了。"
            ),
        )

    width = _resolve_width(payload.preview_width)

    # 这一层限的是"同时在飞的商品行数"，避免一次批量把连接池占满；
    # 每行**内部**的三次外部调用仍走 ``maishou`` / ``preview_probe`` 各自的信号量，
    # 那一层限的是对外出口的总速率。两层含义不同，都要有——否则一次 20 行的批量
    # 会同时撬动 40 个上游请求。
    gate = asyncio.Semaphore(max(1, settings.detail_batch_concurrency))

    async def run_one(item: BatchItem) -> tuple[dict[str, Any], dict[str, Any]]:
        async with gate:
            try:
                return await _resolve_row(item.id, int(item.source), item.pic_url, width)
            except Exception as exc:  # noqa: BLE001 — 单行异常绝不拖垮整批
                logger.exception("批量详情中的一行未处理异常 goodsId=%s", item.id)
                return (
                    {
                        "status": "INTERNAL_ERROR",
                        "goodsId": str(item.id),
                        "source": int(item.source),
                        "platform": SOURCE_NAMES.get(int(item.source), f"渠道{item.source}"),
                        "warnings": [f"该行处理失败：{type(exc).__name__}"],
                        "data": None,
                    },
                    {
                        "has_link": False,
                        "has_preview": False,
                        "preview_reason": "internal_error",
                        "warnings": 1,
                    },
                )

    rows = await asyncio.gather(*(run_one(item) for item in payload.items))
    bodies = [row[0] for row in rows]
    log_fields = [row[1] for row in rows]

    succeeded = sum(1 for body in bodies if body["status"] == "OK")
    failed = len(bodies) - succeeded
    previews = sum(1 for f in log_fields if f["has_preview"])

    # 日志字段改版：单条时代只有 has_link/has_preview/preview_reason 三个值，批量必须
    # 给**汇总**才有运维价值（哪一批整体拿不到图、失败率多少）。逐行明细不再写日志：
    # 一次 20 行会让单行膨胀且无法聚合。旧字段保留成"汇总意义上的等价物"，免得既有的
    # 日志分析脚本断掉。
    request.state.api_log = {
        "count": len(bodies),
        "succeeded": succeeded,
        "failed": failed,
        "has_link": succeeded > 0,           # 兼容旧字段：只要有任一行成功
        "has_preview": previews > 0,         # 兼容旧字段：只要有任一行有图
        "preview_reason": (
            None if previews == len(bodies)
            else "partial" if previews > 0
            else "all_missing"
        ),
        "warnings": sum(f["warnings"] for f in log_fields),
        # 上游错误单独计数：UPSTREAM_ERROR（上游挂了）与"渠道未授权、没有链接"
        # 是两种不同故障，混在 failed 里会让运维看不出到底是哪种。
        "upstream_error": sum(1 for f in log_fields if f.get("upstream_error")),
    }

    return {
        "status": "OK",
        "preview_width": width,
        "count": len(bodies),
        "succeeded": succeeded,
        "failed": failed,
        "results": bodies,
    }
