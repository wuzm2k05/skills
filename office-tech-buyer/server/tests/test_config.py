"""配置解析：环境变量 → ``Settings`` 的边界与健壮性。

重点覆盖 `codereview.md` 意见12a 那一类**会直接搞崩服务启动**的默认值解析：
``isdigit()`` 对 Unicode 数字返回 True 而 ``int()`` 收不下，会抛 ValueError；
``"0"`` 会让 ``preview_width=0`` 成为合法值，进而把所有缩略图判失败。
"""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from app import config

from app.config import Settings, settings


def settings_from_env(**env: str) -> Settings:
    """在干净的环境变量基础上构造一份 ``Settings``（不污染当前进程配置）。"""
    saved = {k: os.environ.get(k) for k in env}
    try:
        for key, value in env.items():
            os.environ[key] = value
        return Settings()
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TestPreviewWidths:
    """``OFFICE_BUYER_PREVIEW_WIDTHS`` 是可被运维写错的地方，必须扛住。"""

    def test_defaults_cover_a_useful_range(self) -> None:
        """默认值要一次覆盖到 320px：前端可能是豆包、WorkBuddy 或别的，
        不该每接一个新宿主都来改服务端配置。"""
        widths = settings_from_env().preview_widths
        assert min(widths) == 16
        assert max(widths) == 320
        assert 24 in widths and 48 in widths and 64 in widths   # 常见宿主尺寸
        assert widths == sorted(widths), "应有序，便于人读"
        # 夹在中间、CDN 不认的尺寸（28/44/56）**刻意不在**白名单里——
        # 它们由 snap_width 就近吸附
        assert 28 not in widths and 44 not in widths and 56 not in widths

    def test_accepts_multiple_ascii_ints(self) -> None:
        assert settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS="24,48,64").preview_widths == [24, 48, 64]

    def test_whitespace_tolerated(self) -> None:
        assert settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS=" 24 , 48 ").preview_widths == [24, 48]

    @pytest.mark.parametrize("raw", ["²", "٣", "１２"])
    def test_unicode_digits_rejected(self, raw: str) -> None:
        """Unicode 数字 ``isdigit()`` 为 True 但 ``int()`` 抛 ValueError。

        只判 ``isdigit()`` 的话，这个**默认值求值**会直接把服务启动搞崩
        （``Settings()`` 在 import 时就构造）。
        """
        # 单独放一个非法值：应被过滤掉，而不是抛异常
        assert settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS=raw).preview_widths == []

    def test_mixed_values_filtered_not_fatal(self) -> None:
        """混着非法值时只丢掉非法部分，不崩。"""
        result = settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS="24,²,0,48,abc,٣,-8").preview_widths
        assert result == [24, 48]

    def test_zero_rejected(self) -> None:
        """``0`` 不会崩，但会让 ``_dims_ok`` 恒为 False（所有图都取不到），要挡掉。"""
        assert settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS="0").preview_widths == []

    def test_negative_rejected(self) -> None:
        assert settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS="-24").preview_widths == []

    def test_non_numeric_rejected(self) -> None:
        assert settings_from_env(OFFICE_BUYER_PREVIEW_WIDTHS="abc").preview_widths == []


class TestNumericAndBoolParsing:
    """其余数值/布尔项的容错：写错就用默认值，不该崩。"""

    def test_invalid_int_falls_back_to_default(self) -> None:
        assert settings_from_env(OFFICE_BUYER_MAX_ITEMS_PER_QUERY="abc").max_items_per_query == 40

    def test_invalid_float_falls_back_to_default(self) -> None:
        assert settings_from_env(OFFICE_BUYER_PREVIEW_TIMEOUT="abc").preview_timeout == 3.0

    @pytest.mark.parametrize("raw", ["1", "true", "yes", "on", "Y"])
    def test_truthy_bools(self, raw: str) -> None:
        assert settings_from_env(OFFICE_BUYER_API_LOG_ENABLED=raw).api_log_enabled is True

    @pytest.mark.parametrize("raw", ["0", "false", "no", "off", "n"])
    def test_falsy_bools(self, raw: str) -> None:
        assert settings_from_env(OFFICE_BUYER_API_LOG_ENABLED=raw).api_log_enabled is False

    def test_empty_string_uses_default(self) -> None:
        """空环境变量等同"没设"，不能变成空字符串——否则 ``int("")`` 会炸。"""
        parsed = settings_from_env(OFFICE_BUYER_LOG_MAX_BYTES="", PORT="")
        assert parsed.log_max_bytes == 5 * 1024 * 1024
        assert parsed.port == 11443


class TestDerivedPaths:
    """派生路径必须都落在同一个 log_dir 下（运维按目录去读日志）。"""

    def test_all_logs_under_log_dir(self, tmp_path) -> None:
        patched = replace(settings, log_dir=tmp_path)
        assert patched.unmatched_log == tmp_path / "unmatched.log"
        assert patched.api_log == tmp_path / "api.log"

    def test_data_files_under_data_dir(self, tmp_path) -> None:
        patched = replace(settings, data_dir=tmp_path)
        assert patched.consumables_file == tmp_path / "consumables.json"
        assert patched.server_hardware_file == tmp_path / "server_hardware.json"
        assert patched.paper_spec_file == tmp_path / "paper_spec.json"

    def test_api_log_name_overridable(self) -> None:
        parsed = settings_from_env(OFFICE_BUYER_API_LOG_NAME="access.jsonl")
        assert parsed.api_log.name == "access.jsonl"

    def test_unmatched_keyword_truncation_is_bounded(self) -> None:
        assert 0 < settings.unmatched_keyword_max_chars <= 200


class TestDefaults:
    def test_version_reflects_current_release(self) -> None:
        """加了 preview 与 api_log 之后版本号要对得上，便于线上认部署。"""
        assert settings.app_version == "1.3.0"

    def test_cors_default_is_wildcard(self) -> None:
        assert settings.cors_origins == ["*"]

    def test_cors_origins_parsed_from_csv(self) -> None:
        parsed = settings_from_env(
            OFFICE_BUYER_CORS_ORIGINS="https://a.example.com, https://b.example.com"
        )
        assert parsed.cors_origins == ["https://a.example.com", "https://b.example.com"]

    def test_api_prefix(self) -> None:
        assert settings.api_prefix == "/api/v1"

    def test_upstream_defaults_point_at_production(self) -> None:
        assert settings.upstream_search_url.startswith("https://appapi.maishou88.com/")
        assert settings.upstream_detail_url.startswith("https://appapi.maishou88.com/")

    def test_preview_defaults(self) -> None:
        """默认值要保证：缺省 24、探测超时紧于上游、缓存有上限且 TTL 适中。"""
        assert settings.preview_width == 24
        assert settings.preview_timeout < settings.upstream_timeout
        assert settings.preview_cache_max_entries > 0
        assert settings.preview_cache_ttl > 0
        # 瞬时故障 TTL 必须显著短于正常 TTL（否则 CDN 抖一下就让商品长期没图）
        assert settings.preview_cache_transient_ttl < settings.preview_cache_ttl
        assert settings.preview_concurrency >= 1
        # 缺省尺寸必须落在支持集与范围内，否则默认请求自己就出不了图
        assert settings.preview_width in settings.preview_widths
        assert settings.preview_width_min <= settings.preview_width <= settings.preview_width_max

    def test_api_log_defaults(self) -> None:
        assert settings.api_log_enabled is True
        assert settings.api_log_max_bytes > settings.log_max_bytes
        assert settings.api_log_backup_count >= 0
        assert settings.api_log_value_max_chars > 0

class TestFanoutSettings:
    """扇出配置的解析与钳制：环境变量是运维唯一入口，必须有测试钉住。"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1,2,oops,8", [1, 2, 8]),        # 坏项逐个丢弃，而不是整串退回默认
            ("1,2,3", [1, 2, 3]),             # 显式砍到三家（关掉扇出等价于上游默认池）
            ("", [1, 2, 3, 4, 5, 7, 8]),      # 空串 = 没配置 → 默认全 7 家
            ("2", [2]),
        ],
    )
    def test_fanout_channels_parsing(self, monkeypatch, raw: str, expected: list[int]) -> None:
        monkeypatch.setenv("OFFICE_BUYER_FANOUT_CHANNELS", raw)
        patched = config.Settings()
        assert patched.fanout_channels == expected

    def test_max_page_is_clamped_to_at_least_one(self, monkeypatch) -> None:
        """``MAX_PAGE=0`` 不能让接口自锁：``page=1`` 也会被 400 拒掉。"""
        monkeypatch.setenv("OFFICE_BUYER_MAX_PAGE", "0")
        assert config.Settings().max_page == 1

    def test_budget_exceeds_single_request_timeout(self) -> None:
        """总预算必须大于单请求上限，否则"给每家一次机会"是假的。"""
        assert settings.search_budget_seconds > settings.fanout_upstream_timeout

    def test_fanout_retries_is_at_least_one(self) -> None:
        """至少尝试一次——0 会让扇出静默变成"从不发请求"。"""
        assert settings.fanout_upstream_retries >= 1

    def test_fanout_timeout_is_tighter_than_global(self) -> None:
        """扇出的单请求上限必须紧于全局：7 家要挤在同一个客户端窗口里。"""
        assert settings.fanout_upstream_timeout <= settings.upstream_timeout

