# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""办公设备易采买 —— 技能端 CLI（极轻量 HTTP 转发器）。

设计原则：**零业务逻辑**。本脚本只做三件事：

1. 用 ``argparse`` 解析命令行参数；
2. 把请求转发到云端服务 ``OFFICE_BUYER_SERVER_URL``（默认指向生产环境）；
3. 把云端返回的 JSON 原样打印到 stdout。

所有请求头伪装、上游限流、品类与耗材映射、未命中日志落盘都在云端完成。
仅依赖 Python 标准库（``urllib``），无需安装任何三方包。

**版本号的唯一来源是 ``SKILL.md`` 的 frontmatter**：本脚本每次启动时从中读一次
（见 ``skill_version()``），不再自己写一份常量——两处手写必然漂移。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path

# 本机自测时改回这台地址（服务端默认监听 11443）
#DEFAULT_SERVER_URL = "http://localhost:11443"
DEFAULT_SERVER_URL = "https://api.ninenode.com/api/office-buyer"
API_PREFIX = "/api/v1"
TIMEOUT_SECONDS = 60.0

#: 技能根目录下的 ``SKILL.md`` —— **版本号的唯一来源**。用 ``__file__`` 定位而不是
#: 当前工作目录：宿主的 cwd 未必是技能根目录（目录布局始终是 ``skill/SKILL.md`` +
#: ``skill/scripts/main.py``，本地与安装后都一样）。
SKILL_MD = Path(__file__).resolve().parent.parent / "SKILL.md"

#: 版本号允许出现的字符。UA 是**请求头**，值里一旦有换行就等于让本地文件决定
#: 发出去的报文长什么样，所以这里先做白名单校验，不合格就当作读不到。
_VERSION_TOKEN = re.compile(r"^[0-9A-Za-z._+\-]{1,32}$")


@lru_cache(maxsize=1)
def skill_version() -> str:
    """从 ``SKILL.md`` 的 frontmatter 里读 ``version``；读不到就返回空串。

    **读不到不当错误**：UA 退化成不带版本号的形式，请求照常发出去，退出码不变。
    版本只是运维看日志时的线索（``logs/api.log`` 的 ``ua`` 字段），不该让"文件缺失 /
    frontmatter 改写"这类本地问题把查询一起阻断。
    """
    try:
        text = SKILL_MD.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    frontmatter = re.match(r"^---\s*\n(.*?)\n---", text, re.S)  # 只看 frontmatter，别误命中正文
    if not frontmatter:
        return ""
    found = re.search(r"^version\s*:([^\n]*)", frontmatter.group(1), re.M)
    if not found:
        return ""
    value = found.group(1).strip().strip("'\"")
    return value if _VERSION_TOKEN.match(value) else ""


def user_agent() -> str:
    """请求 UA：标明调用方是技能脚本，并带上 ``SKILL.md`` 里的版本号（拿不到就不带）。"""
    version = skill_version()
    return f"office-tech-buyer-skill/{version}" if version else "office-tech-buyer-skill"

#: 合法渠道值。服务端只做 ``ge=0, le=99`` 的宽校验，像 ``--source=99`` 这种非法值
#: 会被上游当成一次正常查询、静默返回 NO_RESULTS —— 宿主 AI 会据此告诉用户"没搜到"，
#: 而真相是参数错误。所以在**本地**就按白名单拒掉，绝不把非法值发出去。
VALID_SOURCES = (0, 1, 2, 3, 4, 5, 7, 8)
SOURCE_LABELS = {
    0: "全部",
    1: "淘宝/天猫",
    2: "京东",
    3: "拼多多",
    4: "苏宁",
    5: "唯品会",
    7: "抖音",
    8: "快手",
}
MAX_PAGE = 50

#: 除 ``search``/``detail`` 自身状态外，只要出现这些标记就以非零码退出
FATAL_STATUSES = {
    "SERVER_UNREACHABLE",
    "INVALID_JSON",
    "INTERNAL_ERROR",
    "UPSTREAM_ERROR",
    "HTTP_ERROR",
}


def source_arg(value: str) -> str:
    """``--source`` 校验器：必须是已验证的渠道值，否则本地报错（argparse 退出码 2）。"""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"渠道必须是整数，收到 {value!r}。可选值："
            + " ｜ ".join(f"{k}={v}" for k, v in SOURCE_LABELS.items())
        )
    if number not in VALID_SOURCES:
        raise argparse.ArgumentTypeError(
            f"渠道 {number} 不合法。可选值："
            + " ｜ ".join(f"{k}={v}" for k, v in SOURCE_LABELS.items())
        )
    return str(number)


def page_arg(value: str) -> str:
    """``--page`` 校验器：必须是 1~``MAX_PAGE`` 的整数，否则本地报错。"""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"页码必须是整数，收到 {value!r}")
    if not 1 <= number <= MAX_PAGE:
        raise argparse.ArgumentTypeError(f"页码必须在 1~{MAX_PAGE} 之间，收到 {number}")
    return str(number)


def preview_width_arg(value: str) -> str:
    """``--preview-width`` 校验器：只要是个正整数就放行。

    **刻意不在本地设"支持哪些尺寸"的白名单**：那是平台知识（各 CDN 的接受度不同），
    由云端持有、并在 ``GET /api/v1/meta`` 下发。本地拦一道只会让"云端放宽了尺寸、
    但客户端还在按旧表拒"这类问题出现——尺寸合不合法交给云端判，**不在支持集里会
    就近吸附**，超出范围才由云端返回 400。
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"缩略图尺寸必须是整数，收到 {value!r}")
    if number <= 0:
        raise argparse.ArgumentTypeError(f"缩略图尺寸必须为正整数，收到 {number}")
    return str(number)


def _reconfigure(stream: object) -> object:
    """把流切到 UTF-8；不是 UTF-8 且可包装时返回新的包装器，否则原样返回。"""
    encoding = (getattr(stream, "encoding", None) or "").upper()
    if encoding == "UTF-8":
        return stream
    try:
        return io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        return stream


def _fix_stdout() -> None:
    """修复 Windows GBK 控制台下输出中文的 UnicodeEncodeError。

    ``stdout`` 与 ``stderr`` 都要修：正常结果是 JSON（stdout），而 argparse 的参数
    报错走 stderr —— 只修 stdout 的话，本脚本给出的中文修正提示在 GBK 控制台上
    会变成乱码，等于没有提示。
    """
    sys.stdout = _reconfigure(sys.stdout)
    sys.stderr = _reconfigure(sys.stderr)


def server_url() -> str:
    """云端服务地址，环境变量优先，否则用 ``DEFAULT_SERVER_URL``。"""
    url = os.environ.get("OFFICE_BUYER_SERVER_URL", "").strip() or DEFAULT_SERVER_URL
    return url.rstrip("/")


def request(path: str, params: dict[str, str]) -> dict:
    """GET 云端接口并返回解析后的 JSON。"""
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{server_url()}{API_PREFIX}{path}?{query}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            # 版本号现取自 SKILL.md（见 skill_version），不在这里手写
            "User-Agent": user_agent(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = {"status": "HTTP_ERROR", "message": body}
        if not isinstance(payload, dict):
            payload = {"status": "HTTP_ERROR", "message": str(payload)}
        payload.setdefault("http_status", exc.code)
        payload.setdefault("request_url", url)
        # 服务端 4xx 说明这次调用本身就有问题（参数不合法、路由不存在…）。标成
        # HTTP_ERROR 让退出码变非零，否则宿主 AI 会把错误响应当成"查询结果"继续渲染。
        payload.setdefault("status", "HTTP_ERROR")
        return payload
    except urllib.error.URLError as exc:
        return {
            "status": "SERVER_UNREACHABLE",
            "message": f"无法连接云端服务 {server_url()}：{exc.reason}",
            "hint": (
                "请确认云端服务已启动，或设置环境变量 "
                "OFFICE_BUYER_SERVER_URL 指向正确的服务地址。"
            ),
            "request_url": url,
        }

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {
            "status": "INVALID_JSON",
            "message": "云端返回内容不是合法 JSON",
            "raw": raw[:2000],
            "request_url": url,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="办公设备易采买 —— 全品类办公设备与耗材比价（云端转发）",
    )
    sub = parser.add_subparsers(dest="command")

    search_parser = sub.add_parser("search", help="搜索办公设备、耗材或纸品文具")
    search_parser.add_argument(
        "--keyword",
        required=True,
        help=(
            "搜索关键词，如 '惠普 M126a'；查配套耗材用「设备型号 + 耗材类别词」，"
            "如 '惠普 DeskJet 2720 墨盒'"
        ),
    )
    search_parser.add_argument(
        "--source",
        type=source_arg,
        default="0",
        help="渠道 0:全部 1:淘宝/天猫 2:京东 3:拼多多 4:苏宁 5:唯品会 7:抖音 8:快手",
    )
    search_parser.add_argument(
        "--page", type=page_arg, default="1", help=f"页码，默认 1（上限 {MAX_PAGE}）"
    )

    detail_parser = sub.add_parser("detail", help="查询商品详情与购买链接")
    detail_parser.add_argument("--id", required=True, help="商品 ID（search 结果中的 goodsId）")
    detail_parser.add_argument(
        "--source",
        type=source_arg,
        required=True,
        help="渠道来源，必须与 search 结果中的 source 一致",
    )
    detail_parser.add_argument(
        "--pic-url",
        default=None,
        help=(
            "该行 search 结果里的 items[].picUrl，原样传入。它是云端构造缩略图的输入"
            "（部分渠道的详情接口未授权、拿不到图片地址，不传这些渠道就没有缩略图）。"
            "**务必传**，但故意不是必填：漏传只应让该行没有图片，绝不能连购买链接一起失败。"
            "云端会把它当不可信输入过白名单校验，本地不要做任何处理。"
        ),
    )
    detail_parser.add_argument(
        "--preview-width",
        type=preview_width_arg,
        default=None,
        help=(
            "缩略图边长（px）。**按行文字高度估算，全表统一**——先看将要写进表格的各行"
            "占几行文字（24px≈一行），取**最高的那一行**作为统一值（最多 2 行→48，"
            "3 行→64），然后把这个值传给每一行。不传则用服务端缺省 24。"
            "取值不在服务端支持集里会就近吸附（96→100），**实际尺寸看返回的 "
            "data.preview.width**。支持范围用 `meta` 子命令查。"
        ),
    )

    sub.add_parser("unmatched", help="查看云端未命中关键词日志统计（运维用）")
    sub.add_parser(
        "meta",
        help=(
            "查看云端能力元数据（渠道表、缩略图支持尺寸、缺省值等）。"
            "**尺寸该填多少先问它**——平台知识由云端持有，本地不要抄一份。"
        ),
    )

    return parser


def dispatch(args: argparse.Namespace) -> dict:
    if args.command == "search":
        return request(
            "/search",
            {"keyword": args.keyword, "source": str(args.source), "page": str(args.page)},
        )
    if args.command == "detail":
        params = {
            "id": args.id,
            "source": str(args.source),
            # 云端据此构造并校验缩略图；它不是客户端的业务字段，只是原样转发
            "pic_url": args.pic_url,
        }
        # 尺寸由调用方按行文字估算后声明；不给就让服务端用缺省值（24）。
        # **这里只管透传**：合法性与范围由服务端判（那是平台知识，本地不抄）。
        width = getattr(args, "preview_width", None)
        if width is not None:
            params["preview_width"] = width
        return request("/detail", params)
    if args.command == "unmatched":
        return request("/consumable/unmatched", {"limit": "200"})
    if args.command == "meta":
        return request("/meta", {})
    return {
        "status": "NO_COMMAND",
        "message": "请指定子命令：search / detail / unmatched / meta",
        "server": server_url(),
    }


def exit_code(result: object) -> int:
    """把响应映射成退出码：``0`` 正常，``2`` 这次调用失败（宿主 AI 必须据此重新决策）。

    除了网络层错误，**服务端 4xx（``HTTP_ERROR``）也算失败**：它返回的是 FastAPI 的
    参数校验错误体，不是比价结果。旧版把它当成功（退出码 0），宿主 AI 会把一个错误
    响应当作"查询结果"渲染给用户。
    """
    if not isinstance(result, dict):
        return 0
    status = result.get("status")
    if status == "NO_COMMAND":
        return 1
    if status in FATAL_STATUSES:
        return 2
    return 0


def main() -> int:
    _fix_stdout()
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 1

    result = dispatch(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
