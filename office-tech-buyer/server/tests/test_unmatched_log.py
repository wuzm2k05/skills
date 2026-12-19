"""未命中日志（``logs/unmatched.log``）：格式、注入防护、滚动、跨分片读取。

对应 `codereview.md` 存量第 5 条与意见2：
- ``log_unmatched`` 未清洗换行 → 用户输入能"伪造"出一条独立记录（日志注入）；
- ``unmatched_stats`` 用非贪婪正则从定宽文本里抠关键词，遇到含 ``| IP:`` 的输入会截碎；
- ``read_lines(limit)`` 原来是"全读进内存再切片"，起不到内存保护作用。
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator

import pytest

from app.services import category_engine as engine


def writer(tmp_path: Path, *, max_bytes: int, backups: int) -> engine.SizeRotatingLog:
    return engine.SizeRotatingLog(tmp_path / "u.log", max_bytes, backups)


@contextmanager
def log_dir(tmp_path: Path, **overrides) -> Iterator[None]:
    """把未命中日志指到临时目录（可顺带覆盖其它日志配置项）。

    ``unmatched_log()`` 按 ``(路径, 分片上限, 备份数)`` 做配置指纹，变了就自动重建
    写入器——所以只替换 ``log_dir`` 就能让 ``log_max_bytes`` 等覆盖项生效。
    """
    original = engine.settings
    engine.settings = replace(original, log_dir=tmp_path, **overrides)
    try:
        yield
    finally:
        engine.settings = original


class TestLineFormat:
    def test_matches_documented_shape(self, tmp_path: Path) -> None:
        with log_dir(tmp_path):
            line = engine.log_unmatched("奔图 P2200", "127.0.0.1", extra="source=0 page=1")
        assert re.match(
            r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[UNMATCHED\] Keyword: 奔图 P2200"
            r" \| IP: 127\.0\.0\.1 \| source=0 page=1$",
            line,
        ), line
        assert (tmp_path / "unmatched.log").read_text(encoding="utf-8").strip() == line

    def test_keyword_truncated_to_bounded_length(self, tmp_path: Path) -> None:
        with log_dir(tmp_path):
            line = engine.log_unmatched("长" * 5000)
        limit = engine.settings.unmatched_keyword_max_chars
        assert len(line.encode("utf-8")) < 1000
        assert "…(截断)" in line
        assert line.count("长") <= limit

    def test_empty_keyword_becomes_blank(self, tmp_path: Path) -> None:
        with log_dir(tmp_path):
            line = engine.log_unmatched("")
        assert "Keyword:  | IP:" in line


class TestInjectionDefense:
    """关键词是用户自由输入，绝不能因为换行而"多写一行"。"""

    def test_newline_is_escaped_into_one_line(self, tmp_path: Path) -> None:
        forged = "[2026-01-01 00:00:00] [UNMATCHED] Keyword: 伪造词 | IP: 9.9.9.9"
        with log_dir(tmp_path):
            engine.log_unmatched(f"奔图 P2200\n{forged}")

        lines = (tmp_path / "unmatched.log").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1, f"1 条输入应只落 1 行，实得 {len(lines)}"
        # 伪造的那段仍可见（便于排查），但已被 ⏎ 粘在同一行里，不会被当成新记录解析
        assert "伪造词" in lines[0]
        assert lines[0].count("[UNMATCHED]") == 2  # 原文里的那份 + 我们加的前缀

    def test_carriage_return_also_escaped(self, tmp_path: Path) -> None:
        with log_dir(tmp_path):
            engine.log_unmatched("含回车\r的东西")
        lines = (tmp_path / "unmatched.log").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert "\r" not in lines[0]

    def test_ip_and_extra_are_sanitized_too(self, tmp_path: Path) -> None:
        """``extra`` 由调用方拼（含 source/page），同样不能带换行进去。"""
        with log_dir(tmp_path):
            engine.log_unmatched("正常词", "1.1.1.1\n伪造", extra="source=0\npage=1")
        lines = (tmp_path / "unmatched.log").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1


class TestStatsParsing:
    def test_stats_aggregate_and_deduplicate(self, tmp_path: Path) -> None:
        with log_dir(tmp_path):
            for _ in range(3):
                engine.log_unmatched("重复未命中词")
            engine.log_unmatched("另一个未命中词")
            stats = engine.unmatched_stats()
        assert stats["total"] == 4
        assert stats["unique"] == 2
        assert stats["top_keywords"][0] == {"keyword": "重复未命中词", "count": 3}

    def test_keyword_containing_pipe_and_ip_marker_is_read_intact(self, tmp_path: Path) -> None:
        """**回归存量第5条**：关键词里含 ``| IP:`` 时不能被切碎。

        非贪婪正则 ``Keyword:\\s*(.*?)\\s*\\|\\s*IP:`` 会在第一个 ``| IP:`` 处收手，
        把 ``HP | IP: 1.2.3.4`` 读成 ``HP``。取**最后一个** ``| IP:`` 才稳定——
        末尾那段是我们拼的，用户输入只可能出现在它前面。
        """
        tricky = "HP | IP: 1.2.3.4 假分隔"
        with log_dir(tmp_path):
            engine.log_unmatched(tricky)
            stats = engine.unmatched_stats()
        assert stats["unique"] == 1
        assert stats["top_keywords"][0]["keyword"] == tricky

    def test_keyword_containing_keyword_prefix_is_read_intact(self, tmp_path: Path) -> None:
        with log_dir(tmp_path):
            engine.log_unmatched("提前出现 Keyword: 字样的词")
            stats = engine.unmatched_stats()
        assert stats["top_keywords"][0]["keyword"] == "提前出现 Keyword: 字样的词"

    def test_stats_include_rotated_slices(self, tmp_path: Path) -> None:
        """统计口径要跨分片，否则补映射表的效果会被滚动吃掉。"""
        # 每行约 40 字节 → 上限 120 约放 2 行，写 12 行必然滚动出分片
        with log_dir(tmp_path, log_max_bytes=120, log_backup_count=2):
            for index in range(12):
                engine.log_unmatched(f"词-{index:02d}")
            stats = engine.unmatched_stats()
        assert stats["total"] > 0
        assert len(stats["log_files"]) > 1, "应已滚动出历史分片"
        names = {row["keyword"] for row in stats["top_keywords"]}
        # 最新的在（读的确实是尾部），旧的也至少保留一条（跨分片并集）
        assert "词-11" in names, names
        assert any(name.startswith("词-0") for name in names), names

    def test_stats_survive_corrupt_lines(self, tmp_path: Path) -> None:
        """半行/乱码不该让统计抛异常。"""
        target = tmp_path / "unmatched.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("完全不是我们的格式\n[2026-01-01 00:00:00] [UNMATCHED] Keyword: 好词 | IP: 1.1.1.1\n", encoding="utf-8")
        with log_dir(tmp_path):
            stats = engine.unmatched_stats()
        assert stats["total"] == 2          # 两行都在（总数不为 0）
        assert stats["top_keywords"] == [{"keyword": "好词", "count": 1}]


class TestRotation:
    def test_rotates_and_keeps_backup_count(self, tmp_path: Path) -> None:
        log = writer(tmp_path, max_bytes=100, backups=2)
        for index in range(30):
            log.append(f"line-{index:03d}")
        assert (tmp_path / "u.log.1").exists()
        assert (tmp_path / "u.log.2").exists()
        assert not (tmp_path / "u.log.3").exists()

    def test_zero_backups_truncates_current_only(self, tmp_path: Path) -> None:
        log = writer(tmp_path, max_bytes=100, backups=0)
        for index in range(30):
            log.append(f"line-{index:03d}")
        assert not (tmp_path / "u.log.1").exists()
        assert log.path.stat().st_size <= 100

    def test_zero_max_bytes_disables_rotation(self, tmp_path: Path) -> None:
        log = writer(tmp_path, max_bytes=0, backups=2)
        for index in range(50):
            log.append(f"line-{index:03d}")
        assert not (tmp_path / "u.log.1").exists()
        assert log.path.stat().st_size > 200

    def test_lines_are_never_split(self, tmp_path: Path) -> None:
        """滚动必须按整行发生，不能读出半行。"""
        log = writer(tmp_path, max_bytes=200, backups=3)
        for index in range(120):
            log.append(f"line-{index:03d}")
        for line in log.read_lines():
            assert line.startswith("line-")
            assert len(line) == len("line-000")

    def test_write_failure_is_swallowed(self, tmp_path: Path, monkeypatch) -> None:
        """磁盘只读/配额耗尽时不能让接口失败。"""
        log = writer(tmp_path, max_bytes=100, backups=1)

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "open", boom)
        log.append("should not raise")   # 不应抛异常


class TestReadTail:
    """``read_lines(limit)`` 必须**从最新分片倒着读、凑满即停**。

    原来它把全部历史分片（默认最多 6 × 8 MiB）读进内存后再切片，``limit``
    起不到任何内存保护作用；而且 ``read_entries`` 还配合 ``lines[:limit]``
    取到了**最旧**的一批。
    """

    def test_limit_returns_tail_across_slices(self, tmp_path: Path) -> None:
        log = writer(tmp_path, max_bytes=200, backups=3)
        for index in range(120):
            log.append(f"line-{index:03d}")

        assert log.read_lines()[-1] == "line-119"
        assert log.read_lines(limit=3) == ["line-117", "line-118", "line-119"]
        # 跨分片边界：当前分片只有 10 行，取 12 条必然跨片
        assert log.read_lines(limit=12) == [f"line-{i:03d}" for i in range(108, 120)]

    def test_limit_beyond_total_returns_everything(self, tmp_path: Path) -> None:
        log = writer(tmp_path, max_bytes=200, backups=3)
        for index in range(5):
            log.append(f"line-{index:03d}")
        assert log.read_lines(limit=100) == [f"line-{i:03d}" for i in range(5)]

    def test_limit_ignores_empty_slices(self, tmp_path: Path) -> None:
        """缺失/空的中间分片要被跳过，不能少读。"""
        log = writer(tmp_path, max_bytes=200, backups=3)
        for index in range(40):
            log.append(f"line-{index:03d}")
        # 删掉中间的某个分片
        for slice_path in (tmp_path / "u.log.2", tmp_path / "u.log.3"):
            if slice_path.exists():
                slice_path.unlink()
        assert log.read_lines(limit=5) == [f"line-{i:03d}" for i in range(35, 40)]

    def test_missing_file_returns_empty(self, tmp_path: Path) -> None:
        log = writer(tmp_path, max_bytes=200, backups=3)
        assert log.read_lines() == []
        assert log.read_lines(limit=5) == []

    def test_unreadable_slice_is_skipped(self, tmp_path: Path, monkeypatch) -> None:
        """某个分片读不了时只记告警，其余分片照常返回。"""
        log = writer(tmp_path, max_bytes=1000, backups=0)
        log.append("good-line")
        real_open = Path.open

        def flaky(self, *args, **kwargs):
            if str(self).endswith("u.log"):
                raise OSError("locked")
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", flaky)
        assert log.read_lines() == []      # 读不了 → 当作暂无日志
