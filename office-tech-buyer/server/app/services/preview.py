"""商品缩略图：构造 + 逐条像素校验（服务端版，原 ``skill/scripts/thumb.py``）。

**为什么在服务端做**：CDN 变形规则是**平台知识**，不是宿主知识。放在客户端意味着
每接一个宿主就要抄一遍，且各副本必然漂移；而"WorkBuddy 不支持行内 HTML、尺寸只能
靠 URL 变形控制"是**宿主限制**，应当作为入参（``preview_width``）传进来。

**校验不能省**：HTTP 200 ≠ 拿到了小图。实测同一平台的不同图片节点，认的变形参数
都不一样，有的 CDN 对不认识的参数**静默返回原图**（200 + 800×800）。所以规则只有
一条：构造出来的候选地址必须**读图片头确认真实宽高**，不合格一律判为"没有缩略图"。

**安全**：``picUrl`` 来自第三方上游，是**不可信输入**，而这里是服务端出口——
所以 ``_prepare`` 是必过的一关：协议/userinfo/端口/IP 字面量四道校验 + 锚定 hostname
白名单，且**按校验过的部件重建 URL** 后再请求（不能只校验原串：``urlsplit`` 与
``urllib``/``httpx`` 对反斜杠与 userinfo 的解析并不一致）。另外**一律不跟随重定向**：
重定向目标不会再过一遍白名单，跟随等于白名单被绕过（``http://169.254.169.254/`` 这类
云元数据端点会被真的请求到）。

**缓存**：进程内极短 TTL，**只做优化、不承担任何正确性职责**（丢了/重启了只是重探）。
按 ``(picUrl, width)`` 缓存两类结论。**刻意不做 host 级负缓存**：实测 alicdn 109 条
候选里有 8 条失败，全部是**单张图**的长宽比问题（18×24 / 24×16，CDN 按比例缩放），
不是整批 host 不可用——按 host 缓存会把同 host 上 101 张好图一起误伤。
（``start.sh`` 默认 ``WORKERS=2``，两个 worker 各持一份，命中率约减半，符合预期。）
"""

from __future__ import annotations

import asyncio
import logging
import re
import struct
import time
from collections import OrderedDict
from typing import Any, Callable, NamedTuple
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..config import settings

logger = logging.getLogger(__name__)

#: 只读前 64KB。真缩略图 0.4~4KB，图片头更靠前；这个上限足够，又不会为校验下原图。
MAX_READ = 65536
#: "静默回原图"的兜底粗筛上限。**按尺寸放大**：大尺寸的缩略图字节数本来就大——
#: 实测同一张 alicdn 图 24px 是 0.8KB、128px 是 10KB、**320px 是 46KB**，
#: 而 320px 正是我们白名单里的最大尺寸。写死 32768 会把 320px 这种**完全合法**的
#: 缩略图判成 ``too_large``（实测：请求 320 时 preview 变成 null），
#: 等于白名单开了一个尺寸却给不出图。
#:
#: 说清楚这条判据的定位：**真正的硬证据是逐条读图片头确认 ``size×size``**，
#: 它已经能拦掉"静默回原图"（原图 800×800 起步，尺寸必然不符）。字节数只是
#: 省流量的粗筛，所以宁可宽松——把合法缩略图误杀成"没图"的代价，比多读几 KB 大得多。
#: 取「width² × 2 字节/像素」并保底 32KB，因此在 24~320 整个区间内它都不会
#: 误杀（320px → 200KB，已超过 ``MAX_READ``，等于交给尺寸判据裁决）。
MAX_BYTES_FLOOR = 32768
MAX_BYTES_PER_PIXEL = 2.0


def max_bytes_for(width: int) -> int:
    """该尺寸下允许的最大响应字节数（省流量的粗筛，不是硬证据）。"""
    return max(MAX_BYTES_FLOOR, int(width * width * MAX_BYTES_PER_PIXEL))
#: 3xx：**不跟随**，直接判失败。
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({None, 80, 443})
USER_AGENT = "Mozilla/5.0"

#: ``pic_url`` 的最大长度（**业务层**判断，不是路由层）。
#: 不能靠 FastAPI 的 ``Query(max_length=...)`` 卡：那样超长 URL 会直接 422，
#: 用户**连购买链接都拿不到**，恰好违背"图片失败绝不影响 buy_url"的契约。
#: 超长的就跳过探测、降级为纯文字。
MAX_PIC_URL_CHARS = 4096

#: 属于**瞬时故障**的失败原因：CDN 抖一下（超时、502/503、断流）不该让这个商品
#: 在整段缓存期内一直没图。它们用独立的短 TTL，与确定性的
#: ``no_rule`` / ``size_mismatch`` / ``unreadable`` 区分开。
TRANSIENT_REASONS = frozenset({"timeout", "http_error"})


def snap_width(width: int, allowed: list[int] | None = None) -> int | None:
    """把请求的边长**就近吸附**到本服务实际支持的取值。

    **为什么需要这一步**：各 CDN 的尺寸接受度不一样。实测 alicdn 有一份"预设尺寸
    白名单"——``28`` / ``44`` / ``56`` / ``192`` / ``256`` / ``512`` 直接 ``HTTP 400``，
    而 ``16~320`` 之间的其它值（含 30/40/48/64/80/100/128/160/200/320）都是精确命中。
    其它三家（pddpic / 360buyimg / yangkeduo）任意值都认。

    前端是豆包、WorkBuddy 还是别的，我们事先都不知道，也不该要求它们去背 CDN 的
    尺寸表。所以：**宿主说自己要多大就给多大**，给不了就拿最接近的，并且**如实回报
    实际用了哪个值**（``preview.width`` 报的是吸附后的值，不是请求值）。

    吸附的代价实测很小：``28→30`` 偏差 +7%、``44→40`` 偏差 −9%、``56→60`` 偏差 +7%，
    都在 ±10% 内。唯一偏差较大的是 ``256→200``（−22%），但这已超出常见表格缩略图的
    量级。

    返回 ``None`` 表示请求值离谱到不该吸附（超出 ``preview_width_min/max`` 范围），
    由调用方按 400 处理。
    """
    options = sorted(allowed if allowed is not None else settings.preview_widths)
    if not options:
        options = [settings.preview_width]

    if width < settings.preview_width_min or width > settings.preview_width_max:
        return None
    if width in options:
        return width
    # 取距离最近的；距离相同时取**较小**的那个（宁可略小，不要把表格撑宽）
    return min(options, key=lambda option: (abs(option - width), option))


# --------------------------------------------------------------------------- #
# 各 CDN 的缩略图构造规则（全部经实测验证，与原 skill/scripts/thumb.py 一致）
# --------------------------------------------------------------------------- #
RE_VIP_SIZE_SUFFIX = re.compile(r"_\d+x\d+(_\d+)?(\.\w+)?$")
#: 苏宁的尺寸后缀出现在**扩展名之前**（实测形态：``xxx_800w_800h_4e.jpg``），
#: 所以锚定 ``$`` 是错的——那样永远匹配不上，规则形同虚设（原 ``thumb.py`` 即如此，
#: 苏宁因此一直走"追加"兜底分支，产出 ``_800w_800h_4e.jpg_24w_24h.jpg`` 这种畸形地址）。
#: 这里允许后面还跟扩展名。
RE_SUNING_SUFFIX = re.compile(r"_\d+w_\d+h_\d+e(\.\w+)?$")


class _Pic(NamedTuple):
    """一条已通过白名单校验的图片地址，**拆成部件**保存（不留原串）。

    **为什么拆成部件**：各 CDN 的变形规则有的改路径、有的改查询串，拿整串做字符串
    拼接必然出错——实测 ``x.jpg?watermark=1`` 会被拼成 ``x.jpg?watermark=1_24x24.jpg``
    （尺寸后缀吃进查询串，原参数被破坏）；苏宁/唯品会的正则以 ``$`` 锚定整串，
    带 ``?`` 参数时干脆匹配不上。拆开之后「改路径只动 ``path``、加参数只动 ``query``」
    是结构上保证的，不依赖调用方小心。

    ``base()``（已归一化、无 fragment）同时用作**缓存键**：同一张图的不同写法
    （大小写、尾点、``#fragment``）因此不会各占一个 LRU 槽位。
    """

    scheme: str
    host: str
    path: str
    query: str

    def base(self) -> str:
        return urlunsplit((self.scheme, self.host, self.path, self.query, ""))

    def with_path(self, path: str) -> str:
        return urlunsplit((self.scheme, self.host, path, self.query, ""))

    def with_query(self, query: str) -> str:
        return urlunsplit((self.scheme, self.host, self.path, query, ""))


def _append_query(pic: _Pic, extra: str) -> str:
    """把一段参数追加进查询串（原串已有参数时用 ``&`` 连接，不覆盖）。"""
    return pic.with_query(f"{pic.query}&{extra}" if pic.query else extra)


def _alicdn(pic: _Pic, size: int) -> list[str]:
    """淘宝/天猫：在**路径末尾**追加 ``_24x24.jpg``，查询串原样保留。

    只认预设尺寸，48/50/64/80 也在白名单（未实测，见 ``_dims_ok`` 的取舍说明）。
    """
    return [pic.with_path(f"{pic.path}_{size}x{size}.jpg")]


def _pddpic(pic: _Pic, size: int) -> list[str]:
    """拼多多：追加参数 ``imageMogr2/thumbnail/24x24``（不破坏已有参数）。"""
    return [_append_query(pic, f"imageMogr2/thumbnail/{size}x{size}")]


def _jd(pic: _Pic, size: int) -> list[str]:
    """京东：把**路径**里的 ``/jfs/`` 换成 ``/s24x24_jfs/``（尺寸段挂在 jfs 这一段上）。

    实测 ``/pop/s24x24_jfs/`` 与 ``/n1/s24x24_jfs/`` 都生效，而在 host 根上直接写
    ``/s24x24_jfs/`` 会 400，所以第二个候选把 jfs 之后的路径挂到 ``/n1/s24x24_jfs/``。

    只在 ``path`` 上找 ``/jfs/``：查询串里出现 ``/jfs/``（如 ``?ref=/jfs/x``）时不会错切。
    """
    path = pic.path
    if "/jfs/" not in path:
        # 没有 jfs 段就无法变形：返回原地址，校验必然判 size_mismatch 而降级
        return [pic.base()]
    tail = path.split("/jfs/", 1)[1]
    return [
        pic.with_path(path.replace("/jfs/", f"/s{size}x{size}_jfs/", 1)),
        pic.with_path(f"/n1/s{size}x{size}_jfs/{tail}"),
    ]


def _suning(pic: _Pic, size: int) -> list[str]:
    """苏宁：把**路径**里的 ``_800w_800h_4e`` 换成 ``_24w_24h_4e``；无该后缀时追加试一次。

    兜底候选保留原有的 ``_{size}w_{size}h.jpg`` 形态（与原 ``thumb.py`` 一致，
    不在迁移中顺手改行为）；``check_answer.py`` 的标记正则已同步放宽以认得它。
    """
    candidates = []
    if RE_SUNING_SUFFIX.search(pic.path):
        candidates.append(
            pic.with_path(RE_SUNING_SUFFIX.sub(lambda m: f"_{size}w_{size}h_4e" + (m.group(1) or ""), pic.path))
        )
    candidates.append(pic.with_path(f"{pic.path}_{size}w_{size}h.jpg"))
    return candidates


def _vip(pic: _Pic, size: int) -> list[str]:
    """唯品会：把**路径**结尾 ``_750x750_50.jpg`` 换成 ``_24x24.jpg``。"""
    if not RE_VIP_SIZE_SUFFIX.search(pic.path):
        return []
    return [
        pic.with_path(
            RE_VIP_SIZE_SUFFIX.sub(
                lambda m: f"_{size}x{size}" + (m.group(2) or ""), pic.path
            )
        )
    ]


def _kuaishou(pic: _Pic, size: int) -> list[str]:
    """快手：``?x-oss-process=image/resize,w_24``；部分节点只认这个，不认 imageMogr2。"""
    return [
        _append_query(pic, f"x-oss-process=image/resize,w_{size}"),
        _append_query(pic, f"imageMogr2/thumbnail/{size}x{size}"),
    ]


#: host 白名单：锚定正则（匹配解析后的 hostname）+ 构造函数。
#: 用正则锚定 hostname，而不是拿整个 URL 做子串包含——子串匹配能被
#: ``https://evil.com/?ref=alicdn.com``、``http://127.0.0.1/alicdn.com`` 这类 URL 绕过，
#: 而绕过之后是**会真的发出请求**的（这是 SSRF 面）。
#: 注意：``ecombdimg.com``（抖音）实测 ``_24x24`` / ``imageMogr2`` / ``x-oss-process``
#: 全部静默返回原图，**没有可用规则**，故意不登记——该平台一律降级为纯文字。
HOST_RULES: tuple[tuple[re.Pattern[str], Callable[[_Pic, int], list[str]]], ...] = (
    (re.compile(r"^[a-z0-9-]+\.alicdn\.com$"), _alicdn),
    (re.compile(r"^[a-z0-9-]+\.pddpic\.com$"), _pddpic),
    (re.compile(r"^[a-z0-9-]+\.yangkeduo\.com$"), _pddpic),
    (re.compile(r"^[a-z0-9-]+\.360buyimg\.com$"), _jd),
    (re.compile(r"^[a-z0-9-]+\.suning\.cn$"), _suning),
    (re.compile(r"^a\.vpimg[0-9]+\.com$"), _vip),
    (re.compile(r"^p[0-9]+-ec\.ecukwai\.com$"), _kuaishou),
)


def _is_ip_literal(host: str) -> bool:
    """host 是否是 IP 字面量（IPv4 点分或含冒号的 IPv6）。CDN 主机名不该是 IP。"""
    if ":" in host:
        return True
    parts = host.split(".")
    return len(parts) == 4 and all(part.isdigit() for part in parts)


def _prepare(pic_url: str) -> tuple[_Pic | None, Callable[[_Pic, int], list[str]] | None]:
    """校验并归一化 ``picUrl``，返回 ``(已拆分的地址, 构造函数)``；不通过则 ``(None, None)``。

    四道校验，任一不过就拒绝（记 ``no_rule``，且**不发出任何请求**）：

    1. 协议必须是 http/https；
    2. 不得带 userinfo —— 挡掉 ``http://evil.com\\@img.alicdn.com/`` 这类解析歧义；
    3. 端口必须是默认端口；
    4. hostname 必须命中锚定白名单（``fullmatch``——``$`` 允许末尾换行，
       实测 ``pattern.match("img.alicdn.com\\n")`` 会成功）、且不是 IP 字面量。

    **通过后从校验过的部件重建地址**，不把原始字符串交给 httpx：``urlsplit`` 与实际
    请求库对反斜杠/userinfo 的解析并不一致（实测 ``http://evil.com\\@img.alicdn.com/``：
    ``urlsplit`` 认为 host 是 ``img.alicdn.com``，而请求库会去连 ``evil.com\\@img.alicdn.com``）。
    只校验原串而不重建，等于校验的和实际请求的不是同一个地址。

    **fragment 一律丢弃**：它不会发给服务端，留着只会让缓存键多出一堆无意义变体。
    """
    try:
        parts = urlsplit(pic_url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None, None

    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        return None, None
    if parts.username or parts.password:
        return None, None
    if port not in ALLOWED_PORTS:
        return None, None
    if not host:
        return None, None

    host = host.rstrip(".").lower()
    if _is_ip_literal(host):
        return None, None

    pic = _Pic(scheme=parts.scheme.lower(), host=host, path=parts.path, query=parts.query)
    for pattern, build in HOST_RULES:
        if pattern.fullmatch(host):
            return pic, build
    return None, None


# --------------------------------------------------------------------------- #
# 图片头解析：拿真实宽高
# --------------------------------------------------------------------------- #
SOF_MARKERS = frozenset(
    (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)
)


def _dims_jpeg(data: bytes) -> tuple[int, int] | None:
    i, n = 2, len(data)
    while i < n - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        # 无长度字段的标记要按各自规则跳过，**不能**一律读后两字节当 length：
        #   * 0xFF / 0x01：填充或 TEM，本身就占 2 字节；
        #   * 0xD0~0xD7（RSTn）：重启标记，2 字节；
        #   * 0xD8（SOI）/ 0xD9（EOI）：无长度，也是 2 字节。
        # 漏掉 0xD8/0xD9 就会把后面某个字节误读成段长，跳过一大段甚至越界，
        # 从而漏掉真正的 SOF 段 → 尺寸解析失败 → 该图被误判 unreadable 降级。
        if marker == 0xFF or marker == 0x01 or 0xD0 <= marker <= 0xD9:
            i += 2
            continue
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if marker in SOF_MARKERS:
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return (width, height)
        i += 2 + length
    return None


def _dims_png(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24:
        return None
    return struct.unpack(">II", data[16:24])


def _dims_webp(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30:
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        return (
            int.from_bytes(data[24:27], "little") + 1,
            int.from_bytes(data[27:30], "little") + 1,
        )
    if chunk == b"VP8 ":
        # 校验帧起始码，确认这确实是 VP8 关键帧头（RFC 6386 §9.1）
        if data[23:26] != b"\x9d\x01\x2a":
            return None
        raw_w, raw_h = struct.unpack("<HH", data[26:30])
        # **必须掩掉高 2 位**：14 位才是宽高，高 2 位是水平/垂直 scale 标志。
        # 不掩的话，带 scale 位的 24×24 会被解析成 49176×24（实测），
        # 于是把一张完全合格的缩略图判成 size_mismatch 而降级。
        return (raw_w & 0x3FFF, raw_h & 0x3FFF)
    if chunk == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    return None


def image_dims(data: bytes) -> tuple[int, int] | None:
    """读图片头拿真实宽高。JPEG / PNG / WebP；认不出来返回 ``None``。

    注意 alicdn 的缩略图 URL 写的是 ``.jpg``，**实际返回 webp**，所以不能靠
    ``Content-Type`` 或扩展名判断，只能按字节头解析。
    """
    if data[:2] == b"\xff\xd8":
        return _dims_jpeg(data)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return _dims_png(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _dims_webp(data)
    return None


def _dims_ok(dims: tuple[int, int], width: int) -> bool:
    """尺寸是否合格：必须**正好** ``width×width``。

    这是唯一的硬证据——CDN 对不认识的参数会静默返回原图（200 + 800×800）。

    实测取舍：295 条真实候选里，严格判据失败 8 条（97.3% 通过），这 8 条全是
    **单张图的长宽比**导致 CDN 按比例缩放（18×24 / 24×16 / 24×22），长边仍 ≤ 24，
    属于"真的缩到了、只是不方"。若改为"长边 ≤ 24"则通过率 100%，且**没有一条**
    被误判为通过（长边 > 24 的样本数为 0）。是否放宽留作待决议项，当前取严格判据，
    与原 ``thumb.py`` 行为一致，避免在迁移中顺手改行为。
    """
    return dims == (width, width)


# --------------------------------------------------------------------------- #
# 探测器
# --------------------------------------------------------------------------- #
class PreviewProbe:
    """缩略图探测器：构造候选 → 逐条校验 → 极短 TTL 缓存。"""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._semaphore = asyncio.Semaphore(max(1, settings.preview_concurrency))
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    # -- 生命周期 ---------------------------------------------------------- #
    async def startup(self) -> None:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.preview_timeout),
                # ⚠️ 绝不能跟随重定向：重定向目标不会再过白名单（见模块 docstring）。
                #    也绝不能复用 maishou 那个 client —— 它是 follow_redirects=True。
                follow_redirects=False,
                headers={"Accept": "image/*,*/*;q=0.8"},
            )

    async def shutdown(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            raise RuntimeError("缩略图探测客户端尚未初始化，请先 startup")
        return self._client

    # -- 缓存（纯优化，不承担正确性） --------------------------------------- #
    def _cache_get(self, key: str) -> dict[str, Any] | None:
        if settings.preview_cache_ttl <= 0:
            return None
        entry = self._cache.get(key)
        if not entry:
            return None
        expire_at, value = entry
        if expire_at < time.monotonic():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return value

    def _cache_put(self, key: str, value: dict[str, Any], *, transient: bool = False) -> None:
        """写入缓存。``transient`` 为真时用更短的 TTL（瞬时故障不该长期没图）。

        TTL 取自 ``settings``，因此**每次读取时**判定，配置热变更立即生效。
        """
        ttl = settings.preview_cache_ttl
        if transient:
            ttl = settings.preview_cache_transient_ttl
        if ttl <= 0:
            return
        self._cache[key] = (time.monotonic() + ttl, value)
        self._cache.move_to_end(key)
        # 必须有上限：picUrl 的取值空间等于上游全部商品，无界就是内存泄漏
        limit = max(1, settings.preview_cache_max_entries)
        while len(self._cache) > limit:
            self._cache.popitem(last=False)

    def cache_size(self) -> int:
        return len(self._cache)

    def cache_clear(self) -> None:
        self._cache.clear()

    # -- 请求 -------------------------------------------------------------- #
    async def _fetch(self, url: str) -> tuple[int, bytes]:
        """只读前 ``MAX_READ`` 字节；返回 ``(status, body)``。异常时用负的伪状态码。

        入口先 ``await self.startup()``（与 ``MaishouClient._request_json`` 同款）：
        ``client`` 属性在未初始化时会抛 ``RuntimeError``，而探测是"失败了也只是
        没图"的旁路——不该因为调用方没走 ``lifespan``（脚本、测试、复用模块）
        就把整个 ``detail`` 打成 500。
        """
        await self.startup()
        headers = {"Range": f"bytes=0-{MAX_READ - 1}", "User-Agent": USER_AGENT}
        async with self._semaphore:
            try:
                async with self.client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if status in REDIRECT_CODES or status not in (200, 206):
                        return status, b""
                    buffer = bytearray()
                    async for chunk in response.aiter_bytes():
                        buffer.extend(chunk)
                        if len(buffer) >= MAX_READ:
                            break
                    return status, bytes(buffer[:MAX_READ])
            except httpx.TimeoutException:
                return -2, b""
            except httpx.TransportError:
                return -1, b""

    async def verify_candidate(self, url: str, width: int) -> tuple[bool, dict[str, Any]]:
        """校验一个候选缩略图地址。返回 ``(是否通过, 详情)``。"""
        status, body = await self._fetch(url)
        detail: dict[str, Any] = {
            "w": None,
            "h": None,
            "bytes": len(body),
            "status": status,
            "reason": None,
        }

        if status in REDIRECT_CODES:
            # 不是"图片坏了"，而是"这里在把请求引走"。重定向目标是未经白名单校验的
            # 主机，所以不跟随；正常 CDN 的缩略图地址也不会重定向。
            detail["reason"] = "redirect"
            return False, detail
        if status == -2:
            detail["reason"] = "timeout"
            return False, detail
        if status not in (200, 206) or not body:
            detail["reason"] = "http_error"
            return False, detail
        if len(body) > max_bytes_for(width):
            # 原图动辄 67KB~415KB，且尺寸是 800×800 起步——这一条基本就能判掉"静默回原图"。
            # 上限按 width 放大（见 max_bytes_for），免得把 320px 这种合法大缩略图误杀。
            detail["reason"] = "too_large"
            return False, detail

        dims = image_dims(body)
        if dims is None:
            detail["reason"] = "unreadable"
            return False, detail

        detail["w"], detail["h"] = dims
        if not _dims_ok(dims, width):
            detail["reason"] = "size_mismatch"
            return False, detail
        return True, detail

    async def resolve(self, pic_url: str, width: int) -> dict[str, Any]:
        """把一条 ``picUrl`` 解析为「通过校验的缩略图地址」或「没有」。

        **超长输入直接降级**：``MAX_PIC_URL_CHARS`` 是业务层限额，不是路由层的
        ``max_length``——路由层一旦 422，用户连 ``buy_url`` 都拿不到（见常量注释）。
        """
        if len(pic_url) > MAX_PIC_URL_CHARS:
            return {"ok": False, "thumb_url": None, "reason": "invalid_url",
                    "w": None, "h": None, "bytes": 0}

        # 缓存键用**归一化后**的地址（`_prepare` 已小写 host、去尾点与 fragment），
        # 否则同一张图的大小写/尾点/`#fragment` 变体会各占一个 LRU 槽位。
        prepared, build = _prepare(pic_url)
        normalized = prepared.base() if prepared is not None else pic_url
        cache_key = f"{width}|{normalized}"

        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        result: dict[str, Any] = {"ok": False, "thumb_url": None, "reason": "no_rule",
                                  "w": None, "h": None, "bytes": 0}

        if build is None or prepared is None:
            # 白名单/规则之外：一个字节都不发。确定性失败，用正常 TTL。
            self._cache_put(cache_key, result)
            return result

        for candidate in build(prepared, width):
            passed, detail = await self.verify_candidate(candidate, width)
            result["w"] = detail.get("w")
            result["h"] = detail.get("h")
            result["bytes"] = detail.get("bytes", 0)
            result["reason"] = detail.get("reason")
            if passed:
                result["ok"] = True
                result["thumb_url"] = candidate
                break

        # 瞬时故障（超时/5xx/断流）用短 TTL：CDN 抖一下不该让这个商品在整段
        # 缓存期内一直没图。确定性的失败（no_rule / size_mismatch / unreadable）才用长 TTL。
        self._cache_put(
            cache_key,
            result,
            transient=not result["ok"] and str(result.get("reason")) in TRANSIENT_REASONS,
        )
        return result

    async def build_preview(self, pic_url: str, width: int) -> tuple[dict[str, Any] | None, str | None]:
        """给 ``detail`` 用的入口：返回 ``(preview, reason)``。

        ``preview`` 为 ``None`` 表示"这一行没有可用缩略图，请降级为纯文字"；
        ``reason`` 是要写进 ``warnings`` 的失败原因枚举（**不含 hostname**——
        warnings 会进到用户可见的回答里，不回传探测目标）。

        ``preview.width`` 报的是**实际出图的尺寸**，不是调用方请求的那个——
        请求值不在支持集里时会先吸附（如 28 → 30），宿主按这个字段做布局才对得上。
        """
        if not pic_url:
            return None, "no_pic_url"
        result = await self.resolve(pic_url, width)
        if result["ok"]:
            return {"url": result["thumb_url"], "width": width}, None
        reason = result.get("reason") or "unknown"
        logger.info("缩略图未取得：width=%s reason=%s", width, reason)
        return None, str(reason)


preview_probe = PreviewProbe()
