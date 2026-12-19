"""上游客户端的**容错策略**：什么该重试、什么不该、业务错误码怎么认。

对应 `codereview.md` 存量第 3 条：原来任何 ``>=400`` 都会进重试循环退避 3 次，
而 401/403/404 重试多少次结果都一样——只是白等并把请求量放大。
另外上游会在 **HTTP 200** 的情况下用业务码拒绝（实测京东详情
``{"status":"error","code":202,"message":"jd未授权","data":null}``），
这种也必须立刻报错，不能让它一路走到上层把 ``data: null`` 当成"上游没数据"。
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.services.maishou88 import UpstreamError, maishou

pytestmark = pytest.mark.asyncio


class _Counter:
    """统计 handler 被调用的次数。"""

    def __init__(self) -> None:
        self.calls = 0


async def _install(handler: Any, counter: _Counter) -> None:
    async def wrapped(request: httpx.Request) -> httpx.Response:
        counter.calls += 1
        return await handler(request)

    await maishou.startup()
    await maishou.shutdown()
    maishou._client = httpx.AsyncClient(  # noqa: SLF001 — 测试专用注入
        timeout=httpx.Timeout(5.0), transport=httpx.MockTransport(wrapped)
    )


@pytest.fixture(autouse=True)
async def _restore_client():
    """用例结束后还原上游客户端，避免影响其它用例。"""
    yield
    await maishou.shutdown()


class TestRetryPolicy:
    async def test_4xx_is_not_retried(self) -> None:
        """401/403/404 这类确定性失败：**只打一次**，不退避不重试。"""
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="forbidden")

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.search("x")
        assert counter.calls == 1, f"4xx 应只请求 1 次，实得 {counter.calls}"
        assert exc.value.retryable is False

    async def test_429_is_retried(self) -> None:
        """429 是"稍后再来"，属于瞬时故障，值得退避重试。"""
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, text="slow down")

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.search("x")
        assert counter.calls == 3, f"429 应重试到上限，实得 {counter.calls}"
        assert exc.value.retryable is True

    async def test_5xx_is_retried(self) -> None:
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="busy")

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.search("x")
        assert counter.calls == 3
        assert exc.value.retryable is True

    async def test_5xx_then_success_stops_retrying(self) -> None:
        """先 503 后恢复：第二次成功就停，不该继续退避。"""
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            if counter.calls == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(200, json={"code": 200, "data": []})

        await _install(handler, counter)
        result = await maishou.search("x")
        assert result == []
        assert counter.calls == 2

    async def test_timeout_is_retried(self) -> None:
        """网络层异常属于瞬时故障，要重试。"""
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.search("x")
        assert counter.calls == 3
        assert exc.value.retryable is True


class TestBusinessCode:
    """上游 HTTP 200 但业务码拒绝：确定性失败，第一次就停。"""

    @pytest.mark.parametrize("code", [202, 401, 403, 5001])
    async def test_business_error_detected_and_not_retried(self, code: int) -> None:
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"status": "error", "code": code, "message": "jd未授权", "data": None},
            )

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.detail("g", 2)
        assert counter.calls == 1, f"业务码拒绝应只请求 1 次，实得 {counter.calls}"
        assert exc.value.retryable is False
        assert str(code) in exc.value.message
        assert "jd未授权" in exc.value.message

    @pytest.mark.parametrize("code", [200, "200", 0, "0", None])
    async def test_success_codes_pass_through(self, code: Any) -> None:
        """``200`` / ``"200"`` / ``0`` / 缺省都视为成功（上游各接口写法不一致）。"""

        async def handler(request: httpx.Request) -> httpx.Response:
            payload: dict[str, Any] = {"data": {"goodsId": "1"}}
            if code is not None:
                payload["code"] = code
            return httpx.Response(200, json=payload)

        await _install(handler, _Counter())
        result = await maishou.detail("1", 2)
        assert result == {"goodsId": "1"}

    async def test_carries_upstream_message_in_error(self) -> None:
        """错误信息要带上上游给的原因，供运维判断"是没授权还是商品下架"。"""

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"status": "error", "code": 422, "message": "商品不存在", "data": None}
            )

        await _install(handler, _Counter())
        with pytest.raises(UpstreamError) as exc:
            await maishou.detail("g", 2)
        assert "商品不存在" in exc.value.message


class TestPayloadShapes:
    """上游返回结构的几种变体都要能吃下（否则会被当成"上游崩了"）。"""

    async def test_bom_prefixed_json(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, content=b"\xef\xbb\xbf" + b'{"code":200,"data":[]}',
                headers={"content-type": "application/json"},
            )

        await _install(handler, _Counter())
        assert await maishou.search("x") == []

    async def test_data_wrapped_in_list_key(self) -> None:
        """少数渠道把结果包在 ``data.list`` 里。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"code": 200, "data": {"list": [{"goodsId": "1"}]}}
            )

        await _install(handler, _Counter())
        assert await maishou.search("x") == [{"goodsId": "1"}]

    async def test_non_json_body_is_retried_as_transient(self) -> None:
        """返回 HTML 错误页属于"上游抽风"，值得重试（默认 ``retryable=True``）。"""
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>gateway error</html>")

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.search("x")
        assert counter.calls == 3
        assert exc.value.retryable is True

    async def test_non_dict_top_level_not_retried(self) -> None:
        """顶层是数组说明上游契约变了——重试不会变对，立刻失败。"""
        counter = _Counter()

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"goodsId": "1"}])

        await _install(handler, counter)
        with pytest.raises(UpstreamError) as exc:
            await maishou.search("x")
        assert counter.calls == 1
        assert exc.value.retryable is False
