"""pytest 公共夹具：打桩上游 + 提供 ASGI 测试客户端。

上游被 ``httpx.MockTransport`` 完全替换，因此整套测试无需联网、
不依赖 maishou88 真实可用性，也不会产生真实的上游请求。
"""

from __future__ import annotations

import json
import re
import struct
import sys
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx
import pytest
import pytest_asyncio

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.maishou88 import maishou  # noqa: E402
from app.services.preview import max_bytes_for  # noqa: E402
from app.services.preview import preview_probe  # noqa: E402

PLATFORMS = {
    1: "淘宝/天猫",
    2: "京东",
    3: "拼多多",
    4: "苏宁",
    5: "唯品会",
    7: "抖音",
    8: "快手",
}

#: 扇出后服务端会并发查这几家。测试要与之对齐，否则测不出"覆盖变全"。
FANOUT_CHANNELS = (1, 2, 3, 4, 5, 7, 8)


# --------------------------------------------------------------------------- #
# 造一张真 PNG（只依赖标准库），用于缩略图探测的假 CDN
# --------------------------------------------------------------------------- #
def make_png(width: int, height: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


PNG_24 = make_png(24, 24)
PNG_48 = make_png(48, 48)
#: 800×800 的"静默回原图"样本，用于验证 size_mismatch
PNG_800 = make_png(800, 800)

#: 与 ``preview.max_bytes_for(24)`` 对齐（conftest 不 import 被测模块的常量，避免耦合，
#: 但一旦两处不一致，构造出的样本就测不到想测的分支，所以这里写明来源）。
#: 注意字节上限现在是**按 width 放大**的（24px → 32KB，320px → 61KB），
#: 所以这条常量只对 24px 场景有效。
PREVIEW_MAX_BYTES = 32768


def webp_vp8(width: int, height: int, *, scale_bits: int = 0, bad_start_code: bool = False) -> bytes:
    """造一段**有损 WebP**（``VP8 `` chunk）的头部，用于验证宽高解析。

    有损 WebP 的尺寸藏在 VP8 关键帧头里，字节位置是**绝对的**（RFC 6386 §9.1）：

    ====================  ==============================================
    ``data[20:23]``       3 字节帧标签（frame tag）
    ``data[23:26]``       起始码 ``\\x9d\\x01\\x2a``
    ``data[26:28]``       小端 16 位宽（低 14 位有效）
    ``data[28:30]``       小端 16 位高（低 14 位有效）
    ====================  ==============================================

    所以容器前缀必须是 ``RIFF`` + size + ``WEBP`` + ``VP8 `` + chunk-size = **20 字节**，
    尺寸字段才会落在解析器读的那两个位置。不掩高 2 位就会把 24×24 读成
    49176×24 之类（实测），把一张合格缩略图误判为 ``size_mismatch``。

    ``bad_start_code=True`` 时故意写错起始码——那种字节流不是合法 VP8 头，
    解析器应当拒绝（返回 ``None`` → ``unreadable``），而不是硬读出个尺寸来。
    """
    frame_tag = b"\x00\x00\x00"
    start = b"\x00\x00\x00" if bad_start_code else b"\x9d\x01\x2a"
    raw_w = (scale_bits << 14) | width
    raw_h = (scale_bits << 14) | height
    chunk_data = frame_tag + start + struct.pack("<HH", raw_w, raw_h) + b"\x00" * 4
    body = b"WEBP" + b"VP8 " + struct.pack("<I", len(chunk_data)) + chunk_data
    return b"RIFF" + struct.pack("<I", len(body)) + body

#: 白名单内的假 CDN 主机。``example.com`` 不在白名单里，用它做测试的话
#: 缩略图探测会恒定走 no_rule 分支、等于没测（见 preview.py 的 host 白名单）。
CDN_HOST = "img.alicdn.com"


def make_preview_handler() -> Callable[[httpx.Request], Any]:
    """假 CDN：按路径返回不同尺寸的图，覆盖通过/尺寸不符/重定向/坏字节四种结果。

    路径里带下列子串即触发对应行为（``detail`` 的 ``pic_url`` 直接用它构造）：

    ==================  ====================================================
    ``redirect``        302 → ``169.254.169.254``（必须判 redirect 且**不跟随**）
    ``origin800``       800×800（模拟"CDN 静默回原图"）
    ``garbage``         非图片字节（模拟登录页/错误页）
    ``vp8scaled``       带 scale 标志位的 24×24 有损 WebP（回归 `& 0x3FFF`）
    ``vp8bad``          起始码不对的伪 VP8 头（应判 unreadable）
    ``hugebytes``       24×24 但字节数超字节上限（应判 too_large）
    （其它）             **按请求的尺寸**返回对应大小的 PNG——
                        ``_48x48.jpg`` → 48×48、``/s64x64_jfs/`` → 64×64。
                        宿主可以要 16~320 之间任何尺寸，假 CDN 必须跟着变，
                        否则"多尺寸"这条路径根本测不到。
    ==================  ====================================================
    """
    redirects: list[str] = []
    #: 尺寸 → PNG 字节，按需生成并复用（避免每次请求都重新编码）
    png_cache: dict[int, bytes] = {}

    def png_of(size: int) -> bytes:
        if size not in png_cache:
            png_cache[size] = make_png(size, size)
        return png_cache[size]

    def requested_size(path: str) -> int | None:
        """从候选地址里抠出请求的尺寸（各 CDN 的写法都认）。"""
        for pattern in (
            re.compile(r"[_~](\d{1,4})x(\d{1,4})"),
            re.compile(r"/s(\d{1,4})x(\d{1,4})_"),
            re.compile(r"_(\d{1,4})w_(\d{1,4})h"),
            re.compile(r"thumbnail/(\d{1,4})x(\d{1,4})"),
            re.compile(r"resize,[^&]*w_(\d{1,4})"),
        ):
            match = pattern.search(path)
            if match:
                return int(match.group(1))
        return None

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "redirect" in path:
            redirects.append(str(request.url))
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
        if "origin800" in path:
            return httpx.Response(200, content=PNG_800, headers={"content-type": "image/png"})
        if "garbage" in path:
            return httpx.Response(200, content=b"not an image", headers={"content-type": "text/plain"})
        if "vp8bad" in path:
            return httpx.Response(200, content=webp_vp8(24, 24, bad_start_code=True),
                                  headers={"content-type": "image/webp"})
        if "vp8scaled" in path:
            return httpx.Response(200, content=webp_vp8(24, 24, scale_bits=0b11),
                                  headers={"content-type": "image/webp"})
        if "hugebytes" in path:
            # 真 24×24 头 + 大量填充，让总字节数超过该尺寸的粗筛上限
            padding = b"\x00" * (max_bytes_for(24) + 1024)
            return httpx.Response(200, content=make_png(24, 24) + padding,
                                  headers={"content-type": "image/png"})
        size = requested_size(path) or 24
        return httpx.Response(200, content=png_of(size), headers={"content-type": "image/png"})

    handler.redirects = redirects  # type: ignore[attr-defined]
    return handler



# --------------------------------------------------------------------------- #
# 上游假响应
# --------------------------------------------------------------------------- #
def search_payload(keyword: str, source: int, page: int) -> dict:
    """按关键词造稳定的假商品，覆盖包装规格与供应类型的典型标题写法。

    刻意让**同一个关键词**返回原装与兼容混合的行（真实上游就是这样），
    这样测试可以验证「供应类型由每行的 attributes 判定，而不是由查询词判定」。

    **每条渠道返回三行，行内容按 ``idx``（1/2/3）决定、与渠道无关**，标题末尾附
    ``c{渠道}`` 以便区分渠道：

    - ``idx`` 决定标题形态（原装 / 适用-兼容 / 再生原装）与价格 —— 这样
      ``by_price[1049.0]``、``by_count[5]`` 这类按内容查找的断言在扇出后仍成立；
    - 末尾的 ``c{渠道}`` 让各渠道的行**互不相同** —— 否则 7 家返回同样的标题，
      ``_dedupe`` 会把它们全吃掉，测出来的覆盖范围是错的；
    - ``shopName`` 也带上渠道号，同一原因。

    ``source`` 决定返回哪些渠道（这是扇出可测的前提）：

    - ``source=0``：上游真实默认池 **1/2/3**（扇出后服务端会自己并发查 7 家，
      所以 ``source=0`` 只回三家正是要模拟的现实）；
    - 显式渠道：只回它自己（上游对显式渠道就是这么筛的）。
    """
    channels = [2, 1, 3] if source == 0 else [source]

    rows = []
    for channel in channels:
        for idx in (1, 2, 3):
            if "复印纸" in keyword:
                spec = {1: "5包箱装 2500张", 2: "1包 500张 单包", 3: "20包 整箱批发"}[idx]
                title = f"{keyword} {spec} c{channel}"
            elif "88A" in keyword:
                # 同一批结果里混着原装与兼容：idx=1 是带原厂前缀的原装款，
                # idx=2/3 是标题里写「适用」「原装」的第三方款。
                title = {
                    1: "惠普(HP) CC388A 88A 原装碳粉盒 硒鼓",
                    2: "适用惠普 88A 碳粉盒 兼容 M126a M1136 国产",
                    3: "惠普 88A 碳粉盒 原装 再生 得力388AXT",
                }[idx] + f" c{channel}"
            else:
                title = f"{keyword} 商用办公款 {PLATFORMS.get(channel, '')} c{channel}i{idx}"
            rows.append(
                {
                    "goodsId": f"{channel}{page}{idx}0001",
                    "sourceType": channel,
                    "title": title,
                    "shopName": (
                        "京东自营官方旗舰店" if channel == 2 else f"品牌专营店{channel}"
                    ),
                    "originalPrice": 1299 - idx * 10,
                    "actualPrice": 92.5 if "复印纸" in keyword else 1099 - idx * 50,
                    "couponPrice": None,
                    "commission": 12.5,
                    "monthSales": 3000 + idx,
                    # 必须在 host 白名单里（见 CDN_HOST 的说明）：用 example.com 会让
                    # 缩略图探测恒定 no_rule，新逻辑等于没测。
                    "picUrl": f"https://{CDN_HOST}/bao/uploaded/i{idx}/sample.jpg",
                }
            )
    return {"code": 200, "message": "ok", "data": rows}


#: 详情响应里刻意放一个**不同于请求参数**的 goodsId：上游会把天猫/京东的
#: goodsId 重映射成内部值（实测 12 次里 8 次变异），而 clean_detail 必须回填
#: 调用方传入的那个 id，否则客户端拿它再去查详情就会查错商品。
#:
#: ``picUrl`` 刻意**带上请求的 goodsId**：缩略图探测是拿这条 picUrl 去构造候选地址的，
#: 只有让它随 id 变化，测试才能用不同 id 驱动探测走到不同分支
#: （正常 / origin800 / redirect / garbage）。真实上游也是每个商品一条独立图片地址。
DETAIL_DATA = {
    "goodsId": "9999999999",
    "title": "惠普 M126a 多功能一体机 支持增值税专用发票 全国联保 1年上门服务",
    "shopName": "京东自营官方旗舰店",
    "originalPrice": 1299,
    "actualPrice": 1099,
    "monthSales": 5000,
}


def detail_payload(goods_id: str) -> dict[str, Any]:
    """按 goodsId 生成详情响应；``goodsId`` 字段仍是上游自己的值（回填由 clean_detail 负责）。"""
    payload = dict(DETAIL_DATA)
    payload["picUrl"] = f"https://{CDN_HOST}/bao/uploaded/i1/{goods_id}.jpg"
    return payload



def make_handler(*, search_fail_times: int = 0) -> Callable[[httpx.Request], Any]:
    """返回一个 MockTransport handler。``search_fail_times`` 用于模拟上游持续 5xx。"""
    state = {"search_fails": search_fail_times}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "homepage/searchList" in url:
            if state["search_fails"] > 0:
                state["search_fails"] -= 1
                return httpx.Response(503, text="upstream busy")
            params = dict(httpx.QueryParams(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json=search_payload(
                    params.get("keyword", ""),
                    int(params.get("sourceType", 0)),
                    int(params.get("page", 1)),
                ),
                headers={"content-type": "application/json"},
            )
        if "goods/detail" in url:
            payload = json.loads(request.content.decode("utf-8"))
            # id 以 ``jd`` 开头：模拟**详情接口未授权**的真实情况（上游返回 data 为 null）。
            # 实测京东就是这样（``code 202 jd未授权``），服务端因此只能靠调用方回传的
            # ``pic_url`` 拿到图片地址。真实数据里 source=2 恒为此状态，但这里按 id
            # 区分是为了让其它用例仍能覆盖 clean_detail 的字段解析。
            if str(payload["goodsId"]).startswith("jd"):
                return httpx.Response(
                    200, json={"status": "error", "code": 202, "message": "jd未授权", "data": None}
                )
            return httpx.Response(200, json={"code": 200, "data": detail_payload(payload["goodsId"])})
        if "share/getTargetUrl" in url:
            payload = json.loads(request.content.decode("utf-8"))
            if int(payload["sourceType"]) == 3:
                # 拼多多：模拟渠道未授权，拿不到转链
                return httpx.Response(200, json={"code": 200, "data": {}})
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "appUrl": f"https://item.example.com/{payload['goodsId']}",
                        "kl": f"￥ABC{payload['goodsId']}￥",
                    },
                },
            )
        return httpx.Response(404, text="not found")

    return handler


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def clean_unmatched_log(tmp_path_factory) -> None:
    """每条用例前清空未命中日志（含滚动分片），避免相互干扰。

    日志写入器是进程内单例，配置被 ``monkeypatch`` 改过的用例会换到新实例，
    但已写入的分片分属于不同实例，只有按文件名清理才能保证互不污染。

    **API 访问日志同样隔离**（见 ``isolate_api_log``）：否则跑一次测试套件就会往
    真实的 ``server/logs/api.log`` 里灌进几百行测试流量，把线上日志搅浑。
    """
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    for stale in settings.log_dir.glob(f"{settings.unmatched_log.name}*"):
        stale.unlink()
    yield
    for stale in settings.log_dir.glob(f"{settings.unmatched_log.name}*"):
        stale.unlink()


@pytest.fixture(autouse=True)
def isolate_api_log(tmp_path: Path) -> None:
    """把 API 访问日志与反馈日志都指到临时目录，**不碰真实 logs/**。

    中间件与两个写入器都从各自的模块级 ``settings`` 取值，所以每一处都要替换
    （与 ``test_api_log.patch_settings`` 同一手法）。``Settings`` 是 frozen dataclass，
    只能整对象替换，不能在原位改字段。

    反馈日志必须一起隔离：它记的是测试里造的假"用户问题总结"，若落到真实
    ``logs/feedback.log`` 会与线上运维数据混在一起，而这正是我们最不希望被搅浑的文件。
    """
    from app import main as app_main
    from app.services import api_log as api_log_module
    from app.services import feedback_log as feedback_log_module

    modules = (app_main, api_log_module, feedback_log_module)
    originals = [module.settings for module in modules]
    patched = replace(settings, log_dir=tmp_path)
    for module in modules:
        module.settings = patched  # type: ignore[misc]
    api_log_module.reset_api_log()
    feedback_log_module.reset_feedback_log()
    try:
        yield
    finally:
        for module, original in zip(modules, originals):
            module.settings = original  # type: ignore[misc]
        api_log_module.reset_api_log()
        feedback_log_module.reset_feedback_log()


@pytest_asyncio.fixture
async def install_upstream() -> AsyncIterator[Callable[..., None]]:
    """把上游客户端换成 MockTransport；返回的函数可用于即时切换故障模式。"""

    async def install(*, search_fail_times: int = 0) -> None:
        await maishou.startup()
        await maishou.shutdown()
        maishou._client = httpx.AsyncClient(  # noqa: SLF001  (测试专用注入)
            timeout=httpx.Timeout(5.0),
            transport=httpx.MockTransport(make_handler(search_fail_times=search_fail_times)),
        )
        # 缩略图探测器是**另一条出口**（CDN），单独打桩；它绝不该复用上游 client
        # （那个是 follow_redirects=True，复用等于把重定向防护打开）。
        await preview_probe.startup()
        preview_probe.cache_clear()
        preview_probe._client = httpx.AsyncClient(  # noqa: SLF001
            timeout=httpx.Timeout(5.0),
            follow_redirects=False,
            transport=httpx.MockTransport(make_preview_handler()),
        )

    await install()
    try:
        yield install
    finally:
        await preview_probe.shutdown()
        await maishou.shutdown()


@pytest_asyncio.fixture
async def api(install_upstream) -> AsyncIterator[httpx.AsyncClient]:
    """指向 ASGI 应用的测试客户端。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest_asyncio.fixture
async def api_from_cache(install_upstream) -> AsyncIterator[httpx.AsyncClient]:
    """同上，但**共享**一个探测缓存：用于验证"缓存命中不会改变结论"。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
