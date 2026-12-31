"""端到端冒烟测试：启动真实 FastAPI 应用，并用 MockTransport 替换上游。

运行：``python -I tests/smoke_test.py``（在 server/ 目录下执行）

覆盖：
1. 映射命中场景（惠普 M126a）→ matched=true 且带出原装/兼容耗材查询
2. 未命中场景（未知型号）→ matched=false 且写入 logs/unmatched.log
3. 纸品单价换算（A4 复印纸 70g）
4. 详情接口的购买链接解析与缩略图（preview）探测
5. 未授权渠道（buy_url 为空）时的 warnings 提示
6. 上游 5xx 重试耗尽后的 UPSTREAM_ERROR 降级
7. 缩略图探测的四种结果：通过 / 静默回原图 / 重定向不跟随 / 非图片
8. 反馈接口：总结只落 ``feedback.log``，且**不漏进** ``api.log``
"""

from __future__ import annotations

import asyncio
import json
import shutil
import struct
import sys
import tempfile
import zlib
from dataclasses import replace
from pathlib import Path

import httpx

SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_DIR))

from app import main as app_main  # noqa: E402
from app.api.v1 import feedback as feedback_route  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services import api_log  # noqa: E402
from app.services import category_engine as engine  # noqa: E402
from app.services import feedback_log  # noqa: E402
from app.services.maishou88 import maishou  # noqa: E402
from app.services.preview import preview_probe  # noqa: E402

#: 白名单内的假 CDN 主机（``example.com`` 不在白名单，用它会让探测恒定 no_rule）
CDN_HOST = "img.alicdn.com"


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
PNG_800 = make_png(800, 800)

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


# --------------------------------------------------------------------------- #
# 上游打桩
# --------------------------------------------------------------------------- #
def _search_payload(keyword: str, source: int, page: int) -> dict:
    """按关键词造稳定的假商品数据。

    与 tests/conftest.py 的 ``search_payload`` **同构**（两处必须一致，否则 smoke_test
    与服务端用例测的不是同一个上游）：每渠道三行、行内容按 idx 决定、标题带渠道号，
    且 ``source=0`` 只回上游真实默认池 1/2/3（扇出由服务端补齐其余渠道）。
    """
    channels = [2, 1, 3] if source == 0 else [source]
    platform_titles = {
        1: "淘宝/天猫", 2: "京东", 3: "拼多多",
        4: "苏宁", 5: "唯品会", 7: "抖音", 8: "快手",
    }
    rows = []
    for channel in channels:
        for idx in (1, 2, 3):
            if "复印纸" in keyword:
                spec = {1: "5包箱装 2500张", 2: "1包 500张 单包", 3: "20包 整箱批发"}[idx]
                title = f"{keyword} {spec} c{channel}"
            elif "88A" in keyword:
                title = {
                    1: "惠普(HP) CC388A 88A 原装碳粉盒 硒鼓",
                    2: "适用惠普 88A 碳粉盒 兼容 M126a M1136 国产",
                    3: "惠普 88A 碳粉盒 原装 再生 得力388AXT",
                }[idx] + f" c{channel}"
            else:
                title = f"{keyword} 商用办公款 {platform_titles.get(channel, '')} c{channel}i{idx}"
            rows.append(
                {
                    "goodsId": f"{channel}{page}{idx}0001",
                    "sourceType": channel,
                    "title": title,
                    "shopName": "京东自营官方旗舰店" if channel == 2 else f"品牌专营店{channel}",
                    "originalPrice": 1299 - idx * 10,
                    "actualPrice": 92.5 if "复印纸" in keyword else 1099 - idx * 50,
                    "couponPrice": None,
                    "commission": 12.5,
                    "monthSales": 3000 + idx,
                    "picUrl": f"https://img.alicdn.com/bao/uploaded/i{idx}/sample.jpg",
                }
            )
    return {"code": 200, "message": "ok", "data": rows}


def _detail_payload(goods_id: str, source: int) -> dict:
    return {
        "code": 200,
        "data": {
            # 刻意放一个与请求参数不同的 goodsId：上游会把天猫/京东的 id 重映射，
            # clean_detail 必须回填调用方传入的那个。
            "goodsId": "9999999999",
            "title": "惠普 M126a 多功能一体机 支持增值税专用发票 全国联保 1年上门服务",
            "shopName": "京东自营官方旗舰店",
            "originalPrice": 1299,
            "actualPrice": 1099,
            "monthSales": 5000,
            # 必须在 CDN 白名单内，否则缩略图探测恒定 no_rule、新逻辑等于没测。
            # 带上 goodsId，测试才能用不同 id 驱动探测走不同分支。
            "picUrl": f"https://{CDN_HOST}/bao/uploaded/i1/{goods_id}.jpg",
        },
    }


def _preview_handler(request: httpx.Request) -> httpx.Response:
    """假 CDN：覆盖 通过 / 静默回原图 / 重定向 / 非图片 四种结果。"""
    path = request.url.path
    if "redirect" in path:
        return httpx.Response(
            302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
        )
    if "origin800" in path:
        return httpx.Response(200, content=PNG_800, headers={"content-type": "image/png"})
    if "garbage" in path:
        return httpx.Response(200, content=b"not an image", headers={"content-type": "text/plain"})
    return httpx.Response(200, content=PNG_24, headers={"content-type": "image/png"})


def _target_payload(goods_id: str, source: int) -> dict:
    if int(source) == 3:  # 拼多多：模拟未授权，拿不到转链
        return {"code": 200, "data": {}}
    return {
        "code": 200,
        "data": {"appUrl": f"https://item.example.com/{goods_id}", "kl": f"￥ABC{goods_id}￥"},
    }


def make_handler(fail_search_times: int = 0):
    state = {"search_fails": fail_search_times}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "homepage/searchList" in url:
            if state["search_fails"] > 0:
                state["search_fails"] -= 1
                return httpx.Response(503, text="upstream busy")
            body = request.content.decode("utf-8")
            params = dict(httpx.QueryParams(body))
            return httpx.Response(
                200,
                json=_search_payload(
                    params.get("keyword", ""),
                    int(params.get("sourceType", 0)),
                    int(params.get("page", 1)),
                ),
                headers={"content-type": "application/json"},
            )
        if "goods/detail" in url:
            payload = json.loads(request.content.decode("utf-8"))
            # id 以 ``jd`` 开头：模拟**详情接口未授权**（实测京东 `code 202 jd未授权`，
            # data 为 null），此时服务端只能靠调用方回传的 pic_url 拿图片地址。
            if str(payload["goodsId"]).startswith("jd"):
                return httpx.Response(
                    200, json={"status": "error", "code": 202, "message": "jd未授权", "data": None}
                )
            return httpx.Response(200, json=_detail_payload(payload["goodsId"], payload["sourceType"]))
        if "share/getTargetUrl" in url:
            payload = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200, json=_target_payload(payload["goodsId"], payload["sourceType"])
            )
        return httpx.Response(404, text="not found")

    return handler


async def install_mock(fail_search_times: int = 0) -> None:
    """把上游 httpx 客户端替换为 MockTransport，并单独给缩略图探测打桩。

    两者的 client 必须**分开**：上游 client 是 ``follow_redirects=True``，
    缩略图探测器绝不能复用它（复用等于把"不跟随重定向"这道防护打开）。
    """
    await maishou.startup()
    await maishou.shutdown()
    maishou._client = httpx.AsyncClient(  # noqa: SLF001  (测试专用注入)
        timeout=httpx.Timeout(5.0),
        transport=httpx.MockTransport(make_handler(fail_search_times)),
    )
    await preview_probe.startup()
    preview_probe.cache_clear()
    preview_probe._client = httpx.AsyncClient(  # noqa: SLF001
        timeout=httpx.Timeout(5.0),
        follow_redirects=False,
        transport=httpx.MockTransport(_preview_handler),
    )


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
async def run() -> int:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    log_path = settings.unmatched_log
    # 日志目录整段换到临时目录：这是一次独立冒烟，既不该被上次残留影响，
    # 也不该往真实 logs/ 里灌测试流量（api.log 会被上百次调用写满，把线上
    # "用户查了什么"的记录搅浑）。中间件与两个写入器都从模块级 settings 取值，
    # 所以这三处一起换。
    log_dir = Path(tempfile.mkdtemp(prefix="office-buyer-smoke-"))
    original_settings = settings
    patched = replace(settings, log_dir=log_dir)
    app_main.settings = patched
    api_log.settings = patched
    engine.settings = patched
    feedback_log.settings = patched
    feedback_route.settings = patched
    api_log.reset_api_log()
    feedback_log.reset_feedback_log()
    log_path = patched.unmatched_log

    await install_mock()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
        print("\n[1] 基础端点")
        r = await api.get("/")
        check("GET / 返回 200", r.status_code == 200, str(r.status_code))
        r = await api.get("/health")
        health = r.json()
        check(
            "GET /health 报告映射表条数",
            r.status_code == 200 and health["mappings"]["consumables"] > 0,
            json.dumps(health.get("mappings", {})),
        )

        print("\n[2] 映射命中：惠普 M126a")
        r = await api.get("/api/v1/search", params={"keyword": "惠普 M126a", "source": 0})
        body = r.json()
        check("HTTP 200", r.status_code == 200, str(r.status_code))
        check("matched=true", body.get("matched") is True, json.dumps(body)[:200])
        check("matched_by=consumables", body.get("matched_by") == "consumables")
        kinds = [q["kind"] for q in body.get("queries", [])]
        check("包含 primary 查询", "primary" in kinds, str(kinds))
        check("包含 consumable 耗材查询", "consumable" in kinds, str(kinds))
        check(
            "耗材关键词不带「原装/适用」后缀",
            all(
                "原装" not in q["keyword"] and "适用" not in q["keyword"]
                for q in body["queries"]
                if q["kind"] == "consumable"
            ),
            str([q["keyword"] for q in body["queries"] if q["kind"] == "consumable"]),
        )
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        check("主查询有结果", primary["count"] > 0, str(primary["count"]))
        check("主查询 status=OK", primary["status"] == "OK", primary["status"])
        # source=0 扇出后 items 是 7 家并集、顺序按渠道号，第一行不一定来自京东——
        # 按渠道挑一行来断言字段（扇出后"第一行是谁"不再是契约）。
        jd = next(i for i in primary["items"] if i["source"] == 2)
        check("商品含 platform 字段", jd["platform"] == "京东", jd["platform"])
        check("商品含 attributes.supply_type", "supply_type" in jd["attributes"])
        check("商品含 coupon_desc 字段", "coupon_desc" in jd)
        check("整机/耗材类不做单价折算", jd["unit_price"] is None, str(jd["unit_price"]))
        consumable_q = next(q for q in body["queries"] if q["kind"] == "consumable")
        tiers = [i["attributes"]["supply_type"] for i in consumable_q["items"]]
        check(
            "同批耗材结果里原装与兼容并存，按行 attributes 区分",
            "原装" in tiers and "第三方兼容" in tiers,
            str(tiers),
        )
        oem = [
            i["attributes"]
            for i in consumable_q["items"]
            if i["attributes"].get("supply_tier") == "oem_likely"
        ]
        # 关联查询（耗材）**不扇出**，假上游对 source=0 回 1/2/3 三家 × 3 行，
        # 所以带原厂前缀的那一行会出现 3 次（每渠道一次）。
        check(
            "带原厂前缀的原装款标注 supply_tier=oem_likely",
            len(oem) >= 1 and len(oem) == len({i["source"] for i in consumable_q["items"] if
                                               i["attributes"].get("supply_tier") == "oem_likely"}),
            str(len(oem)),
        )
        check(
            "标称原装的再生品 supply_tier 降级为 compatible",
            any(
                i["attributes"].get("supply_tier") == "compatible"
                for i in consumable_q["items"]
            ),
        )
        check(
            "channels_covered 由实际数据推导（source=0 扇出后覆盖全部渠道）",
            {c["source"] for c in body["channels_covered"]} == {1, 2, 3, 4, 5, 7, 8},
            json.dumps(body["channels_covered"], ensure_ascii=False),
        )
        check("未命中日志未被写入", not log_path.exists())

        print("\n[3] 未命中：未知冷门设备型号123")
        r = await api.get(
            "/api/v1/search",
            params={"keyword": "未知冷门设备型号123"},
            headers={"x-forwarded-for": "203.0.113.7, 10.0.0.1"},
        )
        body = r.json()
        check("matched=false", body.get("matched") is False)
        check("返回 hint 兜底提示", "hint" in body and len(body["hint"]) > 10)
        check(
            "不回传日志原文与调用方 IP",
            "log_line" not in body and "client_ip" not in body,
            json.dumps(sorted(body), ensure_ascii=False),
        )
        check("未命中时仍返回原始关键词查询", body["queries"][0]["label"] == "原始关键词直搜")
        check("未命中日志已落盘", log_path.exists())
        log_text = log_path.read_text(encoding="utf-8")
        check("日志含关键词", "未知冷门设备型号123" in log_text, log_text[:200])
        check("日志含 IP", "203.0.113.7" in log_text, log_text[:200])
        check(
            "日志格式符合规范",
            "[UNMATCHED] Keyword: 未知冷门设备型号123 | IP: 203.0.113.7" in log_text,
            log_text[:300],
        )

        print("\n[4] 纸品单价换算：A4 复印纸 70g")
        r = await api.get("/api/v1/search", params={"keyword": "A4 复印纸 70g"})
        body = r.json()
        check("matched=true", body.get("matched") is True)
        check(
            "unit_calculation=calculate_per_pack_price",
            body.get("unit_calculation") == "calculate_per_pack_price",
        )
        items = next(q for q in body["queries"] if q["kind"] == "primary")["items"]
        by_count = {i["attributes"].get("pack_count"): i["unit_price"] for i in items}
        check(
            "整箱条目折算为 ¥18.5/包",
            by_count.get(5, {}).get("unit_price") == 18.5,
            json.dumps(by_count.get(5), ensure_ascii=False),
        )
        check(
            "整箱条目 basis=box",
            by_count.get(5, {}).get("basis") == "box",
            str(by_count.get(5, {}).get("basis")),
        )
        check(
            "单包条目 basis=single_pack",
            by_count.get(1, {}).get("basis") == "single_pack",
            str(by_count.get(1, {}).get("basis")),
        )
        check(
            "单价换算不臆造：未标注规格时 basis=basis_unknown 且 unit_price 为空",
            all(
                i["unit_price"]["basis"] != "basis_unknown" or i["unit_price"]["unit_price"] is None
                for i in items
            ),
        )
        check(
            "每行都带 unit_calculation 与 unit_price_basis",
            body.get("unit_price_basis", {}).get("pieces_per_box") == 2500,
            json.dumps(body.get("unit_price_basis")),
        )

        print("\n[4b] 单价换算的保守性（直接调用引擎，覆盖矛盾标题）")
        paper_match = engine.build_match("A4 复印纸 70g")

        def convert(title: str, price: float = 61.9) -> dict:
            return engine.enrich_item({"title": title, "actualPrice": price}, paper_match)[
                "unit_price"
            ]

        # 同一标题里「单包 500 张」与「整箱 5 包」并存 → 必须判为歧义，不二选一
        conflict = convert("a4纸70g单包500张一包批发整箱5包装一箱")
        check("矛盾标题判为 ambiguous", conflict["basis"] == "ambiguous", conflict["basis"])
        check("未给出唯一单价", conflict["unit_price"] is None, str(conflict["unit_price"]))
        check(
            "列出两种解读候选",
            {c["basis"] for c in conflict["candidates"]} == {"single_pack", "box"},
            json.dumps(conflict["candidates"], ensure_ascii=False),
        )
        check(
            "候选单价分别为 ¥61.9（单包）与 ¥12.38（整箱）",
            {c["unit_price"] for c in conflict["candidates"]} == {61.9, 12.38},
            str([c["unit_price"] for c in conflict["candidates"]]),
        )

        two_counts = convert("得力A4纸70g整箱5包4包复印纸")
        check("多个冲突件数判为 ambiguous", two_counts["basis"] == "ambiguous", two_counts["basis"])

        check(
            "无规格信息时 basis_unknown",
            convert("A4纸 70g")["basis"] == "basis_unknown",
            convert("A4纸 70g")["basis"],
        )
        check(
            "整箱 2500 张折合 5 包 = ¥12.38/包",
            convert("A4复印纸70g 2500张 整箱")["unit_price"] == 12.38,
            str(convert("A4复印纸70g 2500张 整箱")["unit_price"]),
        )
        check(
            "不足一包按张折算",
            convert("A4复印纸70g 100张 试用装")["basis"] == "per_sheet",
            convert("A4复印纸70g 100张 试用装")["basis"],
        )
        check(
            "单包 500 张即单包价",
            convert("A4复印纸70g 500张 单包")["basis"] == "single_pack",
            convert("A4复印纸70g 500张 单包")["basis"],
        )

        print("\n[5] 详情接口：链接 / 缩略图")
        pic = f"https://{CDN_HOST}/bao/uploaded/i1/210001.jpg"
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "210001", "pic_url": pic}
        )
        body = r.json()
        check("status=OK", body.get("status") == "OK", str(body.get("status")))
        data = body["data"]
        check("解析出购买链接", data["buy_url"] == "https://item.example.com/210001", data["buy_url"])
        check("解析出淘口令", data["coupon_code"].startswith("￥"), data["coupon_code"])
        check(
            "缩略图已逐条校验（返回 24px 地址）",
            data["preview"] is not None and data["preview"]["width"] == 24
            and data["preview"]["url"].endswith("_24x24.jpg"),
            json.dumps(data["preview"], ensure_ascii=False),
        )
        check(
            "warnings 为空（正常商品不该有任何告警）",
            body["warnings"] == [],
            str(body["warnings"]),
        )
        check(
            "不含任何上游原始结构（连字段名清单都不给）",
            not any("raw" in k for k in data)
            and "detail_fields" not in json.dumps(body, ensure_ascii=False),
            json.dumps(sorted(data), ensure_ascii=False),
        )
        check(
            "不含 pic_url（唯一用途已由服务端完成，客户端拿它没有用处）",
            "pic_url" not in data and "picUrl" not in json.dumps(body, ensure_ascii=False),
            json.dumps(sorted(data), ensure_ascii=False),
        )
        check(
            "不含推广佣金与调用方 IP",
            "commission" not in json.dumps(body, ensure_ascii=False)
            and "client_ip" not in body,
            "",
        )

        print("\n[5a] 详情接口未授权的渠道（实测京东）：靠调用方回传的 pic_url 出图")
        # 上游 goods/detail 对 jd 前缀的 id 返回 data=null（模拟京东 code 202 jd未授权）
        jd_pic = f"https://{CDN_HOST}/bao/uploaded/i1/jd210001.jpg"
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "jd210001", "pic_url": jd_pic}
        )
        body = r.json()
        check("传了 pic_url → 仍能出缩略图", body["data"]["preview"] is not None,
              json.dumps(body["data"]["preview"], ensure_ascii=False))
        check("  购买链接不受详情未授权影响",
              body["data"]["buy_url"] == "https://item.example.com/jd210001",
              body["data"]["buy_url"])
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "jd210001"})
        body = r.json()
        check("漏传 pic_url → 只是没有图，链接照常返回",
              body["data"]["preview"] is None
              and body["data"]["buy_url"] == "https://item.example.com/jd210001",
              json.dumps(body["warnings"], ensure_ascii=False))

        print("\n[5b] 缩略图探测的四种结果")
        # a) 静默回原图：CDN 对不认识的参数返回 800×800，必须判失败并降级
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-origin800",
                    "pic_url": f"https://{CDN_HOST}/origin800.jpg"},
        )
        body = r.json()
        check("静默回原图 → preview 为 null", body["data"]["preview"] is None,
              json.dumps(body["data"]["preview"]))
        check("  提示原因（size_mismatch）", any("size_mismatch" in w for w in body["warnings"]),
              str(body["warnings"]))
        check("  不回传探测目标主机", "img.alicdn.com" not in " ".join(body["warnings"]),
              str(body["warnings"]))
        check("  **购买链接不受影响**",
              body["data"]["buy_url"] == "https://item.example.com/jd-origin800",
              body["data"]["buy_url"])

        # b) 重定向：白名单内的 host 想把人引到内网，必须不跟随
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-redirect",
                    "pic_url": f"https://{CDN_HOST}/redirect.jpg"},
        )
        body = r.json()
        check("重定向 → preview 为 null", body["data"]["preview"] is None, "")
        check("  原因标为 redirect（不是 http_error）",
              any("redirect" in w for w in body["warnings"]), str(body["warnings"]))
        check("  **购买链接不受影响**",
              body["data"]["buy_url"] == "https://item.example.com/jd-redirect",
              body["data"]["buy_url"])

        # c) 非图片内容
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-garbage",
                    "pic_url": f"https://{CDN_HOST}/garbage.jpg"},
        )
        body = r.json()
        check("非图片内容 → preview 为 null", body["data"]["preview"] is None, "")
        check("  原因标为 unreadable", any("unreadable" in w for w in body["warnings"]),
              str(body["warnings"]))

        # d) 白名单之外的地址：一个字节都不发，直接降级
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-outside",
                    "pic_url": "https://evil.example.com/tracker.jpg"},
        )
        body = r.json()
        check("白名单外的 pic_url → preview 为 null（不发请求）",
              body["data"]["preview"] is None, "")
        check("  原因标为 no_rule", any("no_rule" in w for w in body["warnings"]),
              str(body["warnings"]))

        # e) preview_width 白名单：调用方可控维度，非法值必须 400
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "210001", "pic_url": pic, "preview_width": 9999},
        )
        check("preview_width=9999 返回 400（不放开可控维度）", r.status_code == 400,
              str(r.status_code))

        print("\n[6] 未授权渠道：拼多多拿不到转链")
        r = await api.get("/api/v1/detail", params={"source": 3, "id": "310001"})
        body = r.json()
        check("buy_url 为空", body["data"]["buy_url"] == "")
        check("warnings 提示未授权", any("未授权" in w for w in body["warnings"]), str(body["warnings"]))
        check("warnings 带上渠道名", any("拼多多" in w for w in body["warnings"]), str(body["warnings"]))
        check(
            "warnings 区分「下架/不支持转链」等其它可能原因",
            any("下架" in w for w in body["warnings"]),
            str(body["warnings"]),
        )

        print("\n[6b] 详情字段完整性")
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        body = r.json()
        check(
            "返回调用方传入的 goodsId（上游会重映射，不得回显上游值）",
            body["goodsId"] == "210001" and body["data"]["goodsId"] == "210001",
            f'{body["goodsId"]} / {body["data"]["goodsId"]}',
        )
        check(
            "显式声明上游未提供开票资质字段",
            body["invoice_data_available"] is False,
            str(body.get("invoice_data_available")),
        )

        print("\n[6c] 服务器配件关键词：只追加 ECC、不写死容量/频率")
        r = await api.get("/api/v1/search", params={"keyword": "戴尔 PowerEdge R750"})
        body = r.json()
        acc = [q for q in body["queries"] if q["kind"] == "accessory"]
        check("命中 server_hardware", body["matched_by"] == "server_hardware", body["matched_by"])
        memory = next((q["keyword"] for q in acc if "内存" in q["keyword"]), "")
        check(
            "内存关键词规格后置、只追加 ECC",
            memory == "戴尔 R750 服务器内存 ECC",
            memory,
        )
        check(
            "内存关键词不含形态词与代际（只做 spec_match 标注）",
            not any(t in memory for t in ("RDIMM", "UDIMM", "LRDIMM", "DDR4", "DDR5")),
            memory,
        )
        check(
            "内存关键词不含容量与频率（由用户需求决定）",
            "32G" not in memory and "3200MHz" not in memory,
            memory,
        )
        check(
            "配件结果标注 spec_match 且未被过滤",
            all(
                i["attributes"]["spec_match"]["verdict"] in {"match", "conflict", "unknown"}
                for q in acc
                for i in q["items"]
            )
            and all(q["items"] for q in acc),
            str([(q["keyword"], q["count"]) for q in acc]),
        )

        print("\n[7] mapping 接口已下线（回归保护）")
        r = await api.get("/api/v1/consumable/mapping", params={"device": "R750"})
        check("GET /consumable/mapping 返回 404", r.status_code == 404, str(r.status_code))
        r = await api.get("/")
        check(
            "根端点清单不再列出 mapping",
            not any("consumable/mapping" in e for e in r.json()["endpoints"]),
            str(r.json()["endpoints"]),
        )

        print("\n[8] 未命中统计")
        r = await api.get("/api/v1/consumable/unmatched", params={"limit": 50})
        body = r.json()
        stats = body["stats"]
        # 计数只来自 [3] 的 /search 未命中；原先 [7] 的 mapping 未命中也会写一条，该端点已下线
        check("统计 total >= 1", stats["total"] >= 1, str(stats["total"]))
        check(
            "Top 关键词含未知型号",
            any("未知冷门设备型号123" == k["keyword"] for k in stats["top_keywords"]),
            json.dumps(stats["top_keywords"], ensure_ascii=False),
        )
        check(
            "不回传日志原文与内部路径",
            "recent" not in body
            and "log_path" not in stats
            and "log_files" not in stats,
            json.dumps(sorted(body), ensure_ascii=False),
        )

        print("\n[9] 上游 5xx：重试耗尽后降级为 UPSTREAM_ERROR")
        await install_mock(fail_search_times=99)
        r = await api.get("/api/v1/search", params={"keyword": "惠普 M126a"})
        body = r.json()
        primary = next(q for q in body["queries"] if q["kind"] == "primary")
        check("HTTP 仍为 200（不因单个查询失败而报错）", r.status_code == 200, str(r.status_code))
        check("primary.status=UPSTREAM_ERROR", primary["status"] == "UPSTREAM_ERROR", primary["status"])
        check("错误信息被捕获", bool(primary["error"]), str(primary["error"]))

        print("\n[10] 参数校验")
        r = await api.get("/api/v1/search", params={"keyword": ""})
        check("空关键词返回 422", r.status_code == 422, str(r.status_code))
        r = await api.get("/api/v1/detail", params={"source": 2})
        check("detail 缺 id 返回 422", r.status_code == 422, str(r.status_code))

        print("\n[11] 热重载映射表")
        r = await api.post("/api/v1/consumable/reload")
        check("reload 成功", r.status_code == 200 and r.json()["status"] == "OK")

        print("\n[12] API 访问日志（运维回看：用户都查了什么）")
        stats = (await api.get("/api/v1/ops/api-log/stats")).json()["stats"]
        check("stats 有调用量", stats["total"] > 0, str(stats.get("total")))
        check("stats 按接口分组", any(r["name"] == "/api/v1/search" for r in stats["by_path"]),
              json.dumps(stats["by_path"], ensure_ascii=False))
        check("stats 统计了未命中数", "unmatched" in stats, str(stats.get("unmatched")))
        check("stats 含 Top 查询词",
              any(r["name"] == "未知冷门设备型号123" for r in stats["top_keywords"]),
              json.dumps(stats["top_keywords"], ensure_ascii=False)[:200])
        check(
            "stats 不回传 IP 列表与逐条原文",
            "127.0.0.1" not in json.dumps(stats, ensure_ascii=False),
            "",
        )

        hits = (await api.get("/api/v1/ops/api-log/search", params={"q": "未知冷门"})).json()
        check("按关键词检索能命中", hits["count"] >= 1, str(hits["count"]))
        check(
            "检索结果已脱敏（无 ip / ua）",
            all("ip" not in h and "ua" not in h for h in hits["hits"]),
            json.dumps(hits["hits"][:1], ensure_ascii=False),
        )

        # 探活路径不该进日志（否则噪声会淹没真实查询）
        before = (await api.get("/api/v1/ops/api-log/stats")).json()["stats"]["total"]
        await api.get("/health")
        after = (await api.get("/api/v1/ops/api-log/stats")).json()["stats"]["total"]
        check("探活路径不入日志", after == before + 1, f"{before} → {after}（+1 是 stats 自己）")

        print("\n[13] 缩略图的 buy_url 解耦（图片失败绝不影响链接）")
        for name, pic in [
            ("静默回原图", f"https://{CDN_HOST}/origin800.jpg"),
            ("重定向", f"https://{CDN_HOST}/redirect.jpg"),
            ("非图片", f"https://{CDN_HOST}/garbage.jpg"),
            ("白名单外", "https://evil.example.com/x.jpg"),
            ("畸形 URL", "http://[bad"),
            ("超长 URL", f"https://{CDN_HOST}/{'a' * 5000}.jpg"),
        ]:
            r = await api.get(
                "/api/v1/detail",
                params={"source": 2, "id": "jd210001", "pic_url": pic},
            )
            body = r.json()
            check(
                f"{name}：200 且 buy_url 正常、preview 为 null",
                r.status_code == 200
                and body["data"]["preview"] is None
                and body["data"]["buy_url"] == "https://item.example.com/jd210001",
                f'{r.status_code} preview={body["data"]["preview"]}',
            )

        print("\n[14] 渠道（source）语义：用户的筛选不能被内部编排改掉")
        # 上面 [9] 用 fail_search_times=99 把上游换成了"永远 5xx"的桩，之后一直没换回来。
        # 本节要测的是**正常的**覆盖范围，必须先装一个干净的上游——
        # 否则扇出 7 家全挂，channels_covered 恒为空，测出来的是 [9] 的残留状态。
        await install_mock()
        for source, platform in ((2, "京东"), (3, "拼多多"), (0, "全部")):
            r = await api.get("/api/v1/search", params={"keyword": "惠普 M126a", "source": source})
            queries = r.json()["queries"]
            check(
                f"source={source} 时所有查询都用该渠道（{platform}）",
                all(q["source"] == source and q["platform"] == platform for q in queries),
                json.dumps([(q["kind"], q["source"]) for q in queries], ensure_ascii=False),
            )

        # source=0 扇出后覆盖全部渠道；显式渠道只覆盖它自己
        body0 = (await api.get("/api/v1/search", params={"keyword": "惠普 M126a", "source": 0})).json()
        covered0 = {c["source"] for c in body0["channels_covered"]}
        check("source=0 扇出覆盖全部 7 家渠道", covered0 == {1, 2, 3, 4, 5, 7, 8}, str(sorted(covered0)))
        body2 = (await api.get("/api/v1/search", params={"keyword": "惠普 M126a", "source": 2})).json()
        covered2 = {c["source"] for c in body2["channels_covered"]}
        check("source=2 只覆盖京东（扇出不得越权）", covered2 == {2}, str(sorted(covered2)))

        print("\n[15] 反馈接口：LLM 的总结只落 feedback.log，且不漏进 api.log")
        r = await api.post(
            "/api/v1/feedback",
            json={
                "summary": "用户抱怨搜不到奔图 P2200 的兼容硒鼓",
                "stage": "search",
                "exit_code": 2,
                "keyword": "奔图 P2200",
            },
            headers={"user-agent": "office-tech-buyer-skill/1.3.6"},
        )
        body = r.json()
        check("POST /feedback 返回 200", r.status_code == 200, str(r.status_code))
        check("响应只有 status 与 error_msg", set(body) == {"status", "error_msg"}, str(sorted(body)))
        check("status 恒为 0", body.get("status") == 0, str(body.get("status")))
        check("成功时 error_msg 为空", body.get("error_msg") == "", repr(body.get("error_msg")))

        entries = feedback_log.read_entries()
        check("落盘一行", len(entries) == 1, str(len(entries)))
        entry = entries[-1]
        check("摘要按原文记录", entry["summary"].startswith("用户抱怨搜不到"), entry["summary"])
        check("上下文齐全", entry.get("exit_code") == 2 and entry.get("keyword") == "奔图 P2200")
        check("UA 带版本号", entry.get("ua") == "office-tech-buyer-skill/1.3.6", str(entry.get("ua")))

        # 未知 stage 归一为 other，而不是丢掉整条反馈（归一结果只在日志里，不回显）
        r = await api.post("/api/v1/feedback", json={"summary": "阶段写错了", "stage": "nonsense"})
        check("未知 stage 归一为 other 且不报错",
              r.status_code == 200 and r.json()["error_msg"] == "", str(r.json()))

        # 没有 summary 是**唯一**会有 error_msg 的情形，而它仍然是一个 200
        r = await api.post("/api/v1/feedback", json={})
        check("缺 summary 仍是 200 且带 error_msg",
              r.status_code == 200 and r.json()["status"] == 0 and r.json()["error_msg"],
              str(r.json()))
        r = await api.post("/api/v1/feedback", json={"summary": "   "})
        check("全空白 summary 等同没有", r.status_code == 200 and r.json()["error_msg"], str(r.json()))

        # 超长只截断，不拒绝（也就不会出现 422 错误页）
        r = await api.post("/api/v1/feedback", json={"summary": "长" * 9000})
        check("超长 summary 仍是 200（截断存下）", r.status_code == 200, str(r.status_code))

        # 隐私回归：api.log 里那几条 POST /feedback 不得含正文。
        # 断言**字段名集合**而不是子串——子串断言太脆弱（正文里出现 "ip"/"stage"
        # 这类词就会误报），而字段集合恰好是"有没有多记东西"的直接证据。
        # 本节一共发了 5 次：正常 / 未知 stage / 缺 summary / 全空白 / 超长。
        # 后两次**没写盘**（没有 summary 就没有信息量），所以也没有 stage/summary_length
        # ——这正是我们要的形状：没落盘就不留补充字段。
        api_entries = [
            json.loads(line) for line in api_log.api_log_writer().read_lines() if line.strip()
        ]
        hit = [e for e in api_entries if e.get("path") == "/api/v1/feedback"]
        check("api.log 记下了这些 feedback 调用", len(hit) == 5, str(len(hit)))
        allowed = {"ts", "method", "path", "ip", "status", "ms", "ua", "host",
                   "stage", "summary_length"}
        check("api.log 的 feedback 行只有白名单字段（正文没被记走）",
              all(set(e) <= allowed for e in hit), str([sorted(e) for e in hit]))
        check("api.log 不含反馈正文",
              all("兼容硒鼓" not in json.dumps(e, ensure_ascii=False) for e in hit))
        check("落盘成功的那三条只补 stage 与 summary_length",
              sum(1 for e in hit if {"stage", "summary_length"} & set(e)) == 3,
              str([sorted(e) for e in hit]))

        # 刻意**没有**读取端点
        check("GET /feedback 不存在（405）", (await api.get("/api/v1/feedback")).status_code == 405)
        check("无 /ops/feedback 端点", (await api.get("/api/v1/ops/feedback")).status_code == 404)

        r = await api.get("/health")
        check("health 报告 feedback_log 路径", r.json()["feedback_log"]["path"] == str(patched.feedback_log),
              r.json()["feedback_log"]["path"])
        r = await api.get("/api/v1/meta")
        check("meta 不暴露反馈（它只回能力）",
              "feedback" not in json.dumps(r.json(), ensure_ascii=False))

    await maishou.shutdown()

    # 还原（把临时日志目录里的产物顺手清掉，不留垃圾）
    app_main.settings = original_settings
    api_log.settings = original_settings
    engine.settings = original_settings
    feedback_log.settings = original_settings
    feedback_route.settings = original_settings
    api_log.reset_api_log()
    feedback_log.reset_feedback_log()
    shutil.rmtree(log_dir, ignore_errors=True)

    print("\n" + "=" * 62)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    for item in FAILED:
        print(f"  - {item}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
