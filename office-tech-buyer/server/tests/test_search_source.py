"""搜索接口的**渠道（source）语义**与并发查询编排。

对应 `codereview.md` 存量第 6 条，那一条的修法本身有坑：
``step.get("source", source) or source`` 用真值判断，会把 0 当假值吃掉；
但直接改成 ``is not None`` 又会让 ``plan()`` 里那个占位的 ``source=0``
**反过来覆盖掉用户指定的渠道**（实测：``source=2`` 只要京东，会静默变成"全部"）。
正确语义是「0 视为无覆盖」——这里把它钉住。
"""

from __future__ import annotations

import httpx
import pytest

from app.services import category_engine as engine

KEYWORD = "惠普 M126a"  # 命中 consumables 表，会派生一条 consumable 关联查询


class TestSourceSemantics:
    """``--source`` 是用户明确的筛选意图，任何内部编排都不能把它改掉。"""

    @pytest.mark.parametrize("source", [0, 1, 2, 3, 4, 5, 7, 8])
    async def test_user_source_is_honoured_on_every_query(
        self, api: httpx.AsyncClient, source: int
    ) -> None:
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": source})
        body = r.json()

        assert body["matched"] is True
        assert body["queries"], body
        for query in body["queries"]:
            assert query["source"] == source, (
                f"source={source} 时 {query['kind']} 查询被改成了 {query['source']}："
                "渠道筛选被内部编排覆盖了"
            )

    async def test_primary_and_related_share_user_source(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 2})
        body = r.json()
        kinds = {q["kind"] for q in body["queries"]}
        assert {"primary", "consumable"} <= kinds, kinds
        assert {q["source"] for q in body["queries"]} == {2}

    async def test_platform_label_follows_source(self, api: httpx.AsyncClient) -> None:
        """`platform` 字段要跟着实际渠道走（客户端直接用它渲染"平台"列）。"""
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 2})
        body = r.json()
        assert {q["platform"] for q in body["queries"]} == {"京东"}

        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        body = r.json()
        assert {q["platform"] for q in body["queries"]} == {"全部"}

    async def test_plan_default_source_is_treated_as_no_override(self) -> None:
        """结构层面确认：``plan()`` 产出的 step 默认 source 为 0。

        只要这一点成立，「0 = 无覆盖」的语义就是唯一正确的实现——
        把它当"显式指定"会让所有调用都退化成"全部"。
        """
        match = engine.build_match(KEYWORD)
        assert match.matched is True
        plan = match.plan(3)
        assert plan, "命中时应有查询计划"
        assert all(step["source"] == 0 for step in plan), plan


class TestQueryPlanShape:
    async def test_primary_comes_first(self, api: httpx.AsyncClient) -> None:
        body = (await api.get("/api/v1/search", params={"keyword": KEYWORD})).json()
        assert body["queries"][0]["kind"] == "primary"

    async def test_related_queries_limited_by_config(
        self, api: httpx.AsyncClient, monkeypatch
    ) -> None:
        """``max_related_queries`` 要真的限制住附加查询数量。"""
        from app.api.v1 import search as search_module
        from dataclasses import replace

        monkeypatch.setattr(
            search_module, "settings", replace(search_module.settings, max_related_queries=1)
        )
        body = (await api.get("/api/v1/search", params={"keyword": KEYWORD})).json()
        assert len(body["queries"]) == 2, [q["kind"] for q in body["queries"]]

    async def test_related_queries_use_page_one(self, api: httpx.AsyncClient) -> None:
        """只有主查询能翻页；关联查询恒为第 1 页（否则页码会串到耗材上）。"""
        body = (await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": 2})).json()
        pages = {q["kind"]: q["page"] for q in body["queries"]}
        assert pages["primary"] == 2
        for kind, page in pages.items():
            if kind != "primary":
                assert page == 1, pages

    async def test_channels_covered_is_actually_returned_data(self, api: httpx.AsyncClient) -> None:
        """覆盖范围必须由**实际返回的数据**推导，不能由请求参数推导。

        ``source=0`` 走扇出：服务端并发查 7 家（假上游按传入的 source 返回，
        所以 7 家各有数据）→ 覆盖全部 7 家。这正说明"全部"现在是名实相符的。
        """
        body = (await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})).json()
        covered = {c["source"] for c in body["channels_covered"]}
        assert covered == {1, 2, 3, 4, 5, 7, 8}
        assert all(c["count"] > 0 for c in body["channels_covered"])

    async def test_channels_covered_is_derived_from_items(self, api: httpx.AsyncClient) -> None:
        """``channels_covered`` 的**定义**是"实际拿到数据的渠道"，必须与 items 一致。

        断言的是**推导关系**而不是某个固定集合：假上游对显式渠道只回它自己的行，
        所以 ``source=2`` 时覆盖范围就是 ``{2}``——但这不重要，重要的是它**等于**
        把所有 ``items[].source`` 去重后的结果。覆盖范围绝不能由请求参数推断。
        """
        body = (await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 2})).json()

        from_items: set[int] = set()
        for query in body["queries"]:
            for item in query["items"]:
                from_items.add(item["source"])

        assert {c["source"] for c in body["channels_covered"]} == from_items
        for channel in body["channels_covered"]:
            assert channel["count"] == sum(
                1
                for q in body["queries"]
                for i in q["items"]
                if i["source"] == channel["source"]
            ), channel
            assert channel["platform"] == {1: "淘宝/天猫", 2: "京东", 3: "拼多多"}[channel["source"]]


class TestFailureIsolation:
    async def test_upstream_error_does_not_fail_the_whole_response(
        self, api: httpx.AsyncClient, install_upstream
    ) -> None:
        """单条查询上游挂掉时，HTTP 仍是 200，只有那条 query 标 UPSTREAM_ERROR。"""
        await install_upstream(search_fail_times=10)
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD})
        body = r.json()

        assert r.status_code == 200
        assert body["matched"] is True, "映射命中与否不该被上游可用性左右"
        assert all(q["status"] == "UPSTREAM_ERROR" for q in body["queries"])
        assert all(q["items"] == [] for q in body["queries"])
        assert all(q["error"] for q in body["queries"])

    async def test_empty_results_marked_no_results(
        self, api: httpx.AsyncClient, install_upstream
    ) -> None:
        """上游正常但没货 → ``NO_RESULTS``（与 ``UPSTREAM_ERROR`` 区分开）。"""
        async def empty_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": 200, "data": []})

        await install_upstream()
        from app.services import maishou88

        maishou88.maishou._client = httpx.AsyncClient(  # noqa: SLF001
            timeout=httpx.Timeout(5.0), transport=httpx.MockTransport(empty_handler)
        )
        body = (await api.get("/api/v1/search", params={"keyword": KEYWORD})).json()
        assert all(q["status"] == "NO_RESULTS" for q in body["queries"])


class TestUnmatched:
    async def test_unmatched_returns_single_primary_query(self, api: httpx.AsyncClient) -> None:
        body = (await api.get("/api/v1/search", params={"keyword": "未知冷门设备型号123"})).json()
        assert body["matched"] is False
        assert len(body["queries"]) == 1
        assert body["queries"][0]["kind"] == "primary"
        assert body["queries"][0]["label"] == "原始关键词直搜"
        assert body["hint"] and len(body["hint"]) > 10
        assert body["matched_by"] == "none"

    async def test_unmatched_still_enriches_items(self, api: httpx.AsyncClient) -> None:
        """未命中也要补属性解析，否则宿主 AI 只能看到裸标题。"""
        body = (await api.get("/api/v1/search", params={"keyword": "未知冷门设备型号123"})).json()
        items = body["queries"][0]["items"]
        assert items, "假上游对任意关键词都会返回行"
        for item in items:
            assert "attributes" in item
            assert "supply_type" in item["attributes"]


class TestParamValidation:
    async def test_empty_keyword_rejected(self, api: httpx.AsyncClient) -> None:
        assert (await api.get("/api/v1/search", params={"keyword": ""})).status_code == 422

    async def test_keyword_length_bounded(self, api: httpx.AsyncClient) -> None:
        assert (await api.get("/api/v1/search", params={"keyword": "x" * 201})).status_code == 422

    @pytest.mark.parametrize("page", [0, -1])
    async def test_page_out_of_range(self, api: httpx.AsyncClient, page: int) -> None:
        """非正整数由路由层 422 拒（``ge=1``）。"""
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": page})
        assert r.status_code == 422

    @pytest.mark.parametrize("page", [51, 1000])
    async def test_page_beyond_max_page_rejected(self, api: httpx.AsyncClient, page: int) -> None:
        """**超过上限由业务层 400 拒，而不是路由层的 422**。

        上限来自 ``settings.max_page``（并随 ``/meta`` 下发），不再是硬编码的 50：
        扇出把 page 重新定义为"各渠道各取第 N 页的并集"后，真实页深由渠道决定
        （实测苏宁/唯品会只有第 1 页），所以这个边界必须是可配置的。
        用 400 而不是 422：它是**取值范围之外的业务判断**，不是参数类型错误。
        """
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": page})
        assert r.status_code == 400
        assert "max_page" in r.json()["detail"] or "上限" in r.json()["detail"]

    @pytest.mark.parametrize("source", [-1, 100])
    async def test_source_out_of_range(self, api: httpx.AsyncClient, source: int) -> None:
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": source})
        assert r.status_code == 422

    async def test_page_at_and_below_limit_accepted(self, api: httpx.AsyncClient) -> None:
        """上限内（1 与该上限本身）都要能过。"""
        from app.config import settings

        for page in (1, settings.max_page):
            r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": page})
            assert r.status_code == 200
