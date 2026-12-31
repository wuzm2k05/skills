"""用户反馈日志：LLM 上报"这次出问题了"时，把总结落盘。

**这是本服务唯一接收"用户侧文本"的入口**。其余接口的入参都是关键词、商品 ID、渠道号
这类短值或上游标识；而反馈的正文天然是"用户遇到了什么麻烦"。所以本模块的每一条规则
都在压外泄面，而不是为了方便：

**隐私边界**（沿用 ``api_log.py`` 已确立的那套原则）：

- **只收 LLM 的总结，不收用户原话**。这条**靠调用方自律**——服务端无法判断一段文本
  是不是用户原话，技术上没有兜底。文档（``skill/SKILL.md`` 与
  ``skill/references/answer-rules.md``）里写死了"不要粘原话、不要带手机号/邮箱/地址/姓名"，
  那是这条防线的实际所在。
- **只记白名单里的字段**。请求体里多带的键一律丢弃（照 ``api_log._params_of`` 的写法），
  避免调用方随手把整段上下文塞进来。
- **长度有界**。``summary`` 截断到 ``settings.feedback_summary_max_chars``，
  整个文件按大小滚动（``SizeRotatingLog``），所以"被刷"只表现为滚动，不会无限增长。
- **不回读**。刻意**不提供任何读取端点**（运维直接读文件，路径从 ``/health`` 取），
  与 ``unmatched.log`` / ``api.log`` 同等对待：``ip`` 是可识别信息，聚合才是可外发的形态，
  而这里连聚合都不给。

**为什么用 JSONL**：理由同 ``api_log.py`` —— 反馈是**用户自由文本**，里面完全可能出现
``|``、``Keyword:`` 这类字样，用正则从定宽文本里抠字段必然误判。JSONL 的字段边界由 JSON
保证，``jq``/``grep`` 直接可用。

**落盘失败绝不影响请求**：``SizeRotatingLog.append`` 已把 OSError 吞掉只打告警；
``record()`` 再包一层，保证连"拼接失败"这类意外也不会冒泡成 500——反馈只是旁路。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import Request

from ..config import settings
from .category_engine import SizeRotatingLog

_TS_FORMAT = "%Y-%m-%d %H:%M:%S"

#: 允许出现的 ``stage``。**未知值归一成 ``other`` 而不是报错**：
#: 一个拼错的枚举值不该让整条反馈被丢掉——那正是我们最想拿到的信息。
STAGES = ("search", "detail-batch", "check_answer", "answer", "other")


# --------------------------------------------------------------------------- #
# 写入器
# --------------------------------------------------------------------------- #
_FEEDBACK_LOG: SizeRotatingLog | None = None
_FEEDBACK_LOG_KEY: tuple[str, int, int] | None = None


def feedback_writer() -> SizeRotatingLog:
    """返回反馈日志写入器；配置变化时自动重建（与 ``api_log_writer`` 同样的懒创建）。"""
    global _FEEDBACK_LOG, _FEEDBACK_LOG_KEY
    key = (
        str(settings.feedback_log),
        settings.feedback_log_max_bytes,
        settings.feedback_log_backup_count,
    )
    if _FEEDBACK_LOG is None or _FEEDBACK_LOG_KEY != key:
        _FEEDBACK_LOG = SizeRotatingLog(
            settings.feedback_log,
            settings.feedback_log_max_bytes,
            settings.feedback_log_backup_count,
        )
        _FEEDBACK_LOG_KEY = key
    return _FEEDBACK_LOG


def reset_feedback_log() -> None:
    """丢弃当前写入器（测试与配置热变更用）。已写入的分片不受影响。"""
    global _FEEDBACK_LOG, _FEEDBACK_LOG_KEY
    _FEEDBACK_LOG = None
    _FEEDBACK_LOG_KEY = None


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def _trim(value: str) -> str:
    """截断单个值，保证单行大小有界（反馈正文是自由文本，长度不可控）。

    管的是 ``summary`` / ``ua`` / ``keyword`` 三个**调用方可控**的值：
    ``feedback_summary_max_chars`` 这个上限本来只针对 summary（路由侧用它挡
    "拿接口当上传工具"），后来也拿来兜住另两个——它们同样是外部输入（实测有宿主
    发很长的 UA），"单行有界"这个承诺必须对所有字段成立，不能只盯一个。
    """
    limit = settings.feedback_summary_max_chars
    if limit > 0 and len(value) > limit:
        return value[:limit] + "…(截断)"
    return value


def normalize_stage(stage: str | None) -> str:
    """把 ``stage`` 归一：未知或缺失一律算 ``other``（不报错，见 ``STAGES`` 的说明）。"""
    candidate = (stage or "").strip().lower()
    return candidate if candidate in STAGES else "other"


def build_entry(
    *,
    summary: str,
    stage: str | None,
    exit_code: int | None,
    keyword: str | None,
    client_ip: str,
    user_agent: str | None,
) -> dict[str, Any]:
    """组装一行反馈。**只有这里列出的字段会落盘**，请求体里的其它键一律丢弃。"""
    entry: dict[str, Any] = {
        "ts": datetime.now().strftime(_TS_FORMAT),
        "ip": client_ip or "-",
        "stage": normalize_stage(stage),
        "summary": _trim(summary),
    }
    # 带版本号的 UA 是"谁上报的"的唯一线索（版本号只存在于 SKILL.md 的 frontmatter，
    # 不另设字段，见 main.py 的 user_agent()）
    if user_agent:
        entry["ua"] = _trim(user_agent)
    if exit_code is not None:
        entry["exit_code"] = int(exit_code)
    if keyword:
        entry["keyword"] = _trim(keyword)
    return entry


def record(
    *,
    summary: str,
    stage: str | None = None,
    exit_code: int | None = None,
    keyword: str | None = None,
    client_ip: str = "-",
    user_agent: str | None = None,
) -> str:
    """写一行反馈；返回写入的 JSON 字符串（供测试断言）。

    **这里不判断"写没写成功"，也不判断总开关**：``feedback_enabled`` 由路由负责，
    而写盘的成败在旁路语义下**对调用方不可见**（``append`` 已经把 OSError 吞掉）。
    所以本函数只有两种结果：写出去了，或者什么都没发生。
    """
    entry = build_entry(
        summary=summary,
        stage=stage,
        exit_code=exit_code,
        keyword=keyword,
        client_ip=client_ip,
        user_agent=user_agent,
    )
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    try:
        feedback_writer().append(line)
    except Exception:  # noqa: BLE001 — 反馈绝不能影响主流程
        pass
    return line


# --------------------------------------------------------------------------- #
# 读取（仅供测试与直接读文件排查；**没有对外端点**）
# --------------------------------------------------------------------------- #
def read_entries(limit: int | None = None) -> list[dict[str, Any]]:
    """按「先旧后新」读取反馈行；坏行（半行/非 JSON）被跳过而不是抛异常。"""
    lines = feedback_writer().read_lines(limit=limit or 1000)
    entries: list[dict[str, Any]] = []
    for line in lines:
        try:
            loaded = json.loads(line)
        except ValueError:
            continue
        if isinstance(loaded, dict):
            entries.append(loaded)
    return entries


def client_ip_of(request: Request) -> str:
    """取调用方 IP。与 ``api_log`` 同一口径（复用 ``api/deps``，避免两处漂移）。"""
    from ..api.deps import client_ip

    try:
        return client_ip(request)
    except Exception:  # noqa: BLE001 — 取不到 IP 不该让反馈丢掉
        return "-"
