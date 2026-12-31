"""反馈路由：接收宿主 LLM 上报的"这次出问题了"，落盘到专用日志。

**这个接口只做一件事：把 LLM 的总结写进 ``logs/feedback.log``。** 不解析、不聚合、
不回读、不提供任何读取端点（运维直接读文件，路径从 ``/health`` 取）。

**响应只有两个字段，``status`` 恒为 ``0``，HTTP 状态码恒为 ``200``**：

    {"status": 0, "error_msg": ""}

``error_msg`` **只在没有 ``summary``（或全是空白）时才有值**——那是唯一一种"这条反馈
没有任何价值"的情形（全部信息量都在那一句总结上）。其余一切情况（服务端把落盘关掉了、
磁盘写不进去、请求体多了别的键、``exit_code`` 传了个字符串……）一律是空串。

**请求体是手工解析的，刻意不走 Pydantic 模型**：模型在任何一处不合规时都会让 FastAPI
返回 **422 错误页**，而反馈是**旁路**——它的任何状况都不该变成调用方要处理的分支。
手工解析换来的是"这条接口永远不会回非 200"，代价只是下面几十行取值代码。

隐私边界见 ``app/services/feedback_log.py`` 的模块 docstring。这里只强调一条：
**只有 ``summary`` / ``stage`` / ``exit_code`` / ``keyword`` 四个键会被取用**，
请求体里多带的键一律丢弃（照 ``api_log._params_of`` 的白名单原则）——这条通道只该收
一句总结，不该被调用方"顺手"塞进整段会话上下文。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request

from ...config import settings
from ...services import feedback_log

router = APIRouter(tags=["feedback"])

#: ``error_msg`` 唯一可能取到的值。
_NO_SUMMARY = "缺少 summary：feedback 的全部信息量都在这一句总结上，空反馈没有意义"


async def _read_payload(request: Request) -> dict[str, Any]:
    """把请求体读成 dict；**读不出东西时返回空 dict，绝不抛异常**。

    空体、坏 JSON、顶层不是对象——都等同于"没带 summary"，最终回一个 ``error_msg``。
    这些情况不值得让调用方写分支，所以它们在这里就被抹平成同一种结果。
    """
    try:
        raw = await request.body()
        payload = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 — 含 JSONDecodeError 与读取失败
        return {}
    return payload if isinstance(payload, dict) else {}


def _as_text(value: Any) -> str | None:
    """把一个可取的值转成文本；**转不出有意义的文本就当作没给**（不报错）。

    ``summary`` / ``stage`` / ``keyword`` 都走这里。判据是"能不能拿到一句话"：
    字符串直接用；数字转成字符串（数字型的 summary 照样有信息量）；
    ``True``/``False`` 与 dict/list 拿不到有意义的话，当作没给。
    **任何一种情况都不拒绝整条反馈**——那等于丢掉我们最想拿到的东西。
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return None  # True/False 当总结没有意义，当作没给
    if isinstance(value, (int, float)):
        return str(value)
    return None  # dict / list 之类不认，当作没给


@router.post("/feedback", summary="上报使用中遇到的问题（LLM 总结后回传，服务端只落盘）")
async def feedback(request: Request) -> dict[str, Any]:
    """把 LLM 的总结追加到 ``logs/feedback.log``（JSONL，一行一条）。

    **无论发生什么都是 200 + ``{"status": 0, "error_msg": ...}``**：反馈不能因为自己
    出状况而变成一个"主流程失败"的信号。唯一会让 ``error_msg`` 有值的，是没带 ``summary``。
    """
    payload = await _read_payload(request)
    summary = (_as_text(payload.get("summary")) or "").strip()
    if not summary:
        return {"status": 0, "error_msg": _NO_SUMMARY}

    if settings.feedback_enabled:
        exit_code = payload.get("exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            # 不是整数就丢掉这个上下文，而不是丢掉整条反馈——它只是个辅助字段
            exit_code = None
        feedback_log.record(
            summary=summary,
            stage=_as_text(payload.get("stage")),
            exit_code=exit_code,
            keyword=_as_text(payload.get("keyword")),
            client_ip=feedback_log.client_ip_of(request),
            user_agent=request.headers.get("user-agent"),
        )
        # 给 API 访问日志留上下文（中间件负责落盘）。**只记长度与归一后的 stage，
        # 绝不记 summary 本身**：中间件不记 body（见 main.py 的说明），这里也不该把它
        # 搬进 `extra` 绕过那个边界——否则同一条用户文本会被写两遍，且其中一遍在
        # 一个"只回聚合"的运维日志里。
        request.state.api_log = {
            "stage": feedback_log.normalize_stage(_as_text(payload.get("stage"))),
            "summary_length": len(summary),
        }
    return {"status": 0, "error_msg": ""}
