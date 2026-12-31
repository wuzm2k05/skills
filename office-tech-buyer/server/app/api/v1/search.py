"""搜索路由：品类识别 → 上游并发查询 → 统一结构输出。

本模块里有一条容易被忽略的**成本**约定：``source=0``（"全部"）过去只是把
``sourceType=0`` 透传给上游，而上游的默认池只有 1/2/3 三家——调用方为了让答案
可信，会自己写循环把 4/5/7/8 逐个补搜一遍（线上日志实测：同一个词被搜 8~10 次，
一次回答里 60~70% 的搜索调用是重复的）。现在由服务端的 ``_run_fanout`` 一次并发
查全部渠道再合并，把"调用方 7 次往返"换成"服务端 7 次并发上游请求"。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from ...config import SOURCE_NAMES, settings
from ...services import category_engine as engine
from ...services.maishou88 import UpstreamError, maishou
from ..deps import client_ip

router = APIRouter(tags=["search"])

#: 写进 API 访问日志的 ``query_keywords`` 上限。命中映射表时正常是 1~3 条
#: （主设备 + 原装耗材 + 兼容耗材），设上限只是防御性措施。
_MAX_LOGGED_KEYWORDS = 5


async def _run_query(
    keyword: str,
    source: int,
    page: int,
    limit: int,
    kind: str,
    label: str,
    *,
    retries: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """执行单条上游查询并清洗；上游异常被捕获为结果内的 ``error`` 字段。

    ``source=0`` 的**主查询**不走这里——它由 ``_run_fanout`` 并发查全部渠道再合并。
    其余情况（显式渠道、以及所有关联查询）就是一次直连，与历史行为一致。

    ``retries`` / ``timeout`` 供关联查询传"与扇出同档"的紧值（见调用处说明）。
    """
    try:
        rows = await maishou.search(
            keyword, source=source, page=page, retries=retries, timeout=timeout
        )
    except UpstreamError as exc:
        return {
            "keyword": keyword,
            "kind": kind,
            "label": label,
            "source": source,
            "page": page,
            "platform": SOURCE_NAMES.get(source, "全部"),
            "count": 0,
            "status": "UPSTREAM_ERROR",
            "error": exc.message,
            "channels": [],
            "items": [],
        }

    if not rows:
        return {
            "keyword": keyword,
            "kind": kind,
            "label": label,
            "source": source,
            "page": page,
            "platform": SOURCE_NAMES.get(source, "全部"),
            "count": 0,
            "status": "NO_RESULTS",
            "error": None,
            "channels": [],
            "items": [],
        }

    items = maishou.clean_search_rows(rows, limit)
    return {
        "keyword": keyword,
        "kind": kind,
        "label": label,
        "source": source,
        "page": page,
        "platform": SOURCE_NAMES.get(source, "全部"),
        "count": len(items),
        "status": "OK",
        "error": None,
        "channels": _channels_of(items),
        "items": items,
    }


# --------------------------------------------------------------------------- #
# 扇出：让 source=0（"全部"）真的查全部渠道
# --------------------------------------------------------------------------- #
async def _fanout_one(
    channel: int,
    keyword: str,
    page: int,
    gate: asyncio.Semaphore,
) -> tuple[int, list[dict[str, Any]] | None, str]:
    """查一个渠道。返回 ``(渠道号, items, 结局)``——**自己不抛异常**。

    ``结局`` 只有两种取值：

    - ``"ok"``：拿到了行（可能是空列表——那是上游如实说"没有"）；
    - ``"error"``：上游异常（含超时、5xx、业务码拒绝）。

    **超时不在这里判定**：单渠道的超时会被上游客户端收敛成 ``UpstreamError``
    （``"error"``），而"整体预算到点、这个渠道压根没回来"由 ``_run_fanout``
    根据任务是否完成来判定——这里看不到那个截止时间。
    """
    async with gate:
        try:
            rows = await maishou.search(
                keyword,
                source=channel,
                page=page,
                # 每家一次机会 + 更紧的单请求上限：7 家的超时风险要在同一个总预算内收口
                retries=settings.fanout_upstream_retries,
                timeout=settings.fanout_upstream_timeout,
                # 跳过共用闸门：否则 7 家会被 upstream_concurrency(=5) 压成队列，
                # "同时发出"名存实亡（出口速率仍由全局 _RateLimiter 兜住）
                bypass_gate=True,
            )
        except Exception:  # noqa: BLE001 — 单家失败绝不冒泡成整次失败
            return channel, None, "error"
        return channel, maishou.clean_search_rows(rows, settings.fanout_item_limit), "ok"


def _dedupe(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """跨渠道去重。返回 ``(去重后的行, 丢掉的行数)``。

    同一个商品在天猫与京东都会出现，不该在表格里占两行——而"各渠道并集"这个模型
    本身正是重复的来源，所以去重是扇出的必要环节。

    **键用 ``title + shopName`` 而不是 ``goodsId``**：实测同一个商品的 ``goodsId``
    每次调用都会变（对同一请求连发两次，``goodsId`` 交集 0/38，而标题 38/38 相同），
    拿它当身份会**完全失效**——去重一个也去不掉。

    **保留先到的**（按 ``fanout_channels`` 的顺序），不按价格重挑：幸存行的
    ``source`` / ``platform`` / ``goodsId`` / ``picUrl`` 必须是**同一件商品的一致身份**，
    客户端会拿这行的 ``(source, goodsId)`` 去调 ``detail-batch``。把别家更低的价
    嫁接到这一行上，会造出"平台列与购买链接互相矛盾"的记录——那正是
    ``answer-rules.md`` 第 5 节明令禁止的拼装。

    丢掉的条数要回报（``duplicates_removed``）：否则"某渠道的行全被去重掉"与
    "某渠道什么都没返回"在 ``channels_covered`` 上看起来一模一样。
    """
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        key = (str(item.get("title") or "").strip(), str(item.get("shopName") or "").strip())
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique, len(items) - len(unique)


async def _run_fanout(
    keyword: str,
    page: int,
    kind: str,
    label: str,
) -> dict[str, Any]:
    """并发查询 ``settings.fanout_channels`` 全部渠道，合并成**一条**查询结果。

    返回形状与 ``_run_query`` 完全一致，所以调用方（``queries[]`` / ``channels_covered``
    / 日志）都不需要为扇出改任何东西——``source`` 与 ``platform`` 仍如实报告
    "用户要的是全部"，实际覆盖范围由 ``channels``（照旧从数据推导）表达。

    超时语义（**这是本函数最要紧的部分**）：

    - 每家自己带 ``fanout_upstream_timeout`` 上限；
    - 整体再套一个 ``search_budget_seconds`` 墙钟预算，到点就**放弃尚未返回的渠道**
      并记进 ``uncovered_channels``，已拿到的照常返回。
    - 绝不因为一部分渠道慢/挂，就把整次查询变成失败——那会让"少覆盖几个渠道"
      升级成"查不了"，而前者用户还能用，后者不能。

    ``channels_attempted`` 给出**每个渠道本次的确切结局**（``OK`` / ``NO_RESULTS`` /
    ``UPSTREAM_ERROR`` / ``TIMEOUT``）。有这个账本才能区分三件性质完全不同的事：

    - 在 ``channels`` 里 → 有数据；
    - 在 ``channels_attempted`` 里但不在 ``channels``/``uncovered_channels`` 里 → 答了，但没有货
      （如苏宁/唯品会只有第 1 页，``page=2`` 时它们就是这一档）；
    - 在 ``uncovered_channels`` 里 → **本次没覆盖**（上游报错或预算到点），
      回答里必须如实说明"未覆盖"，不能说"没有这个商品"。

    只给 ``uncovered_channels`` 是不够的：一个渠道"答了但为空"与"压根没答"
    对用户的含义截然不同（前者可以说"该平台没有现货"，后者只能说"未覆盖"）。
    """
    channels = list(settings.fanout_channels)
    if not channels:
        # 渠道集为空：退回"一次直连"（即上游默认池），而不是返回空结果。
        # 注意 `_int_list` 对**空串**是退回默认值的，所以走到这里的只能是
        # 测试里的 `replace(settings, fanout_channels=[])` 这类显式构造——
        # 保留这条分支是为了让"渠道集为空"有一个**明确**的行为，而不是
        # 让 `gather` 拿到空任务集、静默返回一个空结果。
        return await _run_query(
            keyword=keyword, source=0, page=page, limit=settings.max_items_per_query,
            kind=kind, label=label,
        )

    # 扇出自己的闸门（**跳过**共用的 maishou._semaphore，见 _fanout_one 的说明）。
    # 默认取渠道数：7 家一起发出，慢渠道不会占着名额让后面的渠道排不上队。
    gate = asyncio.Semaphore(max(1, settings.fanout_concurrency))

    tasks = {
        asyncio.create_task(_fanout_one(channel, keyword, page, gate)): channel
        for channel in channels
    }
    # 用 ``asyncio.wait`` 而不是 ``asyncio.timeout`` + ``gather``：后者在预算到点时
    # 会取消**整个** gather，退出 except 时子任务处于"正在取消"状态，
    # ``t.result()`` 有抛 CancelledError 的风险；而 ``wait`` 从不取消，
    # 明确给出 done/pending 两堆，pending 的那批天然就是 TIMEOUT。
    done, pending = await asyncio.wait(
        tasks, timeout=settings.search_budget_seconds
    )
    timed_out_channels = sorted(tasks[t] for t in pending)
    for task in pending:
        task.cancel()

    items: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    # **按渠道号顺序**处理已完成的任务，而不是按完成先后。``asyncio.wait`` 返回的
    # ``done`` 是个 set，顺序不确定；而去重是"保留先到的那一行"——顺序不定就意味着
    # 同一款商品在两次请求里可能分别保留天猫的那行和京东的那行，**结果不可复现**，
    # 客户端拿到的 (source, goodsId) 也跟着变。渠道顺序是``fanout_channels``声明的
    # 稳定次序，用它保证"先到"有确定含义。
    for task in sorted(done, key=lambda t: tasks[t]):
        channel, rows, outcome = task.result()
        if outcome == "error":
            status = "UPSTREAM_ERROR"
        elif rows:
            status = "OK"
            items.extend(rows)
        else:
            status = "NO_RESULTS"
        attempts.append(
            {
                "source": channel,
                "platform": SOURCE_NAMES.get(channel, f"渠道{channel}"),
                "status": status,
                "count": len(rows or []),
            }
        )
    for channel in timed_out_channels:
        attempts.append(
            {
                "source": channel,
                "platform": SOURCE_NAMES.get(channel, f"渠道{channel}"),
                "status": "TIMEOUT",
                "count": 0,
            }
        )
    attempts.sort(key=lambda a: a["source"])

    # 未覆盖 = 报错或超时。**"答了但没货"不算未覆盖**——那是有结论的。
    failed_channels = [
        a["source"] for a in attempts if a["status"] in ("UPSTREAM_ERROR", "TIMEOUT")
    ]
    items, duplicates_removed = _dedupe(items)

    if not items:
        # 一家都没拿到货：区分"真的没有"与"压根没答上来"。
        # 有渠道没答上来时不能报 NO_RESULTS——那会让用户以为"这个商品全网没有"，
        # 而真相是"我们这次没查成"。上游错误与超时都归到 UPSTREAM_ERROR，
        # 让客户端看到的是一个失败信号（非零退出码），而不是一个空的成功结果。
        status = "NO_RESULTS" if not failed_channels else "UPSTREAM_ERROR"
        return {
            "keyword": keyword,
            "kind": kind,
            "label": label,
            "source": 0,
            "page": page,
            "platform": SOURCE_NAMES[0],
            "count": 0,
            "status": status,
            "error": (
                None if not failed_channels
                else f"扇出未取得任何结果：{len(failed_channels)} 个渠道未返回"
            ),
            "channels": [],
            "items": [],
            "fanout": True,
            "channels_attempted": attempts,
            "uncovered_channels": failed_channels,
            "duplicates_removed": duplicates_removed,
        }

    return {
        "keyword": keyword,
        "kind": kind,
        "label": label,
        "source": 0,
        "page": page,
        "platform": SOURCE_NAMES[0],
        "count": len(items),
        "status": "OK",
        "error": None,
        "channels": _channels_of(items),
        "items": items,
        # 扇出专有的三个字段。**非扇出的查询不带它们**——这样"这个键在不在"
        # 本身就是"这次扇出了没有"的信号，也不会污染既有客户的精确键集断言。
        "fanout": True,
        "channels_attempted": attempts,
        "uncovered_channels": failed_channels,
        "duplicates_removed": duplicates_removed,
    }


def _channels_of(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """统计一批结果实际来自哪些渠道（供宿主 AI 如实声明覆盖范围）。

    **覆盖范围只能由实际数据推导，不能由请求参数推导**：上游 ``sourceType=0``
    并不等于「全部渠道」——实测 8 个关键词 × 2 页的并集只有 1/2/3，苏宁/唯品会/
    抖音/快手零条。所以 ``source=0`` 必须由服务端扇出（见 ``_run_fanout``）补齐，
    而"这次到底覆盖了哪几家"永远从这个函数的结果读，不读请求参数。
    """
    counter: dict[int, int] = {}
    for item in items:
        source = int(item.get("source") or 0)
        counter[source] = counter.get(source, 0) + 1
    return [
        {
            "source": source,
            "platform": SOURCE_NAMES.get(source, f"渠道{source}"),
            "count": count,
        }
        for source, count in sorted(counter.items())
    ]


async def _primary_query(
    keyword: str,
    source: int,
    page: int,
    kind: str,
    label: str,
) -> dict[str, Any]:
    """跑**主查询**：``source=0`` 走扇出（并发查全部渠道再合并），否则一次直连。

    只对主查询做这个分流。关联查询（耗材/配件/纸品）**不扇出**——它们本来就只取
    第 1 页，且用户比价的主体是主设备；7 家 × 每条关联查询会让上游调用量翻三倍。
    """
    if source == 0:
        return await _run_fanout(keyword=keyword, page=page, kind=kind, label=label)
    return await _run_query(
        keyword=keyword,
        source=source,
        page=page,
        limit=settings.max_items_per_query,
        kind=kind,
        label=label,
    )


@router.get("/search", summary="办公设备/耗材全网比价搜索")
async def search(
    request: Request,
    keyword: str = Query(..., min_length=1, max_length=200, description="搜索关键词"),
    source: int = Query(0, ge=0, le=99, description="渠道 0:全部 1:淘宝/天猫 2:京东 3:拼多多"),
    page: int = Query(1, ge=1, description="页码，上限见 /meta 的 search.max_page"),
) -> dict[str, Any]:
    """全品类搜索入口。

    - ``source=0``（"全部"）**并发查询全部渠道再合并**（见 ``_run_fanout``）；
      上游的 ``sourceType=0`` 自身只覆盖 1/2/3，所以"全部"必须由服务端做到名副其实。
    - ``source=1..8``：只查该渠道，一次直连，与历史行为一致。
    - 命中映射表：并发查询「主设备 + 原装耗材 + 兼容耗材/扩展配件」，返回 ``matched: true``。
    - 未命中映射表：记录 ``logs/unmatched.log``，仅用原始关键词查询，返回 ``matched: false``，
      由客户端宿主 AI 按 ``references/answer-rules.md`` 第 1 节走两轮兜底
      （型号基线 → 读品牌/产品名 → 「品牌 + 产品名 + 耗材类别词」，第二轮不带型号）。
    """
    if page > settings.max_page:
        # 上限由配置下发（随 /meta），不在路由里硬编码——真实页深由各渠道决定
        raise HTTPException(
            status_code=400,
            detail=(
                f"page={page} 超出上限 {settings.max_page}（真实页深由各渠道决定，"
                "见 /api/v1/meta 的 search.max_page）"
            ),
        )

    ip = client_ip(request)
    match = engine.build_match(keyword)

    if not match.matched:
        # 落盘即可：日志行含调用方 IP 与内部时间戳，属于运维数据，不回给客户端
        engine.log_unmatched(keyword, ip, extra=f"source={source} page={page}")
        # 未命中：直接用原始关键词做基础搜索（source=0 时同样扇出）
        primary = await _primary_query(
            keyword=match.primary_keyword,
            source=source,
            page=page,
            kind="primary",
            label="原始关键词直搜",
        )
        enriched = _enrich_query(primary, match)
        # 给 API 访问日志留上下文（中间件负责落盘）：命中与否是最该看的一列
        request.state.api_log = {
            "matched": False,
            "category": match.category,
            "matched_by": match.matched_by or "none",
            "queries": 1,
            "count": enriched["count"],
            "channels": [c["source"] for c in _merge_channels([enriched])],
        }
        return {
            "matched": False,
            "keyword": keyword,
            "normalized_keyword": match.normalized,
            "category": match.category,
            "matched_by": match.matched_by,
            "clarify_questions": match.clarify_questions,
            "channels_covered": _merge_channels([enriched]),
            "hint": (
                "云端静态映射表未命中该设备，本次只是按原始关键词直搜的结果。请宿主 AI 走**两轮**"
                "兜底（详见 references/answer-rules.md 第 1 节）："
                "第 1 轮用设备型号做基线搜索（可带一个耗材类别词收窄，如「MRH152 滤芯」），"
                "从返回的 items[].title 里读出**品牌**与**产品名**；"
                "第 2 轮改用「品牌 + 产品名 + 耗材类别词」再调用本接口"
                "（如「小米 台式净饮机 滤芯」「惠普 多功能一体机 墨盒」）。"
                "⚠️ 第 2 轮**不要再带型号代码**：家电/数码品类的官方标题不写型号，"
                "带上它会把官方店铺整批挤掉（实测「小米 台式净饮机 滤芯」官方/自营 12 条，"
                "加回型号后 0 条）。耗材型号是搜出来的结果，不要凭设备型号推测；"
                "最终以 items[].attributes.supply_type / model_code 判断原装与兼容，"
                "并与本次主设备结果合并呈现。"
            ),
            # 未命中同样要补属性解析：补搜耗材时宿主 AI 靠 items[].attributes
            # 区分原装/兼容、读 model_code，缺了这一层就只能看到裸标题。
            "queries": [enriched],
        }

    # 命中：主查询 + 关联查询并发执行
    plan = match.plan(settings.max_related_queries)
    tasks = []
    for step in plan:
        # ``step["source"]`` 目前恒为 0（``plan()`` 从不设它），语义是"无覆盖"：
        # 非 0 才覆盖用户的 source。这个钩子是给**将来的定向关联查询**留的
        # （扇出不走这条——它是"主查询横跨全部渠道"，另一个维度）。
        resolved_source = step["source"] if step.get("source") not in (None, 0) else source
        # 主查询走 ``_primary_query``（source=0 时扇出）；关联查询一律 ``_run_query``
        # 直连，且恒取第 1 页——**扇出只作用于主查询**，7 家 × 每条关联查询会把上游
        # 调用量翻三倍，而耗材/配件只需"能买到"。
        if step["kind"] == "primary":
            tasks.append(
                _primary_query(
                    keyword=step["keyword"],
                    source=resolved_source,
                    page=page,
                    kind=step["kind"],
                    label=step["label"],
                )
            )
        else:
            # 关联查询不扇出，但**超时要与主查询同档**：主查询 30s 预算、关联查询
            # 却用全局的 15s × 3 重试 ≈ 46s，会让整次请求的最坏耗时由关联查询决定，
            # 把扇出的预算保护架空。
            tasks.append(
                _run_query(
                    keyword=step["keyword"],
                    source=resolved_source,
                    page=1,
                    limit=settings.max_items_per_query,
                    kind=step["kind"],
                    label=step["label"],
                    retries=settings.fanout_upstream_retries,
                    timeout=settings.fanout_upstream_timeout,
                )
            )
    queries = [_enrich_query(q, match) for q in await asyncio.gather(*tasks)]
    merged_channels = _merge_channels(queries)
    # 本次**未覆盖**的渠道（上游报错或超时）。逐条 query 各自带 ``uncovered_channels``，
    # 这里汇总一份，让运维不翻 ``queries[]`` 就能看出"这次有没有漏覆盖"——
    # 否则一次部分成功的扇出在日志里与一次全成功的扇出长得一模一样。
    uncovered = sorted(
        {
            channel
            for query in queries
            for channel in (query.get("uncovered_channels") or [])
        }
    )
    request.state.api_log = {
        "matched": True,
        "category": match.category,
        "matched_by": match.matched_by,
        "match_key": match.match_key,
        "queries": len(queries),
        "count": sum(q["count"] for q in queries),
        "channels": [c["source"] for c in merged_channels],
        "query_keywords": [q["keyword"] for q in queries][:_MAX_LOGGED_KEYWORDS],
        "failed_queries": sorted(
            {q["status"] for q in queries if q["status"] != "OK"}
        ),
        # 扇出部分失败时，"哪个渠道没覆盖"要能直接从这一行看出来
        "uncovered_channels": uncovered,
    }

    return {
        "matched": True,
        "keyword": keyword,
        "normalized_keyword": match.normalized,
        "category": match.category,
        "matched_by": match.matched_by,
        "match_key": match.match_key,
        "device_name": match.device_name,
        "attributes": match.attributes,
        "unit_calculation": match.unit_calculation,
        "unit_price_basis": match.unit_price_basis,
        "notes": match.notes,
        "clarify_questions": match.clarify_questions,
        "channels_covered": merged_channels,
        "queries": queries,
    }


def _merge_channels(queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """汇总本次所有查询实际覆盖到的渠道（去重后按 source 升序）。"""
    counter: dict[int, int] = {}
    for query in queries:
        for channel in query.get("channels") or []:
            source = int(channel["source"])
            counter[source] = counter.get(source, 0) + int(channel["count"])
    return [
        {
            "source": source,
            "platform": SOURCE_NAMES.get(source, f"渠道{source}"),
            "count": count,
        }
        for source, count in sorted(counter.items())
    ]


def _enrich_query(query: dict[str, Any], match: engine.MatchResult) -> dict[str, Any]:
    """为每条结果补充属性解析与单价换算（纸品/文具才有实际折算）。"""
    if not query.get("items"):
        return query
    query = dict(query)
    query["items"] = [engine.enrich_item(item, match) for item in query["items"]]
    return query
