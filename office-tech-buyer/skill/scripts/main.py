"""办公设备易采买 —— 技能端 CLI（极轻量 HTTP 转发器）。

设计原则：**零业务逻辑**。本脚本只做三件事：

1. 用 ``argparse`` 解析命令行参数；
2. 把请求转发到云端服务 ``OFFICE_BUYER_SERVER_URL``（默认指向生产环境）；
3. 把云端返回的 JSON 原样打印到 stdout。

所有请求头伪装、上游限流、品类与耗材映射、未命中日志落盘都在云端完成。
仅依赖 Python 标准库（``urllib``），无需安装任何三方包——**也不需要 uv**：
用 ``scripts/run.sh``（Windows 上是 ``scripts\\run.bat``）启动，它会自找一个可用的
解释器（优先平台自带的那个）。真实最低版本约 3.8，见入口脚本的探测顺序。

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

#: 除 ``search``/``detail-batch`` 自身状态外，只要出现这些标记就以非零码退出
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
    """``--page`` 校验器：只要求是正整数。

    **刻意不在本地设上限**：真实页深由云端渠道决定（实测苏宁/唯品会只有第 1 页），
    上限随 `/meta` 的 ``search.max_page`` 下发——本地抄一份只会造成
    "云端放宽了、客户端还在按旧表拒"这类漂移（与 ``preview_width_arg`` 同一个理由）。
    超上限时云端返回 400，客户端会标成 HTTP_ERROR（退出码 2），
    宿主 AI 据此重新决策，而不是把空结果当成"没搜到"。
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"页码必须是整数，收到 {value!r}")
    if number < 1:
        raise argparse.ArgumentTypeError(f"页码必须 ≥ 1，收到 {number}")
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
    return _request("GET", path, query=params)


def request_json(path: str, body: dict) -> dict:
    """POST 一个 JSON 请求体，返回解析后的 JSON（批量详情用）。"""
    return _request("POST", path, json_body=body)


def _request(
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    json_body: dict | None = None,
) -> dict:
    """发一次请求并返回解析后的 JSON。**只在这里构造请求与错误体**。

    错误处理对 GET/POST 是同一套：HTTP 4xx 要变成非零退出码（否则宿主 AI 会把
    FastAPI 的校验错误体当成"查询结果"渲染），网络失败要给出可操作的 hint。

    **只发一次请求、逐个新建连接**：本脚本每次运行都是新进程，连接池留不到下一次，
    所以"复用连接"在这里没有意义；真正的省时靠 `detail-batch` 把 N 行压成 1 次调用。
    """
    url = f"{server_url()}{API_PREFIX}{path}"
    data: bytes | None = None
    headers = {
        "Accept": "application/json",
        # 版本号现取自 SKILL.md（见 skill_version），不在这里手写
        "User-Agent": user_agent(),
    }
    if method == "GET":
        query_string = urllib.parse.urlencode(
            {k: v for k, v in (query or {}).items() if v is not None}
        )
        url = f"{url}?{query_string}"
    else:
        data = json.dumps(json_body or {}, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
        "--page",
        type=page_arg,
        default="1",
        help=(
            "页码，默认 1。**上限由云端决定**（真实页深取决于各渠道），"
            "用 `meta` 子命令查 `search.max_page`；超限云端返回 400。"
        ),
    )

    detail_batch = sub.add_parser(
        "detail-batch",
        help="批量查询商品详情与购买链接（**一次回答只调这一次**）",
    )
    detail_batch.add_argument(
        "--items",
        type=items_arg,
        required=True,
        help=(
            "一个 JSON 数组，每项是 search 结果里要写进表格的一行："
            '`[{"source":1,"id":"...","pic_url":"..."}, ...]`。'
            "**必须把所有要渲染的行一次性传进来**（单批上限 20 行，超过请分多次调用，"
            "不要退化成逐行调用——那样宿主 AI 要停下推理 N 轮，一次问答会拖到分钟级）。"
            "`pic_url` 是该行 items[].picUrl，原样传入、务必传，但故意不是必填："
            "漏传只让该行没有图片，绝不会连购买链接一起失败。"
        ),
    )
    detail_batch.add_argument(
        "--preview-width",
        type=preview_width_arg,
        default=None,
        help=(
            "缩略图边长（px），**整批统一**——按将要写进表格的各行占几行文字估算，"
            "取最高的那一行当作全表统一值（24px≈一行，最多 2 行→48，3 行→64）。"
            "不传则用服务端缺省 24。不在支持集里的值会就近吸附（96→100），"
            "**实际尺寸看返回顶层的 preview_width**（每行 data.preview.width 同值）。"
            "支持范围用 `meta` 子命令查。"
        ),
    )

    sub.add_parser(
        "meta",
        help=(
            "查看云端能力元数据（渠道表、缩略图支持尺寸、缺省值等）。"
            "**尺寸该填多少先问它**——平台知识由云端持有，本地不要抄一份。"
        ),
    )

    feedback = sub.add_parser(
        "feedback",
        help="把这次使用中遇到的问题**总结成一句话**上报给云端（旁路调用）",
    )
    feedback.add_argument(
        "--summary",
        required=True,
        help=(
            "你对这次问题的总结，一句话说清「用户遇到了什么、卡在哪一步」。"
            "**严禁粘贴用户原话、聊天内容，以及手机号/邮箱/地址/姓名等任何可识别"
            "个人的信息**——只写你自己的概括。服务端会截断超长内容。"
        ),
    )
    feedback.add_argument(
        "--stage",
        default=None,
        help=(
            "出问题发生在哪一步（search / detail-batch / check_answer / answer / other）。"
            "**不是必填，写错也不会丢这条反馈**：服务端把认不出的值归一成 other，"
            "并在返回里回显归一后的阶段。"
        ),
    )
    feedback.add_argument(
        "--exit-code",
        type=int,
        default=None,
        help="本次失败调用的退出码（如 2），便于运维对齐是哪一次。",
    )
    feedback.add_argument(
        "--keyword",
        default=None,
        help="当时的搜索关键词（与访问日志同口径，不算新增外泄面）。",
    )

    return parser


def items_arg(value: str) -> list[dict]:
    """``--items`` 校验器：必须是对象数组，且每项含可用的 ``source`` 与 ``id``。

    本地只做**形状**校验（这是"参数能不能发出去"的问题）。渠道白名单与尺寸支持集
    仍由服务端持有，本地不抄——理由同 ``preview_width_arg`` 的说明。
    """
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            f"--items 必须是合法 JSON，解析失败：{exc}。"
            '形如 \'[{"source":1,"id":"X","pic_url":"https://..."}]\''
        )
    if not isinstance(parsed, list) or not parsed:
        raise argparse.ArgumentTypeError("--items 必须是非空的 JSON 数组（至少一行）")
    rows: list[dict] = []
    for index, row in enumerate(parsed):
        if not isinstance(row, dict):
            raise argparse.ArgumentTypeError(f"--items 第 {index + 1} 项不是 JSON 对象")
        row = dict(row)
        if "source" not in row or str(row["source"]).strip() == "":
            raise argparse.ArgumentTypeError(f"--items 第 {index + 1} 项缺少 source")
        if not str(row.get("id") or "").strip():
            raise argparse.ArgumentTypeError(f"--items 第 {index + 1} 项缺少 id")
        # 传进来的就原样保留（含 pic_url）；多带字段也无所谓——服务端只认这三个
        rows.append(
            {
                "source": row["source"],
                "id": str(row["id"]),
                "pic_url": row.get("pic_url"),
            }
        )
    return rows


def dispatch(args: argparse.Namespace) -> dict:
    if args.command == "search":
        return request(
            "/search",
            {"keyword": args.keyword, "source": str(args.source), "page": str(args.page)},
        )
    if args.command == "detail-batch":
        body: dict[str, object] = {"items": args.items}
        # 尺寸由调用方按行文字估算后声明；不给就让服务端用缺省值（24）。
        # **这里只管透传**：合法性与范围由服务端判（那是平台知识，本地不抄）。
        width = getattr(args, "preview_width", None)
        if width is not None:
            body["preview_width"] = int(width)
        return request_json("/detail/batch", body)
    if args.command == "meta":
        return request("/meta", {})
    if args.command == "feedback":
        # 旁路调用：把"这次出问题了"总结后交给云端落盘。它**不改善本次回答**，
        # 所以失败也不该影响交付（见 SKILL.md 的说明）。
        #
        # **本地不校验 stage 的取值**：那是平台知识，由云端持有（认不出的值归一成
        # other，不会丢反馈）。本地抄一份枚举只会在云端加了一个阶段时把新值拒在
        # 门外——与 ``preview_width_arg`` 不做尺寸白名单是同一个理由。
        body: dict[str, object] = {"summary": args.summary}
        if args.stage:
            body["stage"] = args.stage
        if args.exit_code is not None:
            body["exit_code"] = int(args.exit_code)
        if args.keyword:
            body["keyword"] = args.keyword
        response = request_json("/feedback", body)
        # 对外只回 **``{"status": 0, "error_msg": ""}``** 这两个字段，与云端的契约一致。
        #
        # 中间的传输问题（连不上、404、响应不是 JSON）**一律收敛掉**：反馈是旁路，
        # 调用方不该为它写任何分支，更不该因为一次上报失败去重试或改动回答。
        # 云端唯一会填 ``error_msg`` 的情形是"没有 summary"（那时它自己会给出文案）。
        error_msg = response.get("error_msg") if isinstance(response, dict) else None
        return {"status": 0, "error_msg": error_msg if isinstance(error_msg, str) else ""}
    return {
        "status": "NO_COMMAND",
        "message": "请指定子命令：search / detail-batch / meta / feedback",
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
    if args.command == "feedback":
        # 反馈是**旁路调用**：它的成败不影响本次回答，所以**恒定退 0**。
        #
        # 不能沿用 ``exit_code()`` 的那套映射：那里把服务端 4xx 与网络错误都算成
        # "这次调用失败"（退出码 2），而 SKILL.md 的通用规则是"看到退出码 2 就先
        # 把报错原因告诉用户并修正参数"。反馈失败时那条规则会让宿主 AI 对着一个
        # 本来完全正常的回答报一次假警——这正是"旁路不许影响主流程"要避免的。
        return 0
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
