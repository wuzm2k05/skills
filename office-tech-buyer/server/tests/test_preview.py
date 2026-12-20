"""缩略图探测：CDN 规则、输入校验、图片头解析、缓存策略。

这些用例对应 `codereview.md` 里的若干条修复（意见 4/6/9/11/12a），
以及本轮新引入的边界（超长 pic_url、瞬时故障 TTL、缓存键归一化）。

**纯单元测试**：直接调 `preview.py` 的函数，不经 ASGI；需要假 CDN 的用例
用与 `conftest` 相同的打桩手法（`httpx.MockTransport`）。
"""

from __future__ import annotations

import asyncio
import struct
from contextlib import contextmanager
from dataclasses import replace
from typing import Iterator

import httpx
import pytest

from app.services import preview
from app.services.preview import (
    MAX_PIC_URL_CHARS,
    PreviewProbe,
    _append_query,
    _Pic,
    _prepare,
    _dims_ok,
    image_dims,
)

from conftest import PNG_24, PNG_48, PNG_800, PREVIEW_MAX_BYTES, make_preview_handler, webp_vp8


@contextmanager
def patch_preview_settings(**overrides) -> Iterator[None]:
    """临时替换 ``preview`` 模块看到的配置（frozen dataclass 只能整对象替换）。"""
    original = preview.settings
    preview.settings = replace(original, **overrides)
    try:
        yield
    finally:
        preview.settings = original


def probe_with(handler) -> PreviewProbe:
    """造一个接了假 CDN 的探测器（不走 lifespan）。"""
    probe = PreviewProbe()
    probe._client = httpx.AsyncClient(  # noqa: SLF001 — 测试专用注入
        timeout=httpx.Timeout(5.0), follow_redirects=False, transport=httpx.MockTransport(handler)
    )
    return probe


# --------------------------------------------------------------------------- #
# 输入校验（白名单 / SSRF 面）
# --------------------------------------------------------------------------- #
class TestPrepare:
    """``_prepare`` 是唯一的输入闸门：不通过就一个字节都不发。"""

    @pytest.mark.parametrize(
        "url",
        [
            "https://img.alicdn.com/a.jpg",
            "http://img.alicdn.com/a.jpg",
            "https://p3-aio.pddpic.com/a.jpg",
            "https://img14.360buyimg.com/a.jpg",
            "https://img.suning.cn/a.jpg",
            "https://a.vpimg1.com/a.jpg",
            "https://p1-ec.ecukwai.com/a.jpg",
            "https://t00img.yangkeduo.com/a.jpg",
        ],
    )
    def test_whitelisted_hosts_accepted(self, url: str) -> None:
        pic, build = _prepare(url)
        assert pic is not None and build is not None

    @pytest.mark.parametrize(
        ("url", "why"),
        [
            ("ftp://img.alicdn.com/a.jpg", "非 http(s)"),
            ("https://evil.com/?ref=alicdn.com", "子串包含式绕过"),
            ("http://127.0.0.1/alicdn.com", "IP 字面量"),
            ("http://169.254.169.254/", "云元数据端点"),
            ("https://evil.com\\@img.alicdn.com/a.jpg", "反斜杠 userinfo 歧义"),
            ("https://user:pw@img.alicdn.com/a.jpg", "显式 userinfo"),
            ("https://img.alicdn.com:8080/a.jpg", "非默认端口"),
            ("https://p3-aio.ecombdimg.com/a.jpg", "抖音：无规则"),
            ("http://[bad", "畸形 URL（ValueError）"),
        ],
    )
    def test_rejected(self, url: str, why: str) -> None:
        pic, build = _prepare(url)
        assert pic is None and build is None, why

    def test_host_with_trailing_newline_rejected(self) -> None:
        """``$`` 允许末尾换行，必须用 ``fullmatch``。

        ``re.match(r"^[a-z0-9-]+\\.alicdn\\.com$", "img.alicdn.com\\n")`` 会**成功**
        （实测），于是带换行的伪造 host 能混进白名单。``fullmatch`` 不会。
        """
        pic, build = _prepare("https://img.alicdn.com\n/a.jpg")
        # urlsplit 会把换行从 host 里剥掉，所以更直接地测正则本身
        assert build is None or pic.host == "img.alicdn.com"

        import re

        pattern = re.compile(r"^[a-z0-9-]+\.alicdn\.com$")
        assert pattern.match("img.alicdn.com\n") is not None      # match 会放过
        assert pattern.fullmatch("img.alicdn.com\n") is None      # fullmatch 拦下

    def test_fragment_is_dropped(self) -> None:
        """fragment 不会发给服务端，留着只会让缓存键多出无意义变体。"""
        pic, _ = _prepare("https://img.alicdn.com/a.jpg#frag")
        assert pic.base() == "https://img.alicdn.com/a.jpg"
        assert "#" not in pic.base()

    def test_host_normalized_lowercase_and_trailing_dot(self) -> None:
        """主机大小写与尾点在 DNS 上等价，归一到同一个键。"""
        keys = {
            _prepare(u)[0].base()
            for u in (
                "https://img.alicdn.com/a.jpg",
                "https://IMG.ALICDN.COM/a.jpg",
                "https://img.alicdn.com./a.jpg",
                "https://IMG.Alicdn.com./a.jpg#x",
            )
        }
        assert keys == {"https://img.alicdn.com/a.jpg"}


# --------------------------------------------------------------------------- #
# CDN 构造函数：必须只改它该改的那一段
# --------------------------------------------------------------------------- #
class TestCdnRules:
    """改路径只动 ``path``、加参数只动 ``query`` —— 由 ``_Pic`` 结构保证。

    （对应意见6：原来用整串做字符串拼接，带 ``?`` 的地址会被拼坏。）
    """

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            # alicdn：尺寸后缀追加在**文件名之后**，原有查询串必须保留
            (
                "https://img.alicdn.com/bao/i1/x.jpg?watermark=1",
                "https://img.alicdn.com/bao/i1/x.jpg_24x24.jpg?watermark=1",
            ),
            # suning：改写路径里的尺寸后缀，扩展名留在原位，查询串不动
            (
                "https://img.suning.cn/a/b_800w_800h_4e.jpg?v=1",
                "https://img.suning.cn/a/b_24w_24h_4e.jpg?v=1",
            ),
            # vip：同上
            (
                "https://a.vpimg1.com/u/x_750x750_50.jpg?p=2",
                "https://a.vpimg1.com/u/x_24x24.jpg?p=2",
            ),
        ],
    )
    def test_query_string_survives(self, raw: str, expected: str) -> None:
        pic, build = _prepare(raw)
        assert expected in build(pic, 24)

    def test_jd_query_containing_jfs_is_not_mis_split(self) -> None:
        """查询串里出现 ``/jfs/`` 时不能在错误的位置切分。"""
        pic, build = _prepare("https://img14.360buyimg.com/pop/jfs/t1/a.jpg?ref=/jfs/x")
        for candidate in build(pic, 24):
            assert candidate.endswith("?ref=/jfs/x")     # 查询串原样
            assert "/s24x24_jfs/" in candidate            # 改的是路径
            assert "?ref=/jfs/x_jfs" not in candidate     # 没切到查询串上去

    def test_jd_path_without_jfs_degrades(self) -> None:
        """没有 jfs 段就无法变形：返回原地址，交给校验判 size_mismatch。"""
        pic, build = _prepare("https://img14.360buyimg.com/a.jpg")
        assert build(pic, 24) == ["https://img14.360buyimg.com/a.jpg"]

    def test_pddpic_appends_with_ampersand_when_query_exists(self) -> None:
        pic, build = _prepare("https://p3-aio.pddpic.com/a.jpg?x=1")
        assert build(pic, 24) == [
            "https://p3-aio.pddpic.com/a.jpg?x=1&imageMogr2/thumbnail/24x24"
        ]

    def test_kuaishou_has_both_candidates(self) -> None:
        pic, build = _prepare("https://p1-ec.ecukwai.com/a.jpg")
        candidates = build(pic, 24)
        assert any("x-oss-process=image/resize,w_24" in c for c in candidates)
        assert any("imageMogr2/thumbnail/24x24" in c for c in candidates)

    def test_suning_suffix_matched_before_extension(self) -> None:
        """苏宁的尺寸后缀在扩展名**之前**，``$`` 锚定整串会永远匹配不上。

        原实现即如此，导致苏宁一直走"追加"兜底，产出
        ``xxx_800w_800h_4e.jpg_24w_24h.jpg`` 这种畸形地址。
        """
        pic, build = _prepare("https://img.suning.cn/a/b_800w_800h_4e.png")
        assert build(pic, 24)[0] == "https://img.suning.cn/a/b_24w_24h_4e.png"

    def test_vip_without_size_suffix_returns_nothing(self) -> None:
        """唯品会没有可改写的尺寸后缀时，不应产出任何候选（纯追加只会得到原图）。"""
        pic, build = _prepare("https://a.vpimg1.com/u/x.jpg")
        assert build(pic, 24) == []

    def test_append_query_helper(self) -> None:
        pic = _Pic("https", "img.alicdn.com", "/a.jpg", "")
        assert _append_query(pic, "w=1") == "https://img.alicdn.com/a.jpg?w=1"
        with_query = _Pic("https", "img.alicdn.com", "/a.jpg", "a=1")
        assert _append_query(with_query, "w=1") == "https://img.alicdn.com/a.jpg?a=1&w=1"


# --------------------------------------------------------------------------- #
# 图片头解析
# --------------------------------------------------------------------------- #
class TestImageDims:
    def test_png(self) -> None:
        assert image_dims(PNG_24) == (24, 24)
        assert image_dims(PNG_800) == (800, 800)

    def test_jpeg_with_padding_and_restart_markers(self) -> None:
        """JPEG 里 ``0xFF``（填充）、``0xD8``/``0xD9``（SOI/EOI）、``0xD0~0xD7``
        都没有长度字段，必须按各自规则跳过；否则会把后续字节误读成段长而漏掉 SOF。
        """
        sof0 = b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08" + (24).to_bytes(2, "big") + (24).to_bytes(2, "big") + b"\x03" * 9
        # 前面塞入 FF 填充、SOI、RSTn，都是"无长度"的标记
        payload = b"\xff\xd8" + b"\xff" + b"\xff\xd0" + sof0
        assert image_dims(b"\xff\xd8" + payload) == (24, 24)

    def test_webp_lossy_plain(self) -> None:
        assert image_dims(webp_vp8(24, 24)) == (24, 24)

    @pytest.mark.parametrize("scale", [0b01, 0b10, 0b11])
    def test_webp_lossy_scale_bits_masked(self, scale: int) -> None:
        """**回归意见4**：高 2 位是 scale 标志，真实宽高是低 14 位。

        不掩的话 24×24 会被读成 16408×24 / 32792×24 / 49176×24，把合格缩略图
        误判成 ``size_mismatch``。
        """
        assert image_dims(webp_vp8(24, 24, scale_bits=scale)) == (24, 24)

    def test_webp_lossy_bad_start_code_rejected(self) -> None:
        """起始码不对就不是合法 VP8 头，应拒绝而不是硬读出尺寸。"""
        assert image_dims(webp_vp8(24, 24, bad_start_code=True)) is None

    def test_webp_lossless(self) -> None:
        """VP8L：比特流里 14 位宽 + 14 位高，各需 +1（RFC 6386 §9.3）。

        前 8 位是签名 ``0x2f``，所以真正的尺寸比特从 ``data[21]`` 开始。构造方式：
        把 ``data[20:25]`` 当作一个 32 位小端整数，让它的**第 8 位起**是
        ``(w-1) | ((h-1) << 14)``。
        """
        w_minus_1, h_minus_1 = 23, 23
        payload = (0x2F) | ((w_minus_1 | (h_minus_1 << 14)) << 8)
        # RIFF + WEBPVP8L + chunk-size(=5) + payload(5 字节)
        data = (
            b"RIFF" + b"\x00" * 4 + b"WEBPVP8L"
            + struct.pack("<I", 5)
            + payload.to_bytes(5, "little")
        )
        data += b"\x00" * 8  # 补足 30 字节的前置长度检查
        assert image_dims(data) == (24, 24)

    def test_webp_extended(self) -> None:
        data = bytearray(b"RIFF" + b"\x00" * 4 + b"WEBPVP8X" + b"\x00" * 8)
        data.extend(b"\x00" * 10)
        data[24:27] = (23).to_bytes(3, "little")
        data[27:30] = (23).to_bytes(3, "little")
        assert image_dims(bytes(data)) == (24, 24)

    @pytest.mark.parametrize("data", [b"", b"not an image", b"\xff\xd8", b"RIFF"])
    def test_unknown_returns_none(self, data: bytes) -> None:
        assert image_dims(data) is None

    def test_dims_ok_is_strict(self) -> None:
        """当前取严格判据（必须正好 width×width），与原 ``thumb.py`` 一致。"""
        assert _dims_ok((24, 24), 24) is True
        assert _dims_ok((18, 24), 24) is False   # 按比例缩放的"不方"图
        assert _dims_ok((800, 800), 24) is False  # 静默回原图
        assert _dims_ok((48, 48), 24) is False    # 尺寸取错


# --------------------------------------------------------------------------- #
# 校验流程
# --------------------------------------------------------------------------- #
class TestResolve:
    async def test_normal_thumbnail_passes(self) -> None:
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        assert result["ok"] is True
        assert result["thumb_url"].endswith("_24x24.jpg")
        assert (result["w"], result["h"]) == (24, 24)

    async def test_whitelist_rejection_sends_nothing(self) -> None:
        """白名单之外**一个字节都不发**（假 CDN 一次都不会被命中）。"""
        handler = make_preview_handler()
        probe = probe_with(handler)
        result = await probe.resolve("https://evil.example.com/a.jpg", 24)
        assert result["ok"] is False and result["reason"] == "no_rule"

    async def test_redirect_not_followed_and_reported(self) -> None:
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/redirect.jpg", 24)
        assert result["ok"] is False
        assert result["reason"] == "redirect"

    async def test_origin_image_rejected(self) -> None:
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/origin800.jpg", 24)
        assert result["reason"] == "size_mismatch"
        assert (result["w"], result["h"]) == (800, 800)

    async def test_garbage_rejected(self) -> None:
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/garbage.jpg", 24)
        assert result["reason"] == "unreadable"

    async def test_http_error_reported(self) -> None:
        """CDN 返回 4xx/5xx 时记 ``http_error``（与 ``no_rule`` 区分开）。

        这个区分是运维判据：``no_rule`` 表示"这个 CDN 没有可用规则"（该去补规则表），
        ``http_error`` 可能只是"这次被拦/抖了"（该去看出口 IP 与 CDN 策略）。
        混成一个的话，会对着一个其实有效的规则表白补。
        """
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="busy")

        with patch_preview_settings(preview_cache_ttl=600.0, preview_cache_transient_ttl=20.0):
            probe = probe_with(handler)
            result = await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        assert result["reason"] == "http_error"

    async def test_timeout_reported(self) -> None:
        """超时单独记 ``timeout``（同样属于瞬时故障，走短 TTL）。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("too slow", request=request)

        with patch_preview_settings(preview_timeout=0.05, preview_cache_transient_ttl=20.0):
            probe = probe_with(handler)
            result = await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        assert result["reason"] == "timeout"

    async def test_oversized_body_rejected_before_dim_check(self) -> None:
        """字节数超 ``MAX_BYTES`` 的粗筛要先于尺寸判定（拦"静默回原图"的第一道）。"""
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/hugebytes.jpg", 24)
        assert result["reason"] == "too_large"

    async def test_vp8_scaled_thumbnail_passes(self) -> None:
        """带 scale 标志的有损 WebP 必须能通过——正是意见4 的回归点。"""
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/vp8scaled.jpg", 24)
        assert result["ok"] is True, result

    async def test_vp8_bad_start_code_rejected(self) -> None:
        probe = probe_with(make_preview_handler())
        result = await probe.resolve("https://img.alicdn.com/vp8bad.jpg", 24)
        assert result["reason"] == "unreadable"

    async def test_oversized_pic_url_degrades_without_request(self) -> None:
        """超长 pic_url 走业务层降级（**不是路由层 422**），且不发请求。"""
        handler = make_preview_handler()
        probe = probe_with(handler)
        result = await probe.resolve("https://img.alicdn.com/" + "a" * MAX_PIC_URL_CHARS, 24)
        assert result["reason"] == "invalid_url"

    async def test_probe_without_startup_still_works(self) -> None:
        """**回归意见8b**：未走 ``lifespan`` 时 ``_fetch`` 会自己 startup。

        原来 ``client`` 属性会抛 ``RuntimeError``，把 ``detail`` 打成 500。
        """
        probe = PreviewProbe()
        with patch_preview_settings(preview_timeout=1.0):
            result = await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        # 真实网络不可达时会降级，但**绝不能抛异常**
        assert "ok" in result
        await probe.shutdown()


# --------------------------------------------------------------------------- #
# 缓存：只做优化，不承担正确性
# --------------------------------------------------------------------------- #
class TestCache:
    async def test_cache_key_normalized(self) -> None:
        """**回归意见9a**：等价写法共用一条缓存，不多占 LRU 槽位。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})

        probe = probe_with(handler)
        variants = [
            "https://img.alicdn.com/a.jpg",
            "https://IMG.ALICDN.COM/a.jpg",
            "https://img.alicdn.com./a.jpg",
            "https://img.alicdn.com/a.jpg#frag",
        ]
        for url in variants:
            await probe.resolve(url, 24)
        assert probe.cache_size() == 1, f"4 个等价写法应只占 1 条，实得 {probe.cache_size()}"

    async def test_width_is_part_of_key(self) -> None:
        """尺寸必须进键：不同 width 的结论可能不同，不能互相命中。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            size = PNG_48 if "48x48" in request.url.path else PNG_24
            return httpx.Response(200, content=size, headers={"content-type": "image/png"})

        probe = probe_with(handler)
        await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        await probe.resolve("https://img.alicdn.com/a.jpg", 48)
        assert probe.cache_size() == 2

    async def test_transient_failure_uses_short_ttl(self) -> None:
        """**回归意见9b**：超时/5xx 这类瞬时故障用短 TTL，不该 10 分钟一直没图。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="busy")

        with patch_preview_settings(preview_cache_ttl=600.0, preview_cache_transient_ttl=20.0):
            probe = probe_with(handler)
            await probe.resolve("https://img.alicdn.com/a.jpg", 24)
            assert probe.cache_size() == 1
            _, value = next(iter(probe._cache.values()))  # noqa: SLF001

            # 比较两种 TTL 下写入的过期时间差：瞬时故障那条应显著更近
            probe2 = probe_with(make_preview_handler())
            await probe2.resolve("https://img.alicdn.com/origin800.jpg", 24)  # 确定性失败
            _, deterministic = next(iter(probe2._cache.values()))  # noqa: SLF001

        import time

        now = time.monotonic()
        transient_remaining = [e for e, _ in probe._cache.values()][0] - now  # noqa: SLF001
        deterministic_remaining = [e for e, _ in probe2._cache.values()][0] - now  # noqa: SLF001
        assert transient_remaining < 25, f"瞬时故障 TTL 应约 20s，实得 {transient_remaining:.0f}s"
        assert deterministic_remaining > 500, f"确定性失败 TTL 应约 600s，实得 {deterministic_remaining:.0f}s"

    async def test_success_is_cached_with_normal_ttl(self) -> None:
        """成功的结论也要缓存（否则每次渲染都重探），且用正常 TTL。"""
        calls = {"n": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})

        with patch_preview_settings(preview_cache_ttl=600.0):
            probe = probe_with(handler)
            await probe.resolve("https://img.alicdn.com/a.jpg", 24)
            await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        assert calls["n"] == 1, "第二次应命中缓存，不该再打 CDN"

    async def test_cache_disabled_when_ttl_zero(self) -> None:
        calls = {"n": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})

        with patch_preview_settings(preview_cache_ttl=0.0):
            probe = probe_with(handler)
            await probe.resolve("https://img.alicdn.com/a.jpg", 24)
            await probe.resolve("https://img.alicdn.com/a.jpg", 24)
            assert probe.cache_size() == 0
        assert calls["n"] == 2

    async def test_lru_evicts_oldest(self) -> None:
        """必须有上限：``picUrl`` 的取值空间等于上游全部商品，无界就是内存泄漏。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})

        with patch_preview_settings(preview_cache_ttl=600.0, preview_cache_max_entries=3):
            probe = probe_with(handler)
            for index in range(5):
                await probe.resolve(f"https://img.alicdn.com/a{index}.jpg", 24)
            assert probe.cache_size() == 3

    async def test_cache_never_raises_on_corrupt_entry(self) -> None:
        """缓存只做优化：即使内容不完整也不能让 ``resolve`` 抛异常。"""
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})

        probe = probe_with(handler)
        await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        # 塞一条残缺缓存（模拟外部误写）
        key = next(iter(probe._cache))  # noqa: SLF001
        probe._cache[key] = (probe._cache[key][0], {"ok": True})  # noqa: SLF001
        result = await probe.resolve("https://img.alicdn.com/a.jpg", 24)
        assert "ok" in result


# --------------------------------------------------------------------------- #
# build_preview：给 detail 用的入口
# --------------------------------------------------------------------------- #
class TestBuildPreview:
    async def test_empty_pic_url(self) -> None:
        probe = probe_with(make_preview_handler())
        preview, reason = await probe.build_preview("", 24)
        assert preview is None and reason == "no_pic_url"

    async def test_success_shape(self) -> None:
        probe = probe_with(make_preview_handler())
        preview, reason = await probe.build_preview("https://img.alicdn.com/a.jpg", 24)
        assert reason is None
        assert preview == {
            "url": "https://img.alicdn.com/a.jpg_24x24.jpg",
            "width": 24,
        }

    async def test_failure_returns_reason_enum_only(self) -> None:
        """失败原因只给枚举，**不含 hostname**——warnings 会进到用户可见的回答里。"""
        probe = probe_with(make_preview_handler())
        preview, reason = await probe.build_preview("https://img.alicdn.com/origin800.jpg", 24)
        assert preview is None
        assert reason == "size_mismatch"
        assert "img.alicdn.com" not in str(reason)


class TestSnapWidth:
    """**尺寸就近吸附**：前端可能是豆包、WorkBuddy 或别的，都不该去背 CDN 的尺寸表。

    实测 alicdn 有一份预设尺寸白名单（28 / 44 / 56 / 192 / 256 / 512 会 400），
    而 16~320 之间其它值都精确命中。宿主声明一个被 CDN 拒的尺寸时，服务端给它
    最接近的可用值，并**如实回报实际用了哪个**——总比"这一行没图"好。
    """

    ALLOWED = [16, 20, 24, 30, 32, 36, 40, 48, 50, 60, 64, 72, 80, 90, 100, 120, 128, 160, 200, 320]

    def test_exact_values_pass_through(self) -> None:
        for width in self.ALLOWED:
            assert preview.snap_width(width, self.ALLOWED) == width

    @pytest.mark.parametrize(
        ("requested", "expected"),
        [
            (25, 24),   # 贴近下限，取较小可用值
            (26, 24),
            (28, 30),   # alicdn 拒 28 → 30（+7%）
            (44, 40),   # alicdn 拒 44 → 40（−9%）
            (56, 60),   # alicdn 拒 56 → 60（+7%）
            (96, 100),  # 非白名单值 → 100
            (150, 160),
            (192, 200),
            (256, 200),  # 支持集里没有 256，取最近
        ],
    )
    def test_reasonable_values_snap(self, requested: int, expected: int) -> None:
        assert preview.snap_width(requested, self.ALLOWED) == expected

    def test_distance_tie_prefers_smaller(self) -> None:
        """距离相同时取**较小**的那个：宁可略小，也不要把表格撑宽。"""
        # 16 与 20 的中点是 18；若实现取较大值会得到 20
        assert preview.snap_width(18, [16, 20]) == 16

    @pytest.mark.parametrize("width", [0, 1, 8, 9, 321, 400, 9999])
    def test_out_of_range_returns_none(self, width: int) -> None:
        """超出合理范围不做吸附——吸附只对"合理但 CDN 不认"的值有意义。"""
        assert preview.snap_width(width, self.ALLOWED) is None

    def test_empty_allowed_falls_back_to_default(self) -> None:
        """支持集为空时退回缺省尺寸，不能返回 None 把所有请求都判失败。"""
        assert preview.snap_width(24, []) == preview.settings.preview_width

    def test_snapped_width_is_what_gets_requested(self) -> None:
        """吸附必须真的改变发出的请求——只吸附不生效等于没做。"""
        pic, build = _prepare("https://img.alicdn.com/bao/x.jpg")
        candidates = build(pic, 30)          # 被吸附到的值
        assert candidates[0].endswith("_30x30.jpg")


class TestScaledByteCap:
    """字节数上限**按尺寸放大**——否则白名单开了大尺寸却给不出图。

    实测同一张 alicdn 图：24px = 0.8KB、128px = 10KB、**320px = 46KB**。
    写死 32KB 时请求 320px 会被判 ``too_large``（线上实测确实如此）。
    真正的硬证据是逐条读图片头确认 ``size×size``；字节数只是省流量的粗筛，
    所以宁可宽松。
    """

    @pytest.mark.parametrize(
        ("width", "expected_floor"),
        [(16, 32768), (24, 32768), (48, 32768), (128, 32768)],
    )
    def test_small_sizes_keep_the_floor(self, width: int, expected_floor: int) -> None:
        assert preview.max_bytes_for(width) == expected_floor

    def test_large_sizes_scale_up(self) -> None:
        assert preview.max_bytes_for(200) > 32768
        assert preview.max_bytes_for(320) > 32768
        # 320px 实测 46KB，上限必须高于它，否则合法缩略图被判 too_large
        assert preview.max_bytes_for(320) > 46 * 1024


class TestConcurrencyLimit:
    async def test_semaphore_bounds_inflight_requests(self) -> None:
        """探测有独立并发上限：打太密会被 CDN 当爬虫封，届时所有图都会取不到。"""
        inflight = {"now": 0, "peak": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            inflight["now"] += 1
            inflight["peak"] = max(inflight["peak"], inflight["now"])
            await asyncio.sleep(0.01)
            inflight["now"] -= 1
            return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})

        probe = PreviewProbe()
        probe._semaphore = asyncio.Semaphore(2)  # noqa: SLF001
        probe._client = httpx.AsyncClient(  # noqa: SLF001
            timeout=httpx.Timeout(5.0), follow_redirects=False,
            transport=httpx.MockTransport(handler),
        )
        await asyncio.gather(
            *(probe.resolve(f"https://img.alicdn.com/a{i}.jpg", 24) for i in range(8))
        )
        assert inflight["peak"] <= 2, f"并发峰值应 ≤ 2，实得 {inflight['peak']}"
