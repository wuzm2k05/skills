"""API 访问日志：把每一次接口调用落盘，便于回头查看用户都查询了什么。

**为什么单独一份日志**：``logs/unmatched.log`` 只记"映射表没命中"的关键词，回答不了
"用户整体在查什么、哪些查询最热、有没有人在刷接口"。本模块记录**每一个**接口调用的
关键词、渠道、命中情况与耗时。

**为什么用 JSON Lines 而不是像 unmatched.log 那样的定宽文本**：关键词是**用户自由输入**
的文本，里面完全可能出现 ``|``、``Keyword:`` 之类的字样——用正则去parse 定宽文本，碰到
这类输入必然误判（``unmatched_stats`` 现在就有这个毛病，只是还没被踩到）。JSONL 每行
一个对象，字段边界由 JSON 保证，``jq``/``grep`` 直接可用，也方便后续按天、按渠道做统计。

**隐私与运维边界**（沿用本服务既有原则）：

- 落盘的是**服务端运维数据**，不通过任何接口回传原文。``/api/v1/ops/api-log/stats``
  只给**聚合结果**（计数、Top 关键词），不含调用方 IP 与逐条原文；
  要看原文请直接读文件，路径从 ``/health`` 取。
- 关键词按**原文**记录（不归一化），便于按用户真实说法补齐映射表，但会截断到
  ``api_log_value_max_chars``，保证单行大小有界。
- ``pic_url`` **不记原值**（它是第三方 CDN 地址，又长又无查询意义），只记它的 host，
  这已足够回答"缩略图探测集中在哪些 CDN"。
- 不记请求体、不记 Cookie/Authorization 等头，只记 ``User-Agent`` 与 ``Host``
  （截断）——前者用于区分是哪个宿主调用的，后者用于区分品牌域名。

**落盘失败绝不影响主流程**：``SizeRotatingLog.append`` 已把 OSError 吞掉只打告警。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request

from ..config import settings
from .category_engine import SizeRotatingLog

#: 统计时最多读入的行数。日志单分片默认 8 MiB、保留 5 个分片，正常一天也到不了这个量；
#: 设上限是为了防御"被人刷爆日志后，运维调 stats 把内存打满"。
MAX_STATS_LINES = 200_000

#: 运维"按关键词检索"时扫描的最大行数。比 ``MAX_STATS_LINES`` 小得多——
#: 那是排查"最近谁查过某个型号"的工具，不需要把 48 MiB 历史整个扫一遍。
SEARCH_SCAN_LINES = 20_000

#: 一次调用里 **按名字** 记录、且不截断的查询参数（它们本身就是短枚举）
_SHORT_PARAMS = ("source", "page", "preview_width", "id", "keyword", "limit")

_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


# --------------------------------------------------------------------------- #
# 写入器
# --------------------------------------------------------------------------- #
_API_LOG: SizeRotatingLog | None = None
_API_LOG_KEY: tuple[str, int, int] | None = None


def api_log_writer() -> SizeRotatingLog:
    """返回 API 日志写入器；配置变化时自动重建（与 ``unmatched_log`` 同样的懒创建）。"""
    global _API_LOG, _API_LOG_KEY
    key = (
        str(settings.api_log),
        settings.api_log_max_bytes,
        settings.api_log_backup_count,
    )
    if _API_LOG is None or _API_LOG_KEY != key:
        _API_LOG = SizeRotatingLog(
            settings.api_log, settings.api_log_max_bytes, settings.api_log_backup_count
        )
        _API_LOG_KEY = key
    return _API_LOG


def reset_api_log() -> None:
    """丢弃当前写入器（测试与配置热变更用）。已写入的分片不受影响。"""
    global _API_LOG, _API_LOG_KEY
    _API_LOG = None
    _API_LOG_KEY = None


def _trim(value: str) -> str:
    """截断单值，保证单行大小有界（关键词是用户自由输入，长度不可控）。"""
    limit = settings.api_log_value_max_chars
    if limit > 0 and len(value) > limit:
        return value[:limit] + "…(截断)"
    return value


def _params_of(request: Request) -> dict[str, Any]:
    """抽取要记录的查询参数。

    以 ``params`` 白名单为准（只记这几个有业务含义的名字），避免把调用方随手带上的
    未知参数整串落盘。

    判据是**"参数出现过"而不是"参数非空"**：``request.query_params.get()`` 在参数
    缺失时返回 ``None``，出现过但为空时返回 ``""``。空值必须照样记——``keyword=``
    这种空关键词本身就是"客户端有 bug"的信号，而它恰恰是 422 的成因；只记非空值的话，
    运维看到一行 422 却不知道是哪个参数空的，等于白记。

    **所有值都要 ``_trim()``，不只是 keyword**：``id`` / ``limit`` / ``page`` 同样是
    调用方可控的，传一个 5000 字符的 ``id`` 会让"单行有界"这个承诺失效
    （路由层虽然会给 422，但中间件照样把这串写进日志）。

    ``pic_url`` 特殊处理：只记 host（它是又长又无查询意义的 CDN 地址，原值没有价值，
    host 却能回答"缩略图探测集中在哪些 CDN"）。
    """
    out: dict[str, Any] = {}
    for name in _SHORT_PARAMS:
        value = request.query_params.get(name)
        if value is None:
            continue
        out[name] = _trim(value)

    pic_url = request.query_params.get("pic_url")
    if pic_url is not None:
        out["pic_url_host"] = _host_of(pic_url)
    return out


def _host_of(pic_url: str) -> str:
    """从 ``pic_url`` 里取 host；畸形 URL 记 ``invalid`` 而不是炸掉整行日志。

    ``urlsplit`` 对某些输入会抛 ``ValueError``（实测 ``http://[bad`` → ``Invalid
    IPv6 URL``）。这个异常必须在这里吃掉：``record()`` 的 ``try`` 只包住写入，
    ``build_entry()`` 在外层，一旦抛出去整行日志就没了——而**畸形 URL 恰恰是最
    值得记录的可疑请求**（``preview.py`` 的 ``_prepare`` 同样捕获了这个异常）。
    """
    try:
        host = urlsplit(pic_url).hostname
    except ValueError:
        return "invalid"
    return host or "-"



def build_entry(
    request: Request,
    *,
    status: int,
    duration_ms: float,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装一行日志对象。``extra`` 由路由通过 ``request.state.api_log`` 补充。"""
    entry: dict[str, Any] = {
        "ts": datetime.now().strftime(_TS_FORMAT),
        "method": request.method,
        "path": request.url.path,
        "ip": _resolve_ip(request),
        "status": int(status),
        "ms": round(duration_ms, 1),
    }
    params = _params_of(request)
    if params:
        entry["params"] = params
    # 只记 UA 与 Host（都截断）：前者用于区分是哪个宿主调用的，后者用于区分品牌域名
    user_agent = request.headers.get("user-agent")
    if user_agent:
        entry["ua"] = _trim(user_agent)
    host = request.headers.get("host")
    if host:
        entry["host"] = _trim(host)
    if extra:
        entry.update(extra)
    return entry


def _resolve_ip(request: Request) -> str:
    """客户端 IP。与 ``api/deps.py`` 同一口径（复用其实现，避免两处漂移）。"""
    from ..api.deps import client_ip

    return client_ip(request)


def record(
    request: Request,
    *,
    status: int,
    duration_ms: float,
    extra: dict[str, Any] | None = None,
) -> str:
    """写一行 API 日志；返回写入的 JSON 字符串（供测试断言）。"""
    entry = build_entry(request, status=status, duration_ms=duration_ms, extra=extra)
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    try:
        api_log_writer().append(line)
    except Exception:  # noqa: BLE001 — 日志绝不能影响请求
        pass
    return line


# --------------------------------------------------------------------------- #
# 读取与统计
# --------------------------------------------------------------------------- #
def read_entries(limit: int | None = None) -> list[dict[str, Any]]:
    """按「先旧后新」读取日志对象；坏行（半行/非 JSON）被跳过而不是抛异常。

    ``limit`` 直接透传给 ``read_lines``，由它在**读取阶段**就只取最新的 N 行
    （从最新分片倒着读、凑满即停），因此不会先把全部历史分片读进内存再切片。
    ``MAX_STATS_LINES`` 是兜底上限：调用方没给 ``limit`` 时按它截取**尾部**
    （最新记录）。
    """
    lines = api_log_writer().read_lines(limit=limit or MAX_STATS_LINES)
    entries: list[dict[str, Any]] = []
    for line in lines:
        try:
            loaded = json.loads(line)
        except ValueError:
            continue
        if isinstance(loaded, dict):
            entries.append(loaded)
    return entries


def stats() -> dict[str, Any]:
    """聚合统计：总调用量、按接口/状态/天的分布、Top 查询词、独立 IP 数。

    **只回聚合结果**：不含调用方 IP 列表与逐条原文（那些是服务端运维数据，
    要看请直接读 ``logs/api.log``）。
    """
    entries = read_entries()

    by_path: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_day: dict[str, int] = {}
    by_ip_keys: set[str] = set()
    keywords: dict[str, int] = {}
    ids: dict[str, int] = {}

    for entry in entries:
        path = str(entry.get("path") or "-")
        by_path[path] = by_path.get(path, 0) + 1

        status = str(entry.get("status") or "-")
        by_status[status] = by_status.get(status, 0) + 1

        ts = str(entry.get("ts") or "")
        day = ts[:10] if len(ts) >= 10 else "-"
        by_day[day] = by_day.get(day, 0) + 1

        ip = str(entry.get("ip") or "-")
        # 只统计独立数，不落列表（IP 属可识别信息，聚合才是可外发的形态）
        # 占位符 "-" 不算一个 IP：它表示"取不到对端地址"，计进去会虚报独立 IP 数
        if ip and ip != "-":
            by_ip_keys.add(ip)

        params = entry.get("params") or {}
        if isinstance(params, dict):
            keyword = params.get("keyword")
            if isinstance(keyword, str) and keyword:
                keywords[keyword] = keywords.get(keyword, 0) + 1
            goods_id = params.get("id")
            if isinstance(goods_id, str) and goods_id:
                ids[goods_id] = ids.get(goods_id, 0) + 1

    return {
        "total": len(entries),
        "unique_ip": len(by_ip_keys),
        "first_ts": entries[0].get("ts") if entries else None,
        "last_ts": entries[-1].get("ts") if entries else None,
        "by_path": _top(by_path),
        "by_status": dict(sorted(by_status.items())),
        "by_day": dict(sorted(by_day.items())),
        "top_keywords": _top(keywords, 30),
        "top_goods_ids": _top(ids, 20),
        #: 关键词里查不到任何商品的调用数（`matched: false`）。这是最该盯的一列：
        #: 它直接等于"用户想找但云端答不上来"的量，也是补映射表的优先级依据。
        "unmatched": sum(1 for e in entries if e.get("matched") is False),
        "log_path": str(settings.api_log),
        "log_files": [str(p) for p in api_log_writer().existing_paths()],
    }


def _top(counter: dict[str, int], limit: int = 20) -> list[dict[str, Any]]:
    items = sorted(counter.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [{"name": name, "count": count} for name, count in items]


def search_keywords(needle: str, limit: int = 200) -> list[dict[str, Any]]:
    """按子串查找查询词（运维排查"某个型号都被谁查过"用）。

    返回的行**做了脱敏**：只给时间、关键词、渠道、命中情况，回**不回** IP 与 UA。

    只读最近 ``SEARCH_SCAN_LINES`` 行：这是"查最近谁查过某型号"的排查工具，
    不需要（也不应该）把 48 MiB 历史整个扫一遍。
    """
    if not needle:
        return []
    pattern = re.compile(re.escape(needle), re.I)
    hits: list[dict[str, Any]] = []
    # 只取尾部（最新）的若干行；read_entries 的 limit 会一路传到读取层，
    # 由 read_lines 从最新分片倒着读、凑满即停。
    for entry in reversed(read_entries(limit=SEARCH_SCAN_LINES)):
        params = entry.get("params") or {}
        keyword = params.get("keyword") if isinstance(params, dict) else None
        haystack = " ".join(
            str(v) for v in (keyword, params.get("id") if isinstance(params, dict) else None)
            if v
        )
        if not haystack or not pattern.search(haystack):
            continue
        hits.append(
            {
                "ts": entry.get("ts"),
                "keyword": keyword,
                "source": params.get("source") if isinstance(params, dict) else None,
                "matched": entry.get("matched"),
                "status": entry.get("status"),
            }
        )
        if len(hits) >= limit:
            break
    return hits
