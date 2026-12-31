"""反馈接口：LLM 把"这次出问题了"总结后上报，服务端只落盘。

对应 ``POST /api/v1/feedback``。这个接口**没有业务价值**——它不改善任何一次查询，
价值全在"事后能看到用户究竟遇到了什么"。因此这里钉住的不是功能，而是两件事：

1. **落盘的形态必须稳**：一行一条 JSONL、单行有界、坏 ``stage`` 不丢整条反馈、
   落盘失败/关闭写入都不该让调用方把它当失败；
2. **隐私边界不许被顺手放宽**：反馈正文（``summary``）是本服务唯一接收的
   "用户侧文本"，它**绝不能**经中间件漏进 ``api.log``（那份日志是给运维按聚合看的）。

第 2 条用一个回归用例钉死（``TestPrivacyBoundary``）——它是新增 body 记日志、
或把 ``summary`` 塞进 ``request.state.api_log`` 时唯一会拦住你的地方。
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
from app.services import feedback_log


@contextmanager
def patch_settings(**overrides) -> Iterator[None]:
    """临时替换各模块看到的配置。

    与 ``test_api_log.patch_settings`` 同一手法，但**多带上两个模块**：

    - ``app.services.feedback_log`` 是本文件的主角，只换 ``app_main`` 与 ``api_log``
      会让它的写入器继续指向真实的 ``logs/feedback.log``；
    - ``app.api.v1.feedback`` 是路由本身，它自己 import 了一份 ``settings``
      （``feedback_enabled`` 就是在这里读的），忘了它会得到"以为关掉了、其实没关"的
      假结果——``TestDisabledAndFailureModes`` 正是被这一条绊住过。

    **基准取"当前生效的那份"，而不是模块级全局的 ``settings``**：``isolate_api_log``
    已经把 ``log_dir`` 换成了本条用例的 ``tmp_path``，而全局 ``settings`` 里的
    ``log_dir`` 是**真实的** ``server/logs``。从全局重建会让隔离失效——曾经就是
    这样把 ``{"path":"/api/v1/feedback"}`` 那一行写进了线上的 ``logs/api.log``
    （用例全绿，只是把真实日志搅浑了，所以很难发现）。
    """
    from app.api.v1 import feedback as feedback_route

    modules = (api_log, feedback_log, feedback_route, app_main)
    originals = [module.settings for module in modules]
    # 任取一个模块当前生效的实例即可：``isolate_api_log`` 把这几处换成了同一份
    patched = replace(feedback_log.settings, **overrides)
    for module in modules:
        module.settings = patched  # type: ignore[misc]
    try:
        yield
    finally:
        for module, original in zip(modules, originals):
            module.settings = original  # type: ignore[misc]


def read_lines() -> list[str]:
    """读反馈日志的全部**非空行**（不解析——行数本身是断言目标）。"""
    return feedback_log.feedback_writer().read_lines()


def read_entries() -> list[dict]:
    return [json.loads(line) for line in read_lines()]


def api_log_entries() -> list[dict]:
    return [json.loads(line) for line in api_log.api_log_writer().read_lines() if line.strip()]


@pytest.fixture(autouse=True)
def clean_feedback_log(isolate_api_log: None) -> None:
    """每条用例前清空反馈日志（含滚动分片），并重置写入器。

    **显式依赖 ``isolate_api_log``**：那个夹具把 ``feedback_log.settings`` 换到了本
    条用例专属的 ``tmp_path``，本夹具必须**在它之后**才拿到正确的目录。不写这个依赖，
    本夹具读到的会是**真实的** ``server/logs``，于是每跑一条用例就把线上的
    ``feedback.log`` 删一次——而这份日志恰恰是最不该被测试搅浑的东西。
    """
    log_dir = feedback_log.settings.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    feedback_log.reset_feedback_log()
    for stale in log_dir.glob(f"{feedback_log.settings.feedback_log.name}*"):
        stale.unlink()
    yield
    for stale in log_dir.glob(f"{feedback_log.settings.feedback_log.name}*"):
        stale.unlink()
    feedback_log.reset_feedback_log()


class TestResponseShape:
    """响应就是 ``{"status": 0, "error_msg": ""}`` 两个字段，别的什么都没有。

    这一节存在的理由是**"少"本身是契约**：反馈是旁路，调用方不该为它写任何分支，
    所以既不能有 ``recorded`` 这种需要解释的字段，也不能有回显（``stage`` / ``stages``）。
    """

    async def test_success_returns_only_status_and_error_msg(self, api: httpx.AsyncClient) -> None:
        r = await api.post("/api/v1/feedback", json={"summary": "用户抱怨搜不到兼容硒鼓"})
        assert r.status_code == 200
        assert r.json() == {"status": 0, "error_msg": ""}

    async def test_missing_summary_is_still_200_with_error_msg(self, api: httpx.AsyncClient) -> None:
        """没带 summary 是**唯一**会有 ``error_msg`` 的情形，但它**不是**一个 HTTP 错误。

        理由：这条接口的全部价值在那一句总结上，缺了它这条反馈确实没意义——但
        那也不该变成 4xx。反馈是旁路，任何失败信号都可能被宿主 AI 读成"主流程坏了"。
        """
        r = await api.post("/api/v1/feedback", json={})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == 0
        assert body["error_msg"]  # 有值
        assert read_lines() == []

    async def test_disabled_still_returns_empty_error_msg(self, api: httpx.AsyncClient) -> None:
        """服务端把落盘关掉**不算错误**：接口好好的，只是不写盘而已。"""
        with patch_settings(feedback_enabled=False):
            r = await api.post("/api/v1/feedback", json={"summary": "出问题了"})
        assert r.status_code == 200
        assert r.json() == {"status": 0, "error_msg": ""}
        assert read_lines() == []

    async def test_no_validation_error_page(self, api: httpx.AsyncClient) -> None:
        """**任何**请求体都不能让 FastAPI 返回 422 错误页。

        这是路由**手工解析 body、不用 Pydantic 模型**的原因：模型只要有一处不合规
        （未知键、类型不对、超长）就会回 422，而宿主 AI 拿到一个自己看不懂、又要为
        它写分支的错误体，正好违背"旁路不该要求调用方做任何事"。

        下面的 body 覆盖三种"以前会 422"的形态：类型不对、未知键、超长；
        再加上空体、坏 JSON、顶层不是对象（那三种连解析都过不去）。
        """
        for payload in (
            {},
            {"summary": ""},
            {"summary": "   "},                    # 全空白等同没有
            {"summary": "x" * 100000},             # 超长只截断，不拒绝
            {"summary": "ok", "exit_code": "not-an-int"},   # 类型不对 → 丢掉该字段
            {"summary": "ok", "stage": ["search"]},         # 同上
            {"summary": "ok", "whatever": {"a": 1}},        # 未知键 → 丢弃
        ):
            r = await api.post("/api/v1/feedback", json=payload)
            assert r.status_code == 200, (payload, r.status_code)

    async def test_unparseable_body_is_no_summary(self, api: httpx.AsyncClient) -> None:
        """空体 / 坏 JSON / 顶层不是对象：**都等同于没带 summary**，仍是 200。"""
        for content, ctype in (
            (b"", "application/json"),
            (b"not json at all", "application/json"),
            (b"[1,2,3]", "application/json"),
            (b'"just a string"', "application/json"),
        ):
            r = await api.post("/api/v1/feedback", content=content, headers={"content-type": ctype})
            assert r.status_code == 200, (content, r.status_code)
            assert r.json() == {"status": 0, "error_msg": r.json()["error_msg"]}
            assert r.json()["error_msg"]
    async def test_bad_auxiliary_fields_do_not_lose_the_feedback(
        self, api: httpx.AsyncClient
    ) -> None:
        """``exit_code`` / ``stage`` / ``keyword`` 类型不对时只丢**那个字段**，总结照常落盘。"""
        r = await api.post(
            "/api/v1/feedback",
            json={"summary": "总结是好的一句", "exit_code": "2", "stage": {"a": 1}, "keyword": 42},
        )
        assert r.status_code == 200
        assert r.json()["error_msg"] == ""

        entry = read_entries()[0]
        assert entry["summary"] == "总结是好的一句"
        assert "exit_code" not in entry        # 不是整数 → 丢
        assert entry["stage"] == "other"       # dict → 当作没给 → 归一成 other
        assert entry["keyword"] == "42"        # 数字有信息量 → 转成字符串保留


class TestRecorded:
    async def test_writes_one_line_with_all_fields(self, api: httpx.AsyncClient) -> None:
        """一次上报 = 一行，字段齐全：谁、什么时候、哪一步、说了什么、退出码。"""
        r = await api.post(
            "/api/v1/feedback",
            json={
                "summary": "用户抱怨搜不到某型号的兼容硒鼓，两轮兜底后仍无官方店结果",
                "stage": "search",
                "exit_code": 2,
                "keyword": "奔图 P2200",
            },
            headers={"user-agent": "office-tech-buyer-skill/1.3.6"},
        )

        assert r.status_code == 200
        assert r.json() == {"status": 0, "error_msg": ""}

        assert len(read_lines()) == 1
        entry = read_entries()[0]
        assert entry["summary"].startswith("用户抱怨搜不到")
        assert entry["stage"] == "search"
        assert entry["exit_code"] == 2
        assert entry["keyword"] == "奔图 P2200"
        assert entry["ua"] == "office-tech-buyer-skill/1.3.6"
        assert entry["ip"]  # 测试客户端给出 127.0.0.1 或 testclient
        assert entry["ts"]

    async def test_only_whitelisted_keys_are_kept(self, api: httpx.AsyncClient) -> None:
        """请求体里多带的键一律丢弃：调用方塞不进任意上下文。

        这是 ``api_log._params_of`` 的同一条原则。宿主 AI 很容易"顺手"把整段会话
        上下文塞进来，而这条通道**只该收一句总结**——白名单是唯一的结构性兜底。
        """
        r = await api.post(
            "/api/v1/feedback",
            json={
                "summary": "搜索返回空结果",
                "stage": "search",
                # 下面这些都不该出现在任何一行里
                "user_words": "用户说：这什么破玩意儿",
                "phone": "13800000000",
                "chat_history": ["...", "..."],
                "traceback": "Traceback (most recent call last)",
            },
        )
        assert r.status_code == 200

        line = read_lines()[0]
        for leaked in ("user_words", "13800000000", "chat_history", "Traceback"):
            assert leaked not in line, line


class TestStageNormalization:
    @pytest.mark.parametrize(
        "stage,expected",
        [("search", "search"), ("DETAIL-BATCH", "detail-batch"), (" Search ", "search")],
    )
    async def test_known_stage_is_normalized(
        self, api: httpx.AsyncClient, stage: str, expected: str
    ) -> None:
        """大小写/空白归一后再比对——免得 ``Search`` 与 ``search`` 被算成两类。

        **归一的结果只在落盘的日志里**，响应里不回显（响应只有 status/error_msg）。
        """
        await api.post("/api/v1/feedback", json={"summary": "x", "stage": stage})
        assert read_entries()[0]["stage"] == expected

    async def test_unknown_stage_becomes_other_without_error(self, api: httpx.AsyncClient) -> None:
        """未知 ``stage`` 归一成 ``other`` 而**不报错**。

        一个拼错的枚举值不该让整条反馈被丢掉——那恰恰是我们最想拿到的信息
        （"LLM 认为的出错步骤"是我们没预料到的环节）。
        """
        r = await api.post("/api/v1/feedback", json={"summary": "x", "stage": "nonsense"})
        assert r.status_code == 200
        assert r.json()["error_msg"] == ""
        assert read_entries()[0]["stage"] == "other"

    async def test_missing_stage_is_other(self, api: httpx.AsyncClient) -> None:
        await api.post("/api/v1/feedback", json={"summary": "x"})
        assert read_entries()[0]["stage"] == "other"


class TestLengthIsBounded:
    async def test_overlong_summary_is_truncated_not_rejected(self, api: httpx.AsyncClient) -> None:
        """超长总结**截断存下**，而不是拒绝整条。

        反馈的全部价值就在这一句总结上，把它整条丢掉比截断更糟；截断标记让运维
        一眼看出"这条被砍过"。
        """
        r = await api.post("/api/v1/feedback", json={"summary": "长" * 2000})
        assert r.status_code == 200
        assert r.json()["error_msg"] == ""

        entry = read_entries()[0]
        limit = settings.feedback_summary_max_chars
        assert len(entry["summary"]) <= limit + len("…(截断)")
        assert entry["summary"].endswith("…(截断)")

    async def test_blank_summary_is_no_summary(self, api: httpx.AsyncClient) -> None:
        """只有空白的 summary 等同没有：它一个字的信息都没有。"""
        for blank in ("", "   ", "\n\t "):
            r = await api.post("/api/v1/feedback", json={"summary": blank})
            assert r.status_code == 200
            assert r.json()["error_msg"], repr(blank)
        assert read_lines() == []

    async def test_newline_stays_on_one_line(self, api: httpx.AsyncClient) -> None:
        """总结里带换行必须是**一行**——否则反馈日志的"一行一条"契约就断了。

        断言行数而不是"字符串包含换行"：JSON 的 ``\\n`` 转义让两者看起来一样，
        只有数行数才能测到"真的没断行"。
        """
        await api.post("/api/v1/feedback", json={"summary": "第一行\n第二行\n第三行"})

        lines = read_lines()
        assert len(lines) == 1, lines
        assert read_entries()[0]["summary"] == "第一行\n第二行\n第三行"


class TestFailureModesStayInvisible:
    async def test_unwritable_path_still_returns_plain_success(
        self, api: httpx.AsyncClient, tmp_path: Path
    ) -> None:
        """落盘失败对调用方**完全不可见**：响应与成功时一模一样。

        把日志目录指向一个**文件**（不是目录）来制造必然的写入失败——``append``
        内部吞掉 OSError，路由层再兜一层。调用方拿到的仍是 ``{"status": 0,
        "error_msg": ""}``：反馈是旁路，它写不进去不该变成任何信号。
        """
        blocker = tmp_path / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")

        with patch_settings(log_dir=blocker):
            feedback_log.reset_feedback_log()
            r = await api.post("/api/v1/feedback", json={"summary": "出问题了"})

        assert r.status_code == 200
        assert r.json() == {"status": 0, "error_msg": ""}


class TestRolling:
    async def test_log_rotates_on_size(self, api: httpx.AsyncClient, tmp_path: Path) -> None:
        """按大小滚动：反馈被刷只表现为滚动，文件不会无限增长。

        一行反馈实测约 180~230 字节。分片上限取 600 → 每片约 3 行；
        ``backup_count=2`` 共留 3 个分片。写 12 条必然滚出 ``.1``。
        """
        with patch_settings(
            log_dir=tmp_path, feedback_log_max_bytes=600, feedback_log_backup_count=2
        ):
            feedback_log.reset_feedback_log()
            for index in range(12):
                await api.post(
                    "/api/v1/feedback",
                    json={"summary": f"第 {index:02d} 条问题总结", "stage": "search"},
                )

            assert (tmp_path / "feedback.log.1").exists()
            # 最新一条仍读得到（读的是跨分片并集，不是只看当前分片）
            summaries = [entry["summary"] for entry in feedback_log.read_entries()]
            assert "第 11 条问题总结" in summaries


class TestPrivacyBoundary:
    """**回归防线**：反馈正文不得经任何其它路径落盘。

    把这条写成测试而不是注释，是因为"顺手把 body 记进 api.log"看起来完全无害，
    而且改的是一个与本功能无关的文件（``app/main.py`` 的中间件）。
    """

    async def test_summary_never_reaches_api_log(self, api: httpx.AsyncClient) -> None:
        """``api.log`` 里那条 ``POST /api/v1/feedback`` **不含 summary**。

        中间件只记查询参数、不记请求体；路由补充的 ``extra`` 也刻意只放
        ``stage`` 与 ``summary_length``。两条加起来，用户侧文本只存在于
        ``feedback.log`` 一份——而那份不给任何端点读。
        """
        secret = "用户原话：这什么破玩意儿，还我钱"
        await api.post("/api/v1/feedback", json={"summary": secret, "stage": "search"})

        entries = api_log_entries()
        assert len(entries) == 1
        entry = entries[0]
        assert entry["path"] == "/api/v1/feedback"
        # 反馈没有查询参数（一切都走 body），所以这行**连 ``params`` 键都没有**：
        # 中间件只在真有参数时才写它。断言键不存在本身就是"body 没被记走"的证据。
        assert "params" not in entry, entry.get("params")

        dumped = json.dumps(entry, ensure_ascii=False)
        assert secret not in dumped, dumped
        assert "破玩意儿" not in dumped, dumped

        # 上下文是有的，但只有"长度"与"哪一步"——足以定位，不足以还原内容
        assert entry["stage"] == "search"
        assert entry["summary_length"] == len(secret)
        # 而反馈文件里确实是原文（证明上面那条断言不是"两处都没写进去"的假通过）
        assert read_entries()[0]["summary"] == secret


class TestOpsSurfaces:
    async def test_health_exposes_log_path_and_rotation(self, api: httpx.AsyncClient) -> None:
        """``/health`` 给出路径与滚动状态：运维据此直接去读原文。"""
        r = await api.get("/health")
        info = r.json()["feedback_log"]

        assert info["enabled"] is True
        assert info["path"].endswith("feedback.log")
        assert info["max_bytes"] > 0
        assert info["backup_count"] >= 0
        assert "jsonl" in info["format"]
        # **不回任何条目**（连聚合都不给）：这文件装的是用户侧文本
        assert "entries" not in info
        assert "samples" not in info

    async def test_feedback_is_not_advertised_in_meta(self, api: httpx.AsyncClient) -> None:
        """``/meta`` 只回**能力**，运维面（日志路径之类）不在这里。"""
        r = await api.get("/api/v1/meta")
        assert "feedback" not in json.dumps(r.json(), ensure_ascii=False)


class TestNoReadEndpoint:
    async def test_no_get_route_exists(self, api: httpx.AsyncClient) -> None:
        """刻意**没有读取端点**：与 ``unmatched.log`` / ``api.log`` 同等对待。

        运维读文件即可。多一个读端点就多一个"用户侧文本被接口回传"的面，
        而且这个接口没有正当的调用方（它不属于任何客户端流程）。
        """
        assert (await api.get("/api/v1/feedback")).status_code == 405
        assert (await api.get("/api/v1/ops/feedback")).status_code == 404
