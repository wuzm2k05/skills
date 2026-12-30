"""全局配置中心。

所有可变项均可通过环境变量覆盖，默认值保证在本地开发机上零配置直接启动。
技能端（skill/scripts/main.py）不持有任何业务配置，全部逻辑收敛在这里。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


# --------------------------------------------------------------------------- #
# 目录常量
# --------------------------------------------------------------------------- #
APP_DIR = Path(__file__).resolve().parent            # server/app
SERVER_DIR = APP_DIR.parent                          # server
DEFAULT_DATA_DIR = APP_DIR / "data"
DEFAULT_LOG_DIR = SERVER_DIR / "logs"


# --------------------------------------------------------------------------- #
# 环境变量读取助手
# --------------------------------------------------------------------------- #
def _str(name: str, default: str) -> str:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def _int(name: str, default: int) -> int:
    try:
        return int(_str(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(_str(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value in (None, ""):
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _list(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.getenv(name)
    if raw in (None, ""):
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# --------------------------------------------------------------------------- #
# 平台渠道定义（与 maishou88 上游 sourceType 对齐）
# --------------------------------------------------------------------------- #
SOURCE_NAMES: dict[int, str] = {
    0: "全部",
    1: "淘宝/天猫",
    2: "京东",
    3: "拼多多",
    4: "苏宁",
    5: "唯品会",
    7: "抖音",
    8: "快手",
}


@dataclass(frozen=True)
class Settings:
    """运行期配置（进程启动时从环境变量固化）。"""

    # ---- 服务自身 ----
    app_name: str = "office-tech-buyer-server"
    #: 1.3.0：缩略图探测迁入服务端（`data.preview`）、`pic_url` 入参、
    #: API 访问日志（`logs/api.log` + `/ops/api-log/*`）。
    #: 1.2.0：客户端响应不再回传任何上游原始信息与服务端运维数据
    #: （items[].commission / items[].idx、detail 的 raw_summary、search 的
    #: client_ip 与 log_line、unmatched 的 recent 与日志路径、502 的上游响应片段）
    app_version: str = "1.3.0"
    host: str = field(default_factory=lambda: _str("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _int("PORT", 11443))
    api_prefix: str = "/api/v1"
    cors_origins: list[str] = field(
        default_factory=lambda: _list("OFFICE_BUYER_CORS_ORIGINS", ("*",))
    )
    trust_forwarded_for: bool = field(
        default_factory=lambda: _bool("OFFICE_BUYER_TRUST_FORWARDED_FOR", True)
    )

    # ---- 数据与日志 ----
    data_dir: Path = field(
        default_factory=lambda: Path(_str("OFFICE_BUYER_DATA_DIR", str(DEFAULT_DATA_DIR)))
    )
    log_dir: Path = field(
        default_factory=lambda: Path(_str("OFFICE_BUYER_LOG_DIR", str(DEFAULT_LOG_DIR)))
    )
    unmatched_log_name: str = "unmatched.log"
    #: 单个日志分片的大小上限（字节），超出即滚动；设为 0 关闭滚动（不推荐）
    log_max_bytes: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_LOG_MAX_BYTES", 5 * 1024 * 1024)
    )
    #: 保留的历史分片数；总占用上限约为 log_max_bytes * (log_backup_count + 1)
    log_backup_count: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_LOG_BACKUP_COUNT", 5)
    )

    # ---- API 访问日志（记录每一次接口调用，供回头查看用户查了什么） ----
    api_log_enabled: bool = field(
        default_factory=lambda: _bool("OFFICE_BUYER_API_LOG_ENABLED", True)
    )
    api_log_name: str = field(
        default_factory=lambda: _str("OFFICE_BUYER_API_LOG_NAME", "api.log")
    )
    #: API 日志分片上限。默认比未命中日志大一档（8 MiB / 5 片 = 最多约 48 MiB）：
    #: 它是**逐次调用**都写一行，量级天然比只记未命中的 unmatched.log 大得多。
    api_log_max_bytes: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_API_LOG_MAX_BYTES", 8 * 1024 * 1024)
    )
    api_log_backup_count: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_API_LOG_BACKUP_COUNT", 5)
    )
    #: 单个值（关键词 / UA / Host）落盘时的最大字符数，超出截断。
    #: 关键词是用户自由输入，长度不可控，必须有界。
    api_log_value_max_chars: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_API_LOG_VALUE_MAX_CHARS", 200)
    )

    # ---- 上游 maishou88 ----
    upstream_search_url: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_SEARCH_URL",
            "https://appapi.maishou88.com/api/v1/homepage/searchList",
        )
    )
    upstream_detail_url: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_DETAIL_URL",
            "https://appapi.maishou88.com/api/v3/goods/detail",
        )
    )
    upstream_target_url: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_TARGET_URL",
            "https://msapi.maishou88.com/api/v1/share/getTargetUrl",
        )
    )
    upstream_openid: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_OPENID", "564bdce0fa408fc9e1d5d42fd022ef0b"
        )
    )
    upstream_version: str = field(
        default_factory=lambda: _str("OFFICE_BUYER_UPSTREAM_VERSION", "3.7.7.2")
    )
    upstream_invite_code: str = field(
        default_factory=lambda: _str("OFFICE_BUYER_UPSTREAM_INVITE_CODE", "95953233")
    )
    upstream_app_ua: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_APP_UA",
            "MaiShouApp/3.7.7 (iPhone; iOS 26.3; Scale/3.00)",
        )
    )
    upstream_web_ua: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_WEB_UA",
            "Mozilla/5.0 AppleWebKit/537 Chrome/143 Safari/537",
        )
    )
    upstream_referer: str = field(
        default_factory=lambda: _str(
            "OFFICE_BUYER_UPSTREAM_REFERER", "https://hnbc018.kuaizhan.com/"
        )
    )

    # ---- 上游容错与限流 ----
    upstream_timeout: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_UPSTREAM_TIMEOUT", 15.0)
    )
    upstream_connect_timeout: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_UPSTREAM_CONNECT_TIMEOUT", 5.0)
    )
    upstream_retries: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_UPSTREAM_RETRIES", 3)
    )
    upstream_backoff: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_UPSTREAM_BACKOFF", 0.4)
    )
    upstream_concurrency: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_UPSTREAM_CONCURRENCY", 5)
    )
    upstream_min_interval: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_UPSTREAM_MIN_INTERVAL", 0.15)
    )

    #: ``POST /detail/batch`` 里"同时在飞的商品行数"上限。
    #:
    #: **独立于 ``upstream_concurrency``**：那个限的是对上游的总出口速率（所有行共享），
    #: 这个限的是一次批量同时压多少行。两个都要有——只留前者的话，一次 20 行的批量会
    #: 先瞬间创建 20 个协程各持一个上游请求去抢 5 个名额，下游延迟被拉长且难以定位；
    #: 只留后者则批量仍可能打穿上游限速。
    #:
    #: 取 5：与 ``upstream_concurrency`` 同量级，让"行级并发"不至于比出口能力还宽；
    #: 20 行按 5 行一波，共 4 波，实测单批 ≈ 2~3s。
    detail_batch_concurrency: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_DETAIL_BATCH_CONCURRENCY", 5)
    )

    # ---- 业务策略 ----
    max_related_queries: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_MAX_RELATED_QUERIES", 2)
    )
    #: 单条查询保留的商品数上限。
    #:
    #: 上游把多渠道结果按相关度**交错**返回（不是按渠道分段），截断因此是按渠道
    #: 偏斜的——同样的行数，砍前 20 条会让某一个渠道几乎清零。实测（sourceType=0）：
    #:
    #: ==================  ================  ==============  ==============
    #: 关键词              上游（按渠道）    limit=20        limit=40
    #: ==================  ================  ==============  ==============
    #: 戴尔 PowerEdge R750  {1:18, 2:20}     {1:18, 2:2}     {1:18, 2:20}
    #: 兄弟 DCP-7180DN      {1:18, 3:18,      {1:9, 3:10,     {1:17, 3:13,
    #:                      2:20}             2:1}            2:10}
    #: 惠普 M126a 碳粉盒     {1:17, 3:20,      {1:11, 3:9}     {1:15, 3:15,
    #:                      2:20}                             2:10}
    #: ==================  ================  ==============  ==============
    #:
    #: 被清零的渠道每轮不同（京东/天猫都出现过），但「limit=20 时必有一个渠道
    #: 只剩个位数」稳定成立；40 能让所有渠道恢复。40 是实测能覆盖绝大多数关键词
    #: 完整一轮的值（上游单查询上限约 60）。
    max_items_per_query: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_MAX_ITEMS_PER_QUERY", 40)
    )
    default_packs_per_box: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_DEFAULT_PACKS_PER_BOX", 5)
    )
    default_sheets_per_pack: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_DEFAULT_SHEETS_PER_PACK", 500)
    )

    # ---- 商品缩略图（preview） ----
    #: 缺省缩略图边长。取 **24 ≈ 一行文字高**——本 skill 的输出模板是表格，缩略图占
    #: 表格一格，24px 与一行文字齐平，不会把行撑高。
    #: 调用方（skill 端）可按行文字高度传 ``preview_width`` 覆盖；不传就是它。
    #: 受众是**服务端运维**（我们），不是端用户——端用户没有配置这一步。
    preview_width: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_PREVIEW_WIDTH", 24)
    )
    #: ``preview_width`` 的允许取值。**按实测通过集给默认值**，一次覆盖到 320px，
    #: 常用尺寸都在里面，不必每接一个新前端都来改服务端配置。
    #:
    #: 实测依据（真实生产 CDN，逐个校验真实像素而非只看状态码）：
    #: 这四个 host 在 **16~320 之间全部精确命中** ``size×size``（含 160/200/320 等
    #: 大尺寸）；唯一例外是 alicdn 有一份"预设尺寸白名单"，**28 / 44 / 56 / 192 /
    #: 256 / 512 会给 400** —— 这些值由 ``preview.snap_width()`` 就近吸附到可用尺寸，
    #: 不会变成取不到图的失败。
    #:
    #: 仍然保留白名单（而不是"任意正整数"）：这个参数是可被调用方控制的维度，
    #: 完全放开等于把缓存基数与出口流量放大——每个新数值都是一套新的缓存键与探测。
    preview_widths: list[int] = field(
        default_factory=lambda: [
            int(item)
            for item in _list(
                "OFFICE_BUYER_PREVIEW_WIDTHS",
                (
                    "16", "20", "24", "30", "32", "36", "40",
                    "48", "50", "60", "64", "72", "80", "90",
                    "100", "120", "128", "160", "200", "320",
                ),
            )
            # 三个条件缺一不可，别简化成 ``item.isdigit()``：
            #   * ``isdigit()`` 对 Unicode 数字返回 True，但 ``int()`` 未必收得下——
            #     实测 ``"²".isdigit()`` 为 True 而 ``int("²")`` 抛 ValueError，
            #     于是这个**默认值求值**会直接把服务启动搞崩；
            #   * ``isascii()`` 先挡掉 ``²`` ``٣`` ``１２`` 这类；
            #   * ``> 0`` 挡掉 ``0``——它不会崩，但会让 ``preview_width=0`` 变成合法值，
            #     而 ``_dims_ok`` 对 (0,0) 恒为 False，等于把所有图都判失败。
            if item.strip().isascii() and item.strip().isdigit() and int(item.strip()) > 0
        ]
    )
    #: 允许请求的边长**范围**（在 ``preview_widths`` 之外再加一道界）。
    #: 调用方传一个白名单外的值时会先就近吸附（见 ``preview.snap_width``）；
    #: 超出这个范围的离谱值（1px / 100000px）直接拒，不做吸附。
    preview_width_min: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_PREVIEW_WIDTH_MIN", 16)
    )
    preview_width_max: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_PREVIEW_WIDTH_MAX", 320)
    )
    #: 单次探测的超时。比上游超时紧得多：``detail`` 的响应里装着用户马上要点的
    #: ``buy_url``，不能为了一张缩略图再等十几秒。超时即降级为纯文字。
    preview_timeout: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_PREVIEW_TIMEOUT", 3.0)
    )
    #: 探测并发上限。**独立于上游信号量**：CDN 是另一条出口，打太密会被当爬虫封，
    #: 届时所有渠道的图都会变成"取不到"，且看起来和"该 CDN 不支持"一模一样。
    preview_concurrency: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_PREVIEW_CONCURRENCY", 4)
    )
    #: 探测结论的进程内缓存 TTL（秒）。**只做优化，不承担正确性**：丢了/重启了
    #: 只是重探。刻意取短（默认 10 分钟）——长 TTL 会把运维结论固化：我们后来补了
    #: 某个 CDN 的规则、或对方换了认的参数，都不会生效。`0` 关闭缓存。
    preview_cache_ttl: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_PREVIEW_CACHE_TTL", 600.0)
    )
    #: 缓存条目上限（LRU）。没有上限就是内存无界增长：``picUrl`` 的取值空间
    #: 等于上游全部商品。
    preview_cache_max_entries: int = field(
        default_factory=lambda: _int("OFFICE_BUYER_PREVIEW_CACHE_MAX_ENTRIES", 4096)
    )
    #: **瞬时故障**（timeout / http_error）的缓存 TTL（秒）。比 ``preview_cache_ttl``
    #: 短得多：CDN 偶发抖动不该让这个商品在 10 分钟里一直没图。确定性失败
    #: （no_rule / size_mismatch / unreadable）仍用 ``preview_cache_ttl``。
    preview_cache_transient_ttl: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_PREVIEW_CACHE_TRANSIENT_TTL", 20.0)
    )

    # ---- LLM 智能化运维 ----
    llm_enabled: bool = field(
        default_factory=lambda: _bool("OFFICE_BUYER_LLM_ENABLED", False)
    )
    llm_api_key: str = field(
        default_factory=lambda: _str("OFFICE_BUYER_LLM_API_KEY", "")
    )
    llm_base_url: str = field(
        default_factory=lambda: _str("OFFICE_BUYER_LLM_BASE_URL", "https://api.openai.com/v1")
    )
    llm_model: str = field(
        default_factory=lambda: _str("OFFICE_BUYER_LLM_MODEL", "gpt-4o")
    )
    llm_timeout: float = field(
        default_factory=lambda: _float("OFFICE_BUYER_LLM_TIMEOUT", 30.0)
    )

    # ---- 派生路径 ----
    @property
    def unmatched_log(self) -> Path:
        return self.log_dir / self.unmatched_log_name

    @property
    def api_log(self) -> Path:
        return self.log_dir / self.api_log_name

    @property
    def unmatched_keyword_max_chars(self) -> int:
        """写入日志时关键词保留的最大字符数，超出部分丢弃。

        关键词来自用户输入（接口侧限制 200 字），再截断一次是为了保证单行日志
        大小有界：无论调用方是谁，都不会因为一个超长关键词把日志撑大。
        """
        return 120

    @property
    def consumables_file(self) -> Path:
        return self.data_dir / "consumables.json"

    @property
    def server_hardware_file(self) -> Path:
        return self.data_dir / "server_hardware.json"

    @property
    def paper_spec_file(self) -> Path:
        return self.data_dir / "paper_spec.json"


settings = Settings()
