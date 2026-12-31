"""跨路由的契约：``preview`` 与 ``buy_url`` 解耦、访问日志上下文、参数边界。

这些是 `codereview.md` 意见8 的核心——**"图片相关的任何失败都不能影响购买链接"**
是本接口对用户最硬的一条承诺，必须逐条钉住。
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.config import settings
from app.services import api_log
from app.services.preview import MAX_PIC_URL_CHARS

CDN = "https://img.alicdn.com"


def read_api_log() -> list[dict]:
    return api_log.read_entries()


class TestBuyUrlNeverBlockedByImage:
    """逐条证明：图片失败的各种形态都不会让 ``buy_url`` 消失。"""

    @pytest.mark.parametrize(
        ("pic_url", "why"),
        [
            (f"{CDN}/origin800.jpg", "CDN 静默回原图"),
            (f"{CDN}/redirect.jpg", "重定向到内网"),
            (f"{CDN}/garbage.jpg", "返回非图片内容"),
            (f"{CDN}/hugebytes.jpg", "响应体过大"),
            (f"{CDN}/vp8bad.jpg", "VP8 起始码损坏"),
            ("https://evil.example.com/x.jpg", "白名单之外"),
            ("not-a-url", "根本不是 URL"),
            ("http://[bad", "畸形 URL"),
            ("", "空值"),
            (f"{CDN}/{'a' * (MAX_PIC_URL_CHARS + 100)}.jpg", "超长（业务层限额）"),
        ],
    )
    async def test_buy_url_survives_every_image_failure(
        self, api: httpx.AsyncClient, pic_url: str, why: str
    ) -> None:
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "jd210001", "pic_url": pic_url}
        )
        body = r.json()

        assert r.status_code == 200, f"{why}：不该是 {r.status_code}"
        assert body["status"] == "OK", f"{why}：{body}"
        assert body["data"]["preview"] is None, f"{why}：这张图不该被判通过"
        assert body["data"]["buy_url"] == "https://item.example.com/jd210001", why

    async def test_preview_failure_does_not_500(self, api: httpx.AsyncClient, monkeypatch) -> None:
        """探测内部抛异常时，``detail`` 仍要 200 并返回链接（旁路失败绝不冒泡）。"""
        from app.api.v1 import detail as detail_module

        async def boom(*args, **kwargs):
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(detail_module.preview_probe, "build_preview", boom)
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd210001", "pic_url": f"{CDN}/a.jpg"},
        )
        body = r.json()
        assert r.status_code == 200
        assert body["data"]["buy_url"] == "https://item.example.com/jd210001"
        assert body["data"]["preview"] is None
        assert any("probe_error" in w for w in body["warnings"])

    async def test_oversized_pic_url_is_400_free(self, api: httpx.AsyncClient) -> None:
        """**回归意见8a**：长度限制不能放在路由层，否则超长 URL 直接 422。"""
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd210001",
                    "pic_url": f"{CDN}/{'a' * 5000}.jpg"},
        )
        assert r.status_code == 200, "超长 pic_url 不该触发 422"
        assert r.json()["data"]["buy_url"]


class TestPreviewWidthBoundary:
    """尺寸由宿主声明；服务端能吸附的就吸附，离谱的才拒。

    设计意图（见 `preview.snap_width` 与 `/api/v1/meta`）：前端可能是豆包、
    WorkBuddy 或别的，都不该去背 CDN 的尺寸表。所以「不在支持集里」**不是错误**，
    而是就近吸附；只有超出合理范围（``preview_width_min/max``）才 400。
    """

    async def test_default_width_is_24(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        assert r.json()["data"]["preview"]["width"] == 24

    @pytest.mark.parametrize("width", [16, 24, 30, 40, 48, 60, 64, 80, 100, 128, 160, 200, 320])
    async def test_supported_widths_honoured_exactly(
        self, api: httpx.AsyncClient, width: int
    ) -> None:
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "210001", "preview_width": width}
        )
        assert r.status_code == 200
        assert r.json()["data"]["preview"]["width"] == width

    @pytest.mark.parametrize(
        ("requested", "expected"),
        [(23, 24), (25, 24), (26, 24), (28, 30), (44, 40), (56, 60), (96, 100), (150, 160)],
    )
    async def test_unsupported_but_reasonable_widths_snap(
        self, api: httpx.AsyncClient, requested: int, expected: int
    ) -> None:
        """被 CDN 拒的尺寸（28/44/56…）不该变成"没图"，而是就近吸附。

        `preview.width` 报的是**吸附后**的实际尺寸——宿主按这个字段布局，
        不是按它请求的那个值。
        """
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "210001", "preview_width": requested},
        )
        assert r.status_code == 200, requested
        preview = r.json()["data"]["preview"]
        assert preview is not None, requested
        assert preview["width"] == expected, (requested, preview)

    @pytest.mark.parametrize("width", [0, -1, 1, 8, 321, 9999, 100000])
    async def test_out_of_range_widths_rejected(self, api: httpx.AsyncClient, width: int) -> None:
        """超出生理范围的离谱值才拒——吸附只对"合理但 CDN 不认"的值有意义。"""
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "210001", "preview_width": width}
        )
        assert r.status_code == 400
        assert "preview_width" in r.json()["detail"]

    async def test_non_integer_width_rejected(self, api: httpx.AsyncClient) -> None:
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "210001", "preview_width": "abc"}
        )
        assert r.status_code == 422


class TestDetailNonImageParams:
    async def test_missing_required_params(self, api: httpx.AsyncClient) -> None:
        assert (await api.get("/api/v1/detail", params={"source": 2})).status_code == 422
        assert (await api.get("/api/v1/detail", params={"id": "1"})).status_code == 422

    async def test_source_out_of_range(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 100, "id": "1"})
        assert r.status_code == 422

    async def test_id_length_bounded(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "x" * 65})
        assert r.status_code == 422

    async def test_unauthorized_channel_keeps_image_but_flags_link(
        self, api: httpx.AsyncClient
    ) -> None:
        """拼多多（上游未授权转链）：链接拿不到，但图仍可能取到——两者互不牵连。"""
        r = await api.get(
            "/api/v1/detail",
            params={"source": 3, "id": "310001", "pic_url": f"{CDN}/a.jpg"},
        )
        body = r.json()
        assert body["data"]["buy_url"] == ""
        assert body["data"]["preview"] is not None
        assert any("未授权" in w for w in body["warnings"])


class TestApiLogContext:
    """路由通过 ``request.state.api_log`` 补的字段，最终要出现在落盘的那一行里。"""

    async def test_search_line_carries_match_context(self, api: httpx.AsyncClient) -> None:
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a", "source": 0})
        entry = read_api_log()[-1]
        assert entry["matched"] is True
        assert entry["category"] == "多功能一体机"
        assert entry["matched_by"] == "consumables"
        assert entry["queries"] >= 1
        assert entry["count"] > 0
        # source=0 扇出后覆盖 7 家——日志里的 channels 是**实际**拿到的渠道
        assert entry["channels"] == [1, 2, 3, 4, 5, 7, 8]
        assert "惠普 M126a" in entry["query_keywords"]
        assert entry["failed_queries"] == []

    async def test_search_line_flags_failed_queries(self, api: httpx.AsyncClient, install_upstream) -> None:
        """某条关联查询挂了要能看出来（否则只看到一个"成功"的 total）。"""
        await install_upstream(search_fail_times=10)
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        entry = read_api_log()[-1]
        assert entry["failed_queries"] == ["UPSTREAM_ERROR"]

    async def test_unmatched_line_carries_reason(self, api: httpx.AsyncClient) -> None:
        await api.get("/api/v1/search", params={"keyword": "未知冷门设备型号123"})
        entry = read_api_log()[-1]
        assert entry["matched"] is False
        assert entry["matched_by"] == "none"

    async def test_detail_line_carries_outcome(self, api: httpx.AsyncClient) -> None:
        await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd210001", "pic_url": f"{CDN}/a.jpg"},
        )
        entry = read_api_log()[-1]
        assert entry["has_link"] is True
        assert entry["has_preview"] is True
        assert entry["preview_reason"] is None
        assert entry["params"]["pic_url_host"] == "img.alicdn.com"

    async def test_detail_upstream_error_path_still_tagged(self, api: httpx.AsyncClient) -> None:
        """**回归意见8c**：提前返回（两条上游都空）也要留上下文。"""
        # conftest 对 ``jd`` 前缀 id 返回 data=null（模拟京东未授权），
        # 同时 source=3 拿不到转链 → 两边皆空
        r = await api.get("/api/v1/detail", params={"source": 3, "id": "jd-nothing"})
        assert r.json()["status"] == "UPSTREAM_ERROR"
        entry = read_api_log()[-1]
        assert entry["upstream_error"] is True
        assert entry["has_link"] is False
        assert entry["has_preview"] is False

    async def test_malformed_pic_url_still_logged(self, api: httpx.AsyncClient) -> None:
        """**回归意见3**：畸形 URL 不能让整行日志丢失。"""
        await api.get(
            "/api/v1/detail", params={"source": 2, "id": "jd210001", "pic_url": "http://[bad"}
        )
        entry = read_api_log()[-1]
        assert entry["path"] == "/api/v1/detail"
        assert entry["params"]["pic_url_host"] == "invalid"

    async def test_pic_url_raw_value_never_logged(self, api: httpx.AsyncClient) -> None:
        """只记 host：原值又长又无查询意义，且不该把完整 CDN 地址抄进日志。"""
        raw = f"{CDN}/bao/uploaded/i1/{'x' * 200}.jpg"
        await api.get(
            "/api/v1/detail", params={"source": 2, "id": "jd210001", "pic_url": raw}
        )
        entry = read_api_log()[-1]
        assert "pic_url" not in entry["params"]
        assert "x" * 50 not in json.dumps(entry, ensure_ascii=False)

    async def test_long_id_is_trimmed(self, api: httpx.AsyncClient) -> None:
        """**回归意见5**：所有参数值都要截断，单行才真正有界。"""
        await api.get("/api/v1/detail", params={"source": 2, "id": "A" * 3000})
        entry = read_api_log()[-1]
        recorded = entry["params"]["id"]
        assert len(recorded) <= settings.api_log_value_max_chars + len("…(截断)")
        assert recorded.endswith("…(截断)")


class TestOpsEndpointsAreNotBlocking:
    """两个运维接口是**同步 def**，由 FastAPI 丢线程池，不在事件循环里跑。

    这条不能用"响应变慢"直接断言（测试里没有真实 IO 压力），所以断言的是
    **路由函数本身不是协程函数**——这是"不会被事件循环阻塞"的结构性保证。
    """

    def test_ops_handlers_are_sync_functions(self) -> None:
        import inspect

        from app.api.v1 import consumable

        assert not inspect.iscoroutinefunction(consumable.api_log_stats)
        assert not inspect.iscoroutinefunction(consumable.api_log_search)

    async def test_stats_and_search_respond(self, api: httpx.AsyncClient) -> None:
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        stats = (await api.get("/api/v1/ops/api-log/stats")).json()["stats"]
        assert stats["total"] >= 1
        hits = (await api.get("/api/v1/ops/api-log/search", params={"q": "惠普"})).json()["hits"]
        assert hits and hits[0]["keyword"] == "惠普 M126a"

class TestMetaExposesSearchCapabilities:
    """``/meta`` 要下发**调用方需要据此决策**的平台知识。

    客户端不该抄一份"页面上限是几""扇出覆盖哪几家""渠道会出现哪些状态"——
    这些都由服务端持有（``skill-server-boundary.md`` §2.5 的同一原则）。
    """

    async def test_meta_carries_search_block(self, api: httpx.AsyncClient) -> None:
        body = (await api.get("/api/v1/meta")).json()
        search = body.get("search")
        assert search, body

        assert search["max_page"] == settings.max_page
        # page 的语义要机器可读：第 N 页 = 各渠道各取第 N 页的并集
        assert search["page_semantics"] == "each_channel_nth_page"
        # 上游默认池（说明"为什么需要扇出"）
        assert search["default_channels"] == [1, 2, 3]

        fanout = search["fanout"]
        assert fanout["enabled"] is True
        assert [c["value"] for c in fanout["channels"]] == settings.fanout_channels
        # 客户端要按这个枚举写"未覆盖/没货"的措辞
        assert fanout["channel_statuses"] == [
            "OK", "NO_RESULTS", "UPSTREAM_ERROR", "TIMEOUT"
        ]
        assert fanout["request_timeout_seconds"] == settings.fanout_upstream_timeout
        assert fanout["budget_seconds"] == settings.search_budget_seconds

    async def test_meta_does_not_leak_ops_data(self, api: httpx.AsyncClient) -> None:
        """``/meta`` 只回能力，不回运维数据（日志路径、映射表条数之类）。"""
        blob = json.dumps((await api.get("/api/v1/meta")).json(), ensure_ascii=False)
        for leaked in ("log_path", "unmatched.log", "api.log", "mappings"):
            assert leaked not in blob, leaked

