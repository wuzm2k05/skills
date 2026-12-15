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
    #: 1.2.0：客户端响应不再回传任何上游原始信息与服务端运维数据
    #: （items[].commission / items[].idx、detail 的 raw_summary、search 的
    #: client_ip 与 log_line、unmatched 的 recent 与日志路径、502 的上游响应片段）
    app_version: str = "1.2.0"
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
