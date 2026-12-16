"""耗材运维路由：未命中关键词统计与映射表热重载。

比价流程不经过本模块 —— 耗材由 `/search` 基于设备型号自动并发带出（命中映射表时），
或由宿主 AI 按「品牌 + 产品名 + 耗材类别词」再搜一轮（未命中时，见
`references/answer-rules.md` 第 1 节的两轮兜底），两种方式都不需要先问映射表。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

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
