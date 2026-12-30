"""批量详情接口：一次取回多行，行序对齐、单行失败不拖垮整批、宽度整批统一。

对应 ``POST /api/v1/detail/batch``。这个接口存在的理由不是"省几次往返"，而是
**宿主 AI 每调一次工具就要停下推理一轮**：逐行调用会把一次问答拖成 N 轮。所以这里
重点钉住的是"批量语义的正确性"，而不是性能。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from app.api.v1 import detail as detail_module
from app.config import settings

#: 白名单内的假 CDN，与 conftest 的 ``CDN_HOST`` 一致
CDN = "https://img.alicdn.com"


def _item(source: int, goods_id: str, pic: bool = True) -> dict:
    row = {"source": source, "id": goods_id}
    if pic:
        row["pic_url"] = f"{CDN}/bao/uploaded/i1/{goods_id}.jpg"
    return row


class TestBatchHappyPath:
    async def test_returns_one_result_per_item_in_order(self, api: httpx.AsyncClient) -> None:
        """``results`` 必须与请求 ``items`` **一一对应且同序**。

        并发处理会打乱完成顺序，但调用方要按下标回填自己的表格行——所以顺序是契约，
        不是"碰巧"。这里故意让三行的 id 不同、可区分。
        """
        items = [_item(2, "210001"), _item(1, "110001"), _item(2, "220002")]
        r = await api.post("/api/v1/detail/batch", json={"items": items, "preview_width": 48})

        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 3
        assert body["succeeded"] == 3
        assert body["failed"] == 0
        assert [row["goodsId"] for row in body["results"]] == ["210001", "110001", "220002"]

    async def test_row_shape_is_identical_to_single_detail(self, api: httpx.AsyncClient) -> None:
        """批量里的单行与 ``GET /detail`` 的响应体**完全同构**——客户端渲染逻辑不该分叉。"""
        single = (
            await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        ).json()
        batch = (
            await api.post("/api/v1/detail/batch", json={"items": [_item(2, "210001")]})
        ).json()["results"][0]

        assert set(batch) == set(single), (set(batch) ^ set(single))
        assert set(batch["data"]) == set(single["data"])

    async def test_preview_width_is_unified_across_rows(self, api: httpx.AsyncClient) -> None:
        """宽度**整批统一**：一行都不许用自己的值。

        逐行不同宽度会让表格行高参差，正是客户端契约里要避免的；接口从结构上不给
        这个口子——宽度只出现在请求体顶层。
        """
        r = await api.post(
            "/api/v1/detail/batch",
            json={"items": [_item(2, "210001"), _item(1, "110001")], "preview_width": 64},
        )
        body = r.json()

        assert body["preview_width"] == 64
        widths = {row["data"]["preview"]["width"] for row in body["results"]}
        assert widths == {64}, widths

    async def test_width_snaps_and_is_reported(self, api: httpx.AsyncClient) -> None:
        """不在支持集里的宽度就近吸附，**顶层回报实际值**（调用方按它布局）。"""
        r = await api.post(
            "/api/v1/detail/batch", json={"items": [_item(2, "210001")], "preview_width": 96}
        )
        body = r.json()
        assert body["preview_width"] == 100
        assert body["results"][0]["data"]["preview"]["width"] == 100

    async def test_default_width_when_omitted(self, api: httpx.AsyncClient) -> None:
        body = (
            await api.post("/api/v1/detail/batch", json={"items": [_item(2, "210001")]})
        ).json()
        assert body["preview_width"] == settings.preview_width


class TestBatchIsolation:
    async def test_one_row_failure_does_not_break_the_batch(self, api: httpx.AsyncClient) -> None:
        """**这是本接口最重要的一条**：一行挂掉，其余行照常返回。

        ``source=3`` + ``jd-`` 前缀的 id：上游详情未授权、转链也拿不到 → 该行
        ``UPSTREAM_ERROR``；同一批里其它行必须完好，整批仍是 200。
        """
        items = [_item(2, "210001"), _item(3, "jd-nothing"), _item(2, "220002")]
        r = await api.post("/api/v1/detail/batch", json={"items": items})

        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 3
        assert body["succeeded"] == 2
        assert body["failed"] == 1
        assert [row["status"] for row in body["results"]] == [
            "OK", "UPSTREAM_ERROR", "OK"
        ]
        assert body["results"][1]["data"] is None

    async def test_unexpected_exception_in_one_row_is_contained(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**任何**异常都被收在那一行里，返回 ``INTERNAL_ERROR``，不冒泡成 500。

        走的是 ``run_one`` 的兜底 ``except``；真实世界里可能来自解析器的意外输入。
        """
        original = detail_module._resolve_row

        async def boom(goods_id: str, source: int, pic_url: str | None, width: int):
            if goods_id == "explode":
                raise RuntimeError("boom")
            return await original(goods_id, source, pic_url, width)

        monkeypatch.setattr(detail_module, "_resolve_row", boom)

        items = [_item(2, "210001"), _item(2, "explode")]
        r = await api.post("/api/v1/detail/batch", json={"items": items})

        assert r.status_code == 200
        body = r.json()
        assert body["results"][0]["status"] == "OK"
        assert body["results"][1]["status"] == "INTERNAL_ERROR"
        assert "boom" not in json.dumps(body, ensure_ascii=False)  # 只给异常类型，不给信息

    async def test_missing_pic_url_only_costs_that_row_image(self, api: httpx.AsyncClient) -> None:
        """漏传 ``pic_url`` 只让那一行没图，链接照常——与单条接口同一条硬契约。

        用 ``jd`` 前缀的 id：conftest 让它模拟**京东详情未授权**（上游 ``data: null``），
        于是服务端拿不到图片地址、又没有调用方回传的 ``pic_url`` → 该行无图。
        （非 ``jd`` 前缀时上游详情自带 picUrl，会走"回退用上游地址"那条分支，见本文件
        ``test_falls_back_to_upstream_pic_url``。）
        """
        items = [_item(2, "jd-nopic", pic=False), _item(2, "220002")]
        body = (await api.post("/api/v1/detail/batch", json={"items": items})).json()

        assert body["results"][0]["data"]["preview"] is None
        assert body["results"][0]["data"]["buy_url"]      # 链接必须有
        assert body["results"][1]["data"]["preview"] is not None

    async def test_falls_back_to_upstream_pic_url(self, api: httpx.AsyncClient) -> None:
        """没传 ``pic_url`` 但上游详情自带图片地址时，仍要补一次探测拿到图。

        两条来源（调用方回传 / 上游详情）是**互不替代**的：京东那条只有前者可用，
        天猫这条两者都有。这里锁住后者没有被批量路径漏掉。
        """
        body = (
            await api.post("/api/v1/detail/batch", json={"items": [_item(2, "210001", pic=False)]})
        ).json()
        assert body["results"][0]["data"]["preview"] is not None


class TestBatchValidation:
    async def test_over_limit_rejected_with_guidance(self, api: httpx.AsyncClient) -> None:
        """超过行数上限返回 400，且**说清怎么办**（让调用方分批），不是一句"太长"。

        上限是 20：一次回答里真会渲染的行数量级。上限越大，一次请求能撬动的出口流量越大。
        """
        items = [_item(2, f"2100{i:02d}") for i in range(21)]
        r = await api.post("/api/v1/detail/batch", json={"items": items})

        assert r.status_code == 400
        assert "20" in r.json()["detail"]
        assert "分批" in r.json()["detail"]

    async def test_exactly_at_limit_is_accepted(self, api: httpx.AsyncClient) -> None:
        """边界：正好 20 行要能过（否则上限就是 19）。"""
        items = [_item(2, f"2100{i:02d}") for i in range(20)]
        r = await api.post("/api/v1/detail/batch", json={"items": items})
        assert r.status_code == 200
        assert r.json()["count"] == 20

    async def test_empty_items_rejected(self, api: httpx.AsyncClient) -> None:
        r = await api.post("/api/v1/detail/batch", json={"items": []})
        assert r.status_code == 422

    async def test_missing_source_in_a_row_rejected(self, api: httpx.AsyncClient) -> None:
        r = await api.post("/api/v1/detail/batch", json={"items": [{"id": "210001"}]})
        assert r.status_code == 422

    async def test_missing_id_in_a_row_rejected(self, api: httpx.AsyncClient) -> None:
        r = await api.post("/api/v1/detail/batch", json={"items": [{"source": 2}]})
        assert r.status_code == 422

    async def test_unsupported_width_rejected(self, api: httpx.AsyncClient) -> None:
        """宽度校验与单条同源：超范围整批 400（不做吸附）。"""
        r = await api.post(
            "/api/v1/detail/batch", json={"items": [_item(2, "210001")], "preview_width": 9999}
        )
        assert r.status_code == 400
        assert "preview_width" in r.json()["detail"]


class TestBatchConcurrencyGate:
    async def test_inflight_rows_never_exceed_the_gate(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同时在飞的行数不得超过 ``detail_batch_concurrency``。

        这一层限的是"行级并发"（别把连接池占满），与 ``upstream_concurrency`` 限的
        "对上游的总出口速率"是两道不同的闸，都要有。
        """
        # ``Settings`` 是 frozen dataclass，只能整对象替换（与 conftest 同一手法）
        monkeypatch.setattr(detail_module, "settings", replace(settings, detail_batch_concurrency=2))

        live = 0
        peak = 0
        original = detail_module._resolve_row

        async def tracked(goods_id: str, source: int, pic_url: str | None, width: int):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            try:
                await asyncio.sleep(0.01)  # 让并发真正重叠
                return await original(goods_id, source, pic_url, width)
            finally:
                live -= 1

        monkeypatch.setattr(detail_module, "_resolve_row", tracked)

        items = [_item(2, f"2100{i:02d}") for i in range(8)]
        r = await api.post("/api/v1/detail/batch", json={"items": items})

        assert r.status_code == 200
        assert peak <= 2, f"同时在飞 {peak} 行，超过闸门 2"
