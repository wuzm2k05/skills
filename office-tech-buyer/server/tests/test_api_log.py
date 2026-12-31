"""API 访问日志：每一次接口调用都要留下一行可回看的记录。

覆盖：
1. 每次调用都落盘，且**区分得开**（接口、关键词、渠道、命中与否、状态、耗时）；
2. ``/health``、``/docs`` 等探活路径不记（否则噪声淹没真实查询）；
3. 失败路径也记（4xx/5xx 同样是一行）——"查了什么但没查到"最该看；
4. 隐私边界：``pic_url`` 只记 host 不留原值；``/ops/api-log/search`` 脱敏不回 IP；
5. 统计接口只回聚合、不回 IP 列表与原文；
6. 关键词里的 ``|``、``Keyword:`` 等字符**不会破坏解析**（这是 JSONL 而非定宽文本的理由）。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator

import httpx
import pytest

from app import main as app_main
from app.config import settings
from app.services import api_log


@contextmanager
def patch_settings(**overrides) -> Iterator[None]:
    """临时替换各模块看到的配置。

    ``Settings`` 是 frozen dataclass，只能整对象替换；中间件与日志写入器都是按
    模块级 ``settings`` 取值，所以这几处都要一起换。
    """
    modules = (api_log, app_main)
    originals = [module.settings for module in modules]
    patched = replace(settings, **overrides)
    for module in modules:
        module.settings = patched  # type: ignore[misc]
    try:
        yield
    finally:
        for module, original in zip(modules, originals):
            module.settings = original  # type: ignore[misc]


def read_lines() -> list[dict]:
    """读当前写入器落盘的全部行并解析为对象。"""
    lines = api_log.api_log_writer().read_lines()
    return [json.loads(line) for line in lines if line.strip()]


@pytest.fixture(autouse=True)
def clean_api_log() -> None:
    """每条用例前清空 API 日志（含滚动分片），并重置写入器。"""
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    api_log.reset_api_log()
    for stale in settings.log_dir.glob(f"{settings.api_log.name}*"):
        stale.unlink()
    yield
    for stale in settings.log_dir.glob(f"{settings.api_log.name}*"):
        stale.unlink()
    api_log.reset_api_log()


class TestSearchIsLogged:
    async def test_records_keyword_and_match_result(self, api: httpx.AsyncClient) -> None:
        """``search`` 一行里要能看出：谁、什么时候、查了什么词、命中没有、几条。"""
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a", "source": 0, "page": 1})

        rows = read_lines()
        assert len(rows) == 1
        entry = rows[0]

        assert entry["path"] == "/api/v1/search"
        assert entry["method"] == "GET"
        assert entry["params"]["keyword"] == "惠普 M126a"
        assert entry["params"]["source"] == "0"
        assert entry["matched"] is True
        assert entry["queries"] >= 1
        assert entry["count"] > 0
        assert entry["status"] == 200
        assert isinstance(entry["ms"], (int, float))
        assert entry["ip"]  # 测试客户端会给出 127.0.0.1 或 testclient

    async def test_records_unmatched_keyword(self, api: httpx.AsyncClient) -> None:
        """未命中是最该回看的部分：``matched: false`` 必须落在日志里。"""
        await api.get("/api/v1/search", params={"keyword": "未知冷门型号XYZ", "source": 0})

        entry = read_lines()[-1]
        assert entry["params"]["keyword"] == "未知冷门型号XYZ"
        assert entry["matched"] is False
        assert entry["matched_by"] == "none"

    async def test_records_channels_actually_covered(self, api: httpx.AsyncClient) -> None:
        """记的是**实际覆盖**的渠道（不是请求参数），便于回看"那次到底搜了哪几家"。

        ``source=0`` 扇出后覆盖全部 7 家——这正是"记的是实际数据"的最好证明：
        上游对 ``sourceType=0`` 只回 1/2/3，是多出来的那四家由服务端补齐的。
        """
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        entry = read_lines()[-1]
        assert entry["channels"] == [1, 2, 3, 4, 5, 7, 8]


class TestDetailIsLogged:
    async def test_records_goods_id_and_outcome(self, api: httpx.AsyncClient) -> None:
        """``detail`` 一行要能看出：查的哪条商品、拿到链接没有、有没有图。"""
        await api.get(
            "/api/v1/detail",
            params={
                "source": 2,
                "id": "jd210001",
                "pic_url": "https://img.alicdn.com/bao/uploaded/i1/jd210001.jpg",
            },
        )

        entry = read_lines()[-1]
        assert entry["path"] == "/api/v1/detail"
        assert entry["params"]["id"] == "jd210001"
        assert entry["has_link"] is True
        assert entry["has_preview"] is True

    async def test_pic_url_records_host_only(self, api: httpx.AsyncClient) -> None:
        """``pic_url`` 是又长又无查询意义的 CDN 地址：只记 host，不记原值。

        但 host 本身有用——它能回答"缩略图探测集中在哪些 CDN"，也是排查
        "某个 CDN 是不是挂了"的入口。
        """
        raw = "https://img.alicdn.com/bao/uploaded/i1/very-long-path-1234567890.jpg"
        await api.get("/api/v1/detail", params={"source": 2, "id": "jd210001", "pic_url": raw})

        entry = read_lines()[-1]
        assert entry["params"]["pic_url_host"] == "img.alicdn.com"
        assert "very-long-path" not in json.dumps(entry, ensure_ascii=False)

    async def test_records_preview_failure_reason(self, api: httpx.AsyncClient) -> None:
        """拿不到图时，原因枚举要落到日志里（不然无法回答"为什么整列都没图"）。"""
        await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-x", "pic_url": "https://img.alicdn.com/origin800.jpg"},
        )

        entry = read_lines()[-1]
        assert entry["has_preview"] is False
        assert entry["preview_reason"] == "size_mismatch"


class TestFailurePathsAreLogged:
    async def test_validation_error_is_logged(self, api: httpx.AsyncClient) -> None:
        """422 也要记：参数被拒本身是有价值的信号（客户端在乱传）。"""
        await api.get("/api/v1/search", params={"keyword": ""})
        entry = read_lines()[-1]
        assert entry["path"] == "/api/v1/search"
        assert entry["status"] == 422
        # **空值也要记下来**：只记非空值的话，运维看到一行 422 却不知道是哪个参数空的。
        # 「出现过但为空」本身就是"客户端有 bug"的信号，恰恰是 422 的成因。
        assert "keyword" in entry["params"]
        assert entry["params"]["keyword"] == ""

    async def test_unsupported_preview_width_is_logged(self, api: httpx.AsyncClient) -> None:
        await api.get("/api/v1/detail", params={"source": 2, "id": "210001", "preview_width": 9999})
        entry = read_lines()[-1]
        assert entry["status"] == 400
        assert entry["params"]["preview_width"] == "9999"


class TestNoiseIsFiltered:
    @pytest.mark.parametrize("path", ["/health", "/", "/docs", "/openapi.json"])
    async def test_probe_paths_are_not_logged(self, api: httpx.AsyncClient, path: str) -> None:
        """探活与文档会被高频轮询，记了只会把真实查询淹没。"""
        await api.get(path)
        assert read_lines() == []


class TestKeywordIsRobust:
    async def test_keyword_with_pipe_and_label_survives(self, api: httpx.AsyncClient) -> None:
        """关键词里的 ``|``、``Keyword:`` 不会破坏解析。

        这正是不用 ``unmatched.log`` 那种定宽文本的原因：``unmatched_stats`` 靠正则
        从行里抠关键词，碰到这类用户输入必然误判。JSONL 的字段边界由 JSON 保证。
        """
        evil = "HP | Keyword: 假的 | IP: 1.2.3.4"
        await api.get("/api/v1/search", params={"keyword": evil})

        entry = read_lines()[-1]
        assert entry["params"]["keyword"] == evil
        assert entry["ip"] != "1.2.3.4"  # 没被伪造的"IP"污染

        # 统计出来的 Top 关键词也必须是原文，不能被切碎
        stats = api_log.stats()
        assert stats["top_keywords"][0]["name"] == evil

    async def test_overlong_keyword_is_truncated(self, api: httpx.AsyncClient) -> None:
        """关键词是用户自由输入，长度不可控：单行必须有界。"""
        long_keyword = "长" * 5000
        await api.get("/api/v1/search", params={"keyword": long_keyword})

        entry = read_lines()[-1]
        recorded = entry["params"]["keyword"]
        assert len(recorded) <= settings.api_log_value_max_chars + len("…(截断)")
        assert recorded.endswith("…(截断)")


class TestOpsEndpoints:
    async def test_stats_returns_aggregates_only(self, api: httpx.AsyncClient) -> None:
        """统计只回聚合：**不得**出现调用方 IP 列表或逐条原文。"""
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        await api.get("/api/v1/search", params={"keyword": "戴尔 R750"})

        r = await api.get("/api/v1/ops/api-log/stats")
        stats = r.json()["stats"]

        assert stats["total"] >= 3
        assert {row["name"] for row in stats["by_path"]} >= {"/api/v1/search"}
        assert stats["by_status"]["200"] >= 3
        assert {row["name"] for row in stats["top_keywords"]} >= {"惠普 M126a", "戴尔 R750"}

        body = json.dumps(stats, ensure_ascii=False)
        # 聚合结果里不该出现 IP 字面量（unique_ip 只给数）
        assert "127.0.0.1" not in body
        assert "testclient" not in body

    async def test_search_endpoint_is_redacted(self, api: httpx.AsyncClient) -> None:
        """按关键词回看时，只给时间/关键词/渠道/命中，**不回** IP 与 UA。"""
        await api.get("/api/v1/search", params={"keyword": "奔图 P2200", "source": 2})

        r = await api.get("/api/v1/ops/api-log/search", params={"q": "奔图"})
        hits = r.json()["hits"]

        assert hits
        assert hits[0]["keyword"] == "奔图 P2200"
        assert hits[0]["source"] == "2"
        # 断言**字典键**而不是 ``json.dumps`` 的子串——后者太脆弱：
        # 关键词里只要含 "iPad"/"Huawei" 之类就会让 `"ip" not in text` 误报失败。
        assert all("ip" not in hit and "ua" not in hit for hit in hits)

        # 查不到的行不应返回
        r = await api.get("/api/v1/ops/api-log/search", params={"q": "不存在的关键词"})
        assert r.json()["count"] == 0


class TestRollingAndHealth:
    async def test_log_rotates_on_size(self, api: httpx.AsyncClient, tmp_path: Path) -> None:
        """按大小滚动，且**统计口径包含历史分片**（补齐映射表的效果不会被滚动吃掉）。

        一行 API 日志实测约 **283 字节**（``search`` 那行带命中信息）。分片上限取
        600 字节 → 每片约 2 行；``backup_count=2`` 共留 3 个分片 ≈ 6 行。
        写 12 行必然把最早的几行滚掉，但**被保留的分片仍要读得到**。
        """
        with patch_settings(
            log_dir=tmp_path, api_log_max_bytes=600, api_log_backup_count=2
        ):
            api_log.reset_api_log()
            for index in range(12):
                await api.get("/api/v1/search", params={"keyword": f"关键词-{index:02d}"})

            assert (tmp_path / "api.log.1").exists()

            stats = api_log.stats()
            assert stats["total"] > 0
            # 分片被正确拼接：既能读到较旧的分片，也能读到最新的
            assert len(stats["log_files"]) > 1
            names = {row["name"] for row in stats["top_keywords"]}
            assert "关键词-11" in names, f"最新一条应在统计里：{names}"
            # 旧的被保留了至少一条（证明读的是跨分片并集，不是只看当前分片）
            assert any(name.startswith("关键词-0") for name in names), names

    async def test_health_exposes_log_path_and_rotation(self, api: httpx.AsyncClient) -> None:
        """``/health`` 要给出日志路径与滚动状态：运维据此直接去读原文。"""
        r = await api.get("/health")
        info = r.json()["api_log"]

        assert info["enabled"] is True
        assert info["path"].endswith("api.log")
        assert info["max_bytes"] > 0
        assert info["backup_count"] >= 0
        assert "jsonl" in info["format"]


class TestDisabled:
    async def test_middleware_can_be_turned_off(self, api: httpx.AsyncClient) -> None:
        """``OFFICE_BUYER_API_LOG_ENABLED=0`` 时完全不落盘（隐私要求高的部署可关）。"""
        with patch_settings(api_log_enabled=False):
            await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        assert read_lines() == []
