"""``source=0``（"全部"）的**扇出**：并发查全部渠道、合并去重、超时降级。

上游 ``sourceType=0`` 的默认池实测只有 1/2/3 三家，所以"全部"必须由服务端做到：
主查询并发查 ``settings.fanout_channels``（7 家）再合并。这个文件钉住的是**扇出语义**，
尤其是"部分渠道没答上来时不能把整次查询判成失败"。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest

from app.api.v1 import search as search_module
from app.config import settings
from app.services import maishou88

#: 命中映射表的关键词（会派生一条耗材关联查询）
KEYWORD = "惠普 M126a"
ALL_CHANNELS = {1, 2, 3, 4, 5, 7, 8}


class TestFanoutCoverage:
    async def test_source_zero_covers_all_channels(self, api: httpx.AsyncClient) -> None:
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        assert {c["source"] for c in body["channels_covered"]} == ALL_CHANNELS

    @pytest.mark.parametrize("source", [1, 2, 3, 4, 5, 7, 8])
    async def test_explicit_source_does_not_fan_out(
        self, api: httpx.AsyncClient, source: int
    ) -> None:
        """**扇出只对 0 生效**：显式渠道仍是"只查这一家"。

        这是用户的显式筛选意图，任何内部编排都不能把它扩大成"全部"——否则
        ``source=2``（只要京东）会静默变成 7 家，是实打实的行为回归。
        """
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": source})
        ).json()
        assert {c["source"] for c in body["channels_covered"]} == {source}
        assert {q["source"] for q in body["queries"]} == {source}

    async def test_queries_shape_stays_compact(self, api: httpx.AsyncClient) -> None:
        """扇出**不改变 ``queries[]`` 的形状**：仍是一次业务查询一条。

        7 家各自变成一条 query 会让 ``platform`` 语义崩坏（"主设备"那条变成
        "淘宝/天猫"），也会把用户的"全部"意图拆成 7 次显式渠道查询。
        """
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        kinds = [q["kind"] for q in body["queries"]]
        assert kinds[0] == "primary"
        assert len(body["queries"]) <= 3, kinds
        assert all(q["platform"] == "全部" for q in body["queries"])
        # 主查询那一条持有 7 家并集
        assert {c["source"] for c in body["queries"][0]["channels"]} == ALL_CHANNELS

    async def test_only_primary_query_fans_out(self, api: httpx.AsyncClient) -> None:
        """关联查询（耗材）**不扇出**：仍走默认池，且仍是第 1 页。"""
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": 2, "source": 0})
        ).json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        related = [q for q in body["queries"] if q["kind"] != "primary"]
        assert related, "该关键词应派生关联查询"
        assert primary["page"] == 2
        for query in related:
            assert query["page"] == 1
            assert len(query["channels"]) <= 3, (
                "关联查询不该扇出——7 家 × 每条关联查询会让上游调用量翻三倍"
            )

    async def test_unmatched_path_also_fans_out(self, api: httpx.AsyncClient) -> None:
        """未命中的"原始关键词直搜"同样扇出。

        未命中恰恰是用户最需要尽力搜的场景（如「人体工学椅」这类映射表里没有的品类）。
        """
        body = (
            await api.get("/api/v1/search", params={"keyword": "未知冷门设备型号123", "source": 0})
        ).json()
        assert body["matched"] is False
        assert {c["source"] for c in body["channels_covered"]} == ALL_CHANNELS


class TestFanoutDegradation:
    async def test_one_channel_failure_keeps_the_rest(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**一家挂掉，其余照常返回**——这是扇出最要紧的性质。

        若整个扇出因一家失败而整体失败，用户就从"少覆盖一家"变成"查不了"。
        """
        original = maishou88.maishou.search

        async def flaky(keyword: str, source: int = 0, page: int = 1, **kwargs):
            if source == 7:
                raise maishou88.UpstreamError("模拟抖音超时")
            return await original(keyword, source=source, page=page, **kwargs)

        monkeypatch.setattr(maishou88.maishou, "search", flaky)
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()

        covered = {c["source"] for c in body["channels_covered"]}
        assert covered == ALL_CHANNELS - {7}, "挂掉的那家应缺席，其余 6 家必须都在"
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        assert primary["status"] == "OK"
        assert 7 in primary["uncovered_channels"]

    async def test_deadline_drops_slow_channels_without_failing(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**预算到点**：慢渠道被放弃并标记，快的照常返回，整次请求仍成功。

        这条是 ``asyncio.wait`` 方案的回归测试：早期用 ``asyncio.timeout`` + ``gather``
        时，超时会取消整个 gather，退出 except 时子任务处于"正在取消"状态，
        ``task.result()`` 可能抛 CancelledError 把整次请求打成 500。

        预算取 0.5s 且把全局限速关掉（``upstream_min_interval=0``，否则 mock 也会被
        0.15s 的发送间隔摊成 1s 以上、所有渠道一起超时，测不出"部分超时"）：
        只有 8 号渠道人为睡 5s，其余 6 家应当正常返回。
        """
        monkeypatch.setattr(
            search_module,
            "settings",
            replace(settings, search_budget_seconds=0.5, upstream_min_interval=0.0),
        )
        original = maishou88.maishou.search

        async def slow(keyword: str, source: int = 0, page: int = 1, **kwargs):
            if source == 8:
                await asyncio.sleep(5)  # 必然超出预算
            return await original(keyword, source=source, page=page, **kwargs)

        monkeypatch.setattr(maishou88.maishou, "search", slow)
        r = await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        body = r.json()

        assert r.status_code == 200, "预算到点绝不是 500"
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        assert 8 in primary["uncovered_channels"], primary
        # **其余渠道照常返回**——这才是"降级"而不是"整体失败"
        assert primary["status"] == "OK", primary
        assert primary["count"] > 0
        assert 8 not in {c["source"] for c in body["channels_covered"]}
        assert body["channels_covered"], "已返回的渠道必须留下"

    async def test_all_channels_dead_is_upstream_error_not_empty_success(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """一家都没答上来 → ``UPSTREAM_ERROR``，**不能**报 ``NO_RESULTS``。

        报 NO_RESULTS 会让用户以为"这个商品全网没有"，而真相是"这次没查成"。
        """
        async def boom(keyword: str, source: int = 0, page: int = 1, **kwargs):
            raise maishou88.UpstreamError("模拟上游全挂")

        monkeypatch.setattr(maishou88.maishou, "search", boom)
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()

        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        assert primary["status"] == "UPSTREAM_ERROR"
        assert primary["count"] == 0
        assert primary["uncovered_channels"] == sorted(ALL_CHANNELS)

    async def test_genuinely_empty_result_is_no_results(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """上游都正常但确实没货 → ``NO_RESULTS``（与"没查成"区分开）。"""
        async def empty(keyword: str, source: int = 0, page: int = 1, **kwargs):
            return []

        monkeypatch.setattr(maishou88.maishou, "search", empty)
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        assert primary["status"] == "NO_RESULTS"
        assert primary["uncovered_channels"] == []


class TestFanoutMerging:
    async def test_dedupes_across_channels(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """跨渠道同款只留一条（键是 ``title + shopName``）。

        **不能用 goodsId 当键**：实测同一商品每次调用的 goodsId 都会变
        （同请求两次交集 0/38，标题却 38/38 相同），拿它去重等于一个也去不掉。
        """
        original = maishou88.maishou.search

        async def same_product(keyword: str, source: int = 0, page: int = 1, **kwargs):
            rows = await original(keyword, source=source, page=page, **kwargs)
            for row in rows:
                # 所有渠道都返回同一款（标题与店铺一致，goodsId 不同）
                row["title"] = "同款人体工学椅"
                row["shopName"] = "同款旗舰店"
            return rows

        monkeypatch.setattr(maishou88.maishou, "search", same_product)
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")

        assert primary["count"] == 1, [i["title"] for i in primary["items"]]
        # 去重后主查询只剩一家——**这条 query 自己的** channels 如实收窄。
        # （顶层的 channels_covered 是跨 query 汇总的，还会带上关联查询那几家，
        #   所以这里断言的是主查询这一条，而不是顶层。）
        assert {c["source"] for c in primary["channels"]} == {1}, primary["channels"]
        # 丢掉的行数要回报：否则"某渠道的行全被去重掉"与"某渠道什么都没返回"
        # 在 channels_covered 上看起来一模一样。
        # 7 家 × 3 行 = 21 行，去重后剩 1 行 → 丢掉 20 行。
        assert primary["duplicates_removed"] == 20, primary["duplicates_removed"]

    async def test_per_channel_item_limit_respected(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """每渠道条数上限生效：合并后不超过 ``渠道数 × fanout_item_limit``。"""
        original = maishou88.maishou.search

        async def many(keyword: str, source: int = 0, page: int = 1, **kwargs):
            rows = await original(keyword, source=source, page=page, **kwargs)
            # 每渠道路出 50 条（标题各不相同，免得被去重吃掉）
            return rows * 50

        monkeypatch.setattr(maishou88.maishou, "search", many)
        monkeypatch.setattr(
            search_module, "settings", replace(settings, fanout_item_limit=3)
        )
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        assert primary["count"] <= 3 * len(settings.fanout_channels), primary["count"]

    async def test_fanout_passes_its_own_timeout_and_retries(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """扇出必须**按调用**传更紧的超时与更少的重试，而不是沿用全局配置。

        全局是 ``retries(3) × timeout(15s)`` ≈ 46s/家，7 家叠在同一个客户端 60s
        超时窗口里必然撞线；扇出用 ``fanout_upstream_retries`` 与
        ``fanout_upstream_timeout`` 才能保证"最坏也在预算内收口"。
        """
        seen: list[dict] = []
        original = maishou88.maishou.search

        async def spy(keyword: str, source: int = 0, page: int = 1, **kwargs):
            seen.append({"source": source, **kwargs})
            return await original(keyword, source=source, page=page, **kwargs)

        monkeypatch.setattr(maishou88.maishou, "search", spy)
        await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})

        fanned = [s for s in seen if s["source"] in ALL_CHANNELS]
        assert len(fanned) == len(settings.fanout_channels), seen
        for call in fanned:
            assert call["timeout"] == settings.fanout_upstream_timeout
            assert call["retries"] == settings.fanout_upstream_retries


class TestFanoutConfig:
    async def test_channels_are_configurable(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """渠道集可配置：上游有风控，必要时得能砍到 5 家甚至关掉。"""
        monkeypatch.setattr(
            search_module, "settings", replace(settings, fanout_channels=[1, 2, 3])
        )
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        assert {c["source"] for c in body["channels_covered"]} == {1, 2, 3}

    async def test_empty_channel_set_falls_back_to_direct_call(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """渠道集为空时退回"一次直连"，**不能**返回空结果。"""
        monkeypatch.setattr(
            search_module, "settings", replace(settings, fanout_channels=[])
        )
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 0})
        ).json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        assert primary["count"] > 0

class TestPageSemantics:
    """``page`` = 各渠道各取第 N 页的并集（上游 sourceType=0 没有真正的第 2 页）。"""

    async def test_shallow_channels_are_no_results_not_uncovered(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """只有第 1 页的渠道（实测苏宁/唯品会）翻到第 2 页时是 ``NO_RESULTS``。

        它与"未覆盖"含义完全不同：前者是"该平台没有更多了"，可以说；
        后者是"我们没查成"，只能如实说未覆盖。**这条区分是本功能的核心语义。**
        """
        original = maishou88.maishou.search

        async def page_one_only(keyword: str, source: int = 0, page: int = 1, **kwargs):
            if source in (4, 5) and page >= 2:
                return []                      # 该渠道没有第 2 页
            return await original(keyword, source=source, page=page, **kwargs)

        monkeypatch.setattr(maishou88.maishou, "search", page_one_only)
        body = (
            await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": 2, "source": 0})
        ).json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        attempts = {a["source"]: a["status"] for a in primary["channels_attempted"]}

        assert attempts[4] == "NO_RESULTS" and attempts[5] == "NO_RESULTS", attempts
        assert primary["uncovered_channels"] == [], "答了但没货 ≠ 未覆盖"
        assert primary["status"] == "OK"
        assert {4, 5}.isdisjoint({c["source"] for c in body["channels_covered"]})

    async def test_every_channel_gets_the_requested_page(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """翻页要**逐渠道**传下去：7 家都收到 page=3（否则第 2 页起会退化成第 1 页）。"""
        calls: list[tuple[int, int]] = []
        original = maishou88.maishou.search

        async def spy(keyword: str, source: int = 0, page: int = 1, **kwargs):
            calls.append((source, page))
            return await original(keyword, source=source, page=page, **kwargs)

        monkeypatch.setattr(maishou88.maishou, "search", spy)
        await api.get("/api/v1/search", params={"keyword": KEYWORD, "page": 3, "source": 0})

        fanned = [(s, p) for s, p in calls if s in ALL_CHANNELS]
        assert fanned, calls
        assert {p for _, p in fanned} == {3}, fanned
        assert {s for s, _ in fanned} == ALL_CHANNELS, fanned
        # 关联查询仍恒为第 1 页
        assert all(p == 1 for s, p in calls if s not in ALL_CHANNELS), calls


class TestExplicitChannelCost:
    async def test_explicit_channel_never_touches_other_channels(
        self, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """显式渠道**只查它自己**——这是"用户筛选不被越权"的成本侧证据。

        只断言 ``channels_covered == {2}`` 不够：扇出若"查了 7 家但只显示 2"，
        覆盖范围看起来正确，上游却被多打了 6 次。

        次数不是 1：命中映射表时主查询之外还会派生**关联查询**（耗材），
        它同样用用户指定的渠道（见 ``test_search_source.py`` 的既有权衡）。
        所以断言的是"**没有任何一次打到别的渠道**"，而不是"总共只发一次"。
        """
        calls: list[int] = []
        original = maishou88.maishou.search

        async def spy(keyword: str, source: int = 0, page: int = 1, **kwargs):
            calls.append(source)
            return await original(keyword, source=source, page=page, **kwargs)

        monkeypatch.setattr(maishou88.maishou, "search", spy)
        await api.get("/api/v1/search", params={"keyword": KEYWORD, "source": 2})

        assert calls, "应当有上游调用"
        assert all(s == 2 for s in calls), f"不该给其它渠道发请求：{calls}"
        # 主查询 + 关联查询 == 调用次数；扇出会让它变成 7 倍
        assert len(calls) <= 3, f"次数应等于本次查询条数，而非渠道数：{calls}"

