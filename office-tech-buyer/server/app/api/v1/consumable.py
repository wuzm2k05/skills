"""耗材运维路由：未命中关键词统计、映射表热重载与 API 访问日志。

比价流程不经过本模块 —— 耗材由 `/search` 基于设备型号自动并发带出（命中映射表时），
或由宿主 AI 按「品牌 + 产品名 + 耗材类别词」再搜一轮（未命中时，见
`references/answer-rules.md` 第 1 节的两轮兜底），两种方式都不需要先问映射表。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ...services import api_log
from ...services import category_engine as engine
from ...services.llm_engine import llm_engine

router = APIRouter(tags=["consumable"])


@router.get("/consumable/unmatched", summary="未命中关键词统计（运维用）")
async def unmatched(limit: int = Query(200, ge=1, le=5000)) -> dict[str, Any]:
    """查看未命中关键词统计，用于评估映射表缺口并优先补齐高频机型。

    只返回统计结果，**不回传日志原文**：原始日志行里带着调用方 IP、内部时间戳与
    日志格式，属于服务端运维数据，没有交给客户端调用的理由。要看原文请直接读
    ``logs/unmatched.log``（路径见 ``/health``）。

    ``limit`` 仅为兼容旧调用方保留，不再影响返回内容。
    """
    stats = engine.unmatched_stats()
    return {
        "stats": {
            "total": stats["total"],
            "unique": stats["unique"],
            "top_keywords": stats["top_keywords"],
        }
    }


@router.post("/consumable/reload", summary="热重载映射表（运维用）")
async def reload_mappings() -> dict[str, Any]:
    """修改 data/*.json 后无需重启服务即可生效。"""
    engine.TABLES.reload()
    return {
        "status": "OK",
        "counts": {
            "consumables": len(engine.TABLES.consumables),
            "server_hardware": len(engine.TABLES.server_hardware),
            "paper_spec": len(engine.TABLES.paper_spec),
        },
    }


@router.post("/consumable/llm-update", summary="利用 LLM 智能补齐映射表（智能化运维）")
async def llm_update() -> dict[str, Any]:
    """分析未命中日志并自动更新映射表。"""
    return await llm_engine.analyze_and_update()


# --------------------------------------------------------------------------- #
# API 访问日志（运维）：回看用户都查询了什么
# --------------------------------------------------------------------------- #
# 下面两个是 **同步 ``def``** 而不是 ``async def``，这一点是有意的：
# FastAPI 会把同步路由放到线程池执行，而这两个接口内部是**同步的**文件读取
# （读多片日志、最多解析 20 万行 JSON、正则全扫）。写成 ``async def`` 就会在
# 事件循环里跑，把整个服务卡住——并发请求全部排队，正是"一个运维查询拖垮线上"。
# 不要因为"看起来该是异步的"而把它们改回去。
@router.get("/ops/api-log/stats", summary="API 访问日志统计（运维用）")
def api_log_stats() -> dict[str, Any]:
    """返回调用量、按接口/状态/天的分布、Top 查询词与独立 IP 数。

    **只回聚合结果**，不含调用方 IP 列表与逐条原文——后者属服务端运维数据，
    没有交给调用方看的理由。要看原文请直接读 ``logs/api.log``（路径见本响应的
    ``log_path`` 或 ``/health``）；日志是 JSON Lines，每行一个对象，``jq``/``grep``
    直接可用。

    关键词按**用户原文**统计（不做归一化），所以这里能直接看出大家是怎么描述自己
    要找的东西——这正是补齐映射表、改进"两轮兜底"的第一手依据。
    """
    return {"stats": api_log.stats()}


@router.get("/ops/api-log/search", summary="按关键词/商品 ID 检索调用记录（运维用）")
def api_log_search(
    q: str = Query(..., min_length=1, max_length=200, description="按子串匹配查询词或商品 ID"),
    limit: int = Query(200, ge=1, le=2000),
) -> dict[str, Any]:
    """排查"某个型号都被谁查过、查到了什么"时用。

    返回的行**已做脱敏**：只给时间、关键词、渠道、命中情况，**不回**调用方 IP 与 UA。
    只扫最近若干行（``api_log.SEARCH_SCAN_LINES``），不翻整个历史。
    """
    hits = api_log.search_keywords(q, limit=limit)
    return {"query": q, "count": len(hits), "hits": hits}
