"""FastAPI 主入口。

启动方式::

    # 开发
    uv run uvicorn app.main:app --host 0.0.0.0 --port 11443 --reload

    # 或直接运行
    uv run python -m app.main

端口默认 11443（见 ``config.py`` 的 ``Settings.port``），由 ``PORT`` 环境变量覆盖。

云端部署时建议置于 Nginx / SLB 之后，并开启 ``OFFICE_BUYER_TRUST_FORWARDED_FOR=1``，
以便未命中日志与 API 访问日志记录到真实客户端 IP。
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api.v1 import router as v1_router
from .config import SOURCE_NAMES, settings
from .services import api_log
from .services import category_engine as engine
from .services import feedback_log
from .services.maishou88 import UpstreamError, maishou
from .services.preview import preview_probe

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("office-tech-buyer")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动时预热映射表与日志目录，关闭时释放上游连接。"""
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine.TABLES.load(force=True)
    logger.info(
        "映射表已加载：打印机耗材 %d 条 / 服务器配件 %d 条 / 纸品文具 %d 条",
        len(engine.TABLES.consumables),
        len(engine.TABLES.server_hardware),
        len(engine.TABLES.paper_spec),
    )
    logger.info("未命中日志：%s", settings.unmatched_log)
    if settings.api_log_enabled:
        logger.info("API 访问日志：%s", settings.api_log)
    else:
        logger.info("API 访问日志：已关闭（OFFICE_BUYER_API_LOG_ENABLED=0）")
    # 反馈日志：**启动时就要让运维知道它在哪、开没开**。它装的是用户侧文本，
    # 而权限、备份、清理策略都跟着路径走——不问一句就没人会去设。
    if settings.feedback_enabled:
        logger.info("反馈日志：%s（只写不读，无读取端点）", settings.feedback_log)
    else:
        logger.info("反馈日志：已关闭（OFFICE_BUYER_FEEDBACK_ENABLED=0）")
    await maishou.startup()
    await preview_probe.startup()
    try:
        yield
    finally:
        await preview_probe.shutdown()
        await maishou.shutdown()
        logger.info("上游连接与缩略图探测器已关闭")


app = FastAPI(
    title="办公设备易采买 云端服务",
    description=(
        "为 WorkBuddy「办公设备易采买」技能提供后端能力：全品类比价搜索、"
        "设备-耗材/配件映射、专票与质保解析，以及未命中关键词日志记录。"
    ),
    version=settings.app_version,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    # ``allow_origins=["*"] + allow_credentials=True`` 违反 CORS 规范：Starlette 会
    # 回显请求的 Origin 并允许携带凭据，等于对任意站点开放带凭据的跨域访问。
    # 本服务的调用方是脚本与宿主后端（不用 Cookie / 不带凭据），所以默认关掉。
    # 真需要带凭据时请**同时**把 ``OFFICE_BUYER_CORS_ORIGINS`` 收窄成显式白名单。
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(v1_router, prefix=settings.api_prefix)


# --------------------------------------------------------------------------- #
# API 访问日志中间件
# --------------------------------------------------------------------------- #
#: 不记日志的路径（健康检查、文档、静态资源会被高频轮询，记了只会淹没真实查询）
_LOG_SKIP_PATHS = frozenset({"/", "/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico"})


@app.middleware("http")
async def api_access_log(request: Request, call_next: Any) -> Any:
    """把每一次 API 调用写成一行 JSON（``logs/api.log``），便于回头查看用户查了什么。

    几个刻意的取舍：

    - **只记查询参数，不记请求体**：本服务确实有带 body 的接口（``detail/batch``、
      ``feedback``），而 body 里可能出现**用户侧文本**（尤其是 ``feedback.summary``）。
      记 body 只会新增隐私面，没有信息量，所以这里一律不记——这也是"反馈正文不会被
      抄进 ``api.log``"的机制所在，改动这段前请先想清楚这一点。
    - **``/health``、``/docs`` 等跳过**：它们会被探活与浏览器高频轮询，记了等于噪声。
    - **统一在中间件里测耗时**：``search`` 内部是并发多查询、``detail`` 还带缩略图
      探测，只有在这一层才能量到用户真正感知的时长。
    - **路由可以补充字段**：在中间件结束前把 ``request.state.api_log`` 交给它
      （例如 ``matched`` / ``count`` / ``queries``），中间件负责合并且**一个字段
      都不少地**记下来。
    - **失败也要记**：上游异常、参数校验失败同样是一行（``status`` 能区分），
      否则"用户查了什么但没查到"恰恰是最该看的部分。异常路径统一记 500。
    - **日志自身的异常一律吞掉**：监控不能成为故障源。
    """
    if not settings.api_log_enabled or request.url.path in _LOG_SKIP_PATHS:
        return await call_next(request)

    started = time.monotonic()
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        elapsed = (time.monotonic() - started) * 1000
        _write(request, status=500, elapsed=elapsed)
        raise

    elapsed = (time.monotonic() - started) * 1000
    _write(request, status=status, elapsed=elapsed)
    return response


def _write(request: Request, *, status: int, elapsed: float) -> None:
    extra = getattr(request.state, "api_log", None)
    try:
        api_log.record(
            request,
            status=status,
            duration_ms=elapsed,
            extra=extra if isinstance(extra, dict) else None,
        )
    except Exception:  # noqa: BLE001 — 监控绝不能影响请求
        logger.exception("写 API 访问日志失败")


# --------------------------------------------------------------------------- #
# 全局异常处理：任何异常都以统一 JSON 结构返回，客户端无需处理 HTML 错误页
# --------------------------------------------------------------------------- #
@app.exception_handler(UpstreamError)
async def upstream_error_handler(request: Request, exc: UpstreamError) -> JSONResponse:
    """上游异常的对外响应：只给结论，不回上游原文。

    ``exc.payload`` 里是上游的响应体片段（可能是 HTML 错误页或内部 JSON），
    它对我们排查有用、对客户端没用，所以只写进服务端日志。客户端拿到的
    ``message`` 已足够判断"这次调用失败"并据此重试或告知用户。
    """
    logger.warning(
        "上游异常 %s: %s | 上游状态=%s | 响应片段=%s",
        request.url.path,
        exc.message,
        exc.status,
        (exc.payload or "")[:500],
    )
    return JSONResponse(
        status_code=502,
        content={
            "status": "UPSTREAM_ERROR",
            "message": exc.message,
        },
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("未处理异常 %s", request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "status": "INTERNAL_ERROR",
            "message": "服务内部错误，请稍后重试；详细堆栈已写入服务端日志。",
        },
    )


# --------------------------------------------------------------------------- #
# 基础端点
# --------------------------------------------------------------------------- #
@app.get("/", summary="服务信息")
async def root() -> dict[str, Any]:
    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "endpoints": [
            f"{settings.api_prefix}/meta",
            f"{settings.api_prefix}/search?keyword=惠普 M126a&source=0&page=1",
            # ``/detail`` 是遗留的单条接口：技能端已经删掉它（避免 LLM 逐行调用把一次
            # 问答拖到分钟级），但服务端保留以兼容尚未升级的客户端，所以仍然列出来。
            f"{settings.api_prefix}/detail?source=2&id=123456789",
            f"{settings.api_prefix}/detail/batch",
            f"{settings.api_prefix}/feedback",
            f"{settings.api_prefix}/consumable/unmatched",
            f"{settings.api_prefix}/consumable/reload",
            f"{settings.api_prefix}/consumable/llm-update",
            f"{settings.api_prefix}/ops/api-log/stats",
            f"{settings.api_prefix}/ops/api-log/search?q=惠普",
        ],
        "sources": SOURCE_NAMES,
    }


@app.get(f"{settings.api_prefix}/meta", summary="服务能力元数据（调用方据此适配）")
async def meta() -> dict[str, Any]:
    """下发**平台知识**，让调用方不必把它抄进自己的代码。

    调用方（WorkBuddy / 豆包 / …）启动时读一次，就知道本服务支持哪些取值、缺省是多少。
    **不该让每个调用方各维护一份副本**——各 CDN 的接受度并不一样
    （实测 alicdn 拒 28/44/56/192/256/512，其余三家任意值都认），
    抄一份必然过期，而过期的名单会把本来能出的图拒掉。

    只回**能力**，不回任何运维数据（日志路径、映射表条数之类不在这里）。
    """
    from .services.preview import snap_width  # 局部导入，避免与 main 的导入顺序纠缠

    widths = sorted(settings.preview_widths or [settings.preview_width])
    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "api_prefix": settings.api_prefix,
        # 渠道表：渲染"平台"列时要用，别再自己抄一份
        "sources": SOURCE_NAMES,
        "preview": {
            "default_width": settings.preview_width,
            "supported_widths": widths,
            "min_width": settings.preview_width_min,
            "max_width": settings.preview_width_max,
            # 传了不在 supported_widths 里的值时会就近吸附；这里把映射也给出，
            # 免得调用方自己算一套（吸附在服务端是权威的，前端算可能不一致）
            "snap_examples": {
                width: snap_width(width, widths)
                for width in (28, 44, 56, 96, 150, 192, 256, 512)
                if snap_width(width, widths) is not None
            },
            "notes": (
                "宽度由调用方按行文字高度估一个统一值传进来（24px≈一行文字高），"
                "同一张表要用同一个值。不在 supported_widths 里的值会就近吸附，"
                "实际尺寸在 data.preview.width 里回报——按那个字段渲染/布局，不要按请求值。"
            ),
        },
        "detail": {
            # 这一行的 picUrl 必须回传，否则部分渠道（实测京东）出不了图
            "required_params": ["source", "id"],
            "pic_url_required_for_preview": True,
        },
        "search": {
            # 页码上限由服务端持有（`settings.max_page`），别再让调用方抄一份 50
            "max_page": settings.max_page,
            # page 的语义（机器可读）：第 N 页 = 各渠道各取第 N 页的并集。
            # 上游 sourceType=0 没有真正的第 2 页，所以这个语义是服务端定义的。
            "page_semantics": "each_channel_nth_page",
            # 上游 sourceType=0 的默认池：只有这三家。调用方据此知道"为什么需要扇出"
            "default_channels": [1, 2, 3],
            "fanout": {
                "enabled": bool(settings.fanout_channels),
                "channels": [
                    {"value": channel, "label": SOURCE_NAMES.get(channel, f"渠道{channel}")}
                    for channel in settings.fanout_channels
                ],
                "item_limit_per_channel": settings.fanout_item_limit,
                "budget_seconds": settings.search_budget_seconds,
                "request_timeout_seconds": settings.fanout_upstream_timeout,
                "retries": settings.fanout_upstream_retries,
                # 客户端据此决定"未覆盖"要怎么措辞；四种结局的含义见 notes
                "channel_statuses": ["OK", "NO_RESULTS", "UPSTREAM_ERROR", "TIMEOUT"],
                "notes": (
                    "source=0（全部）会**并发查询以上全部渠道**再合并去重；上游自己的 "
                    "sourceType=0 只返回 default_channels。每条主查询带 "
                    "queries[].channels_attempted 给出**每个渠道的确切结局**："
                    "OK=有数据；NO_RESULTS=答了但没货（如苏宁/唯品会只有第 1 页）；"
                    "UPSTREAM_ERROR/TIMEOUT=本次未覆盖（见 uncovered_channels）。"
                    "覆盖范围请读 channels_covered，不要从请求参数推断；"
                    "「答了但没货」不能说成「未覆盖」，反之亦然。"
                ),
            },
        },
    }


@app.get("/health", summary="健康检查")
async def health() -> dict[str, Any]:
    engine.TABLES.load()
    log = engine.unmatched_log()
    slices = [str(p) for p in log.existing_paths()]
    api_slices = [str(p) for p in api_log.api_log_writer().existing_paths()]
    feedback_slices = [str(p) for p in feedback_log.feedback_writer().existing_paths()]
    return {
        "status": "ok",
        "version": settings.app_version,
        "mappings": {
            "consumables": len(engine.TABLES.consumables),
            "server_hardware": len(engine.TABLES.server_hardware),
            "paper_spec": len(engine.TABLES.paper_spec),
        },
        "unmatched_log": str(settings.unmatched_log),
        "unmatched_log_exists": settings.unmatched_log.exists(),
        "unmatched_log_rotation": {
            "max_bytes": settings.log_max_bytes,
            "backup_count": settings.log_backup_count,
            "slices": slices,
        },
        "api_log": {
            "enabled": settings.api_log_enabled,
            "path": str(settings.api_log),
            "exists": settings.api_log.exists(),
            "max_bytes": settings.api_log_max_bytes,
            "backup_count": settings.api_log_backup_count,
            "slices": api_slices,
            # 顺带给一行样例格式：便于运维直接知道「怎么读这个文件」
            "format": "jsonl: {ts, method, path, ip, status, ms, params, ua?, host?, ...}",
        },
        # 反馈日志：**只给出位置与规模，不给出任何条目**（连聚合都不给）。
        # 它装着用户侧文本，是本服务唯一"内容敏感"的日志文件；运维直接读文件即可，
        # 所以刻意不提供任何读取端点（详见 app/services/feedback_log.py）。
        "feedback_log": {
            "enabled": settings.feedback_enabled,
            "path": str(settings.feedback_log),
            "exists": settings.feedback_log.exists(),
            "max_bytes": settings.feedback_log_max_bytes,
            "backup_count": settings.feedback_log_backup_count,
            "slices": feedback_slices,
            "format": "jsonl: {ts, ip, stage, summary, ua?, exit_code?, keyword?}",
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        log_level="info",
    )
