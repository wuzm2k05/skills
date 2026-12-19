"""详情接口：购买链接、淘口令、专票、质保，以及未授权渠道的降级提示。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.maishou88 import parse_invoice, parse_warranty


class TestDetailOk:
    async def test_returns_buy_url_and_coupon_code(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        assert r.status_code == 200

        body = r.json()
        assert body["status"] == "OK"
        assert body["platform"] == "京东"
        assert body["warnings"] == []

        data = body["data"]
        assert data["buy_url"] == "https://item.example.com/210001"
        assert data["coupon_code"] == "￥ABC210001￥"
        assert data["goodsId"] == "210001"
        assert data["source"] == 2

    async def test_keeps_the_goods_id_it_was_called_with(self, api: httpx.AsyncClient) -> None:
        """返回的 goodsId 必须是**调用方传入**的那个。

        上游会把天猫/京东的 goodsId 重映射成内部值（实测 12 次里 8 次变异），
        响应里的 id 与请求的 id 不同。客户端拿返回的 id 再去调 detail 会查错商品，
        所以 clean_detail 必须回填传入值——这条断言就是防止有人把它「修正」成
        上游回显值。conftest.DETAIL_DATA 刻意放了一个不同的 goodsId。
        """
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        body = r.json()

        assert body["goodsId"] == "210001"
        assert body["data"]["goodsId"] == "210001"

    async def test_flags_invoice_data_as_unavailable(self, api: httpx.AsyncClient) -> None:
        """上游详情接口不提供开票资质字段，响应要显式声明，宿主 AI 才能整列抑制。

        实测扫描 detail 全部 69~70 个字段（京东/拼多多/天猫）都没有「发票/专票/
        质保/保修/联保/三包」信号，所以这里恒为 false；解析器本身没问题
        （见 TestInvoiceParsing 的合成文本用例）。
        """
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        assert r.json()["invoice_data_available"] is False

    async def test_parses_vat_invoice_and_warranty(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        data = r.json()["data"]

        assert data["invoice"]["supported"] is True
        assert data["invoice"]["evidence"] == "增值税专用发票"
        assert data["warranty"]["kind"] == "全国联保"
        assert data["warranty"]["term"] == "1年"

    async def test_returns_no_upstream_structures(self, api: httpx.AsyncClient) -> None:
        """响应里不得出现任何上游原始结构，连字段名清单都不给。

        detail 有 69~70 个字段，客户端一个都用不上；而 ``commission``（推广佣金）、
        ``shopLogo``、``supplierCode`` 之类更不该外流。字段名清单虽然不含值，但它
        描述的是上游内部结构，同样属于服务端实现细节——一旦回传，客户端就会开始
        依赖字段名，日后换上游即成为破坏性变更。

        ``pic_url`` 也已在响应里摘掉：它唯一的用途是"构造缩略图地址"，而这件事
        现在由服务端在本接口内完成（``data.preview``）。少了这个字段，
        "退回原图"这条规则在结构上就不可能被违反。
        """
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        body = r.json()

        assert "raw_summary" not in body["data"]
        assert "detail_fields" not in json.dumps(body, ensure_ascii=False)
        assert "target_fields" not in json.dumps(body, ensure_ascii=False)
        # clean_detail 只应产出这些比价字段，多一个都算泄漏
        assert set(body["data"]) == {
            "goodsId", "source", "platform", "title", "shopName",
            "buy_url", "coupon_code", "original_price", "actual_price",
            "coupon_price", "month_sales", "preview", "invoice", "warranty",
        }


class TestDetailPreview:
    """缩略图：构造 + 像素校验 + best-effort 降级。

    设计要点（见 reference/api.md 与 skill-server-boundary.md §2.1）：
    - 校验挂在 ``detail`` 上，因为客户端本来就要为每一行要渲染的商品调它；
    - 图片地址有两个来源、**调用方回传的优先**：部分渠道（实测京东）详情接口未授权，
      上游返回 ``data: null``，服务端自己拿不到图片地址，只能靠 ``pic_url`` 入参；
    - ``preview`` 为 ``None`` 表示"该行降级为纯文字"，**不是错误**；
    - **探测失败绝不影响 ``buy_url``**——链接是用户马上要点的东西。
    """

    #: 白名单内的图片地址（``example.com`` 不在白名单，用它会让探测恒定 no_rule）
    THUMB = "https://img.alicdn.com/bao/uploaded/i1/{}.jpg"

    async def test_returns_verified_thumbnail(self, api: httpx.AsyncClient) -> None:
        """白名单 host + 真 24×24 响应 → 返回可直接写进表格的地址。"""
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        data = r.json()["data"]

        assert data["preview"] is not None
        assert data["preview"]["width"] == 24
        assert data["preview"]["url"].endswith("_24x24.jpg")
        assert data["preview"]["url"].startswith("https://img.alicdn.com/")

    async def test_pic_url_argument_used_when_upstream_unauthorized(
        self, api: httpx.AsyncClient
    ) -> None:
        """**京东场景**：上游详情未授权（data 为 null）时，仍要能出缩略图。

        实测京东 ``goods/detail`` 恒返回 ``code 202 jd未授权 / data: null``，
        所以服务端唯一的图片地址来源就是调用方回传的 ``pic_url``。这条用例就是
        锁住"传了 pic_url 就必须能出图"，否则京东整列都没图。
        """
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd210001", "pic_url": self.THUMB.format("jd210001")},
        )
        body = r.json()
        data = body["data"]

        assert r.status_code == 200
        assert data["preview"] is not None, body["warnings"]
        assert data["preview"]["url"].endswith("_24x24.jpg")
        # 链接照常返回（转链接口是另一条路径，不受详情未授权影响）
        assert data["buy_url"] == "https://item.example.com/jd210001"

    async def test_missing_pic_url_only_costs_the_image(
        self, api: httpx.AsyncClient
    ) -> None:
        """漏传 ``pic_url`` 只应让该行没图，**绝不能连购买链接一起失败**。

        所以这个参数故意不是必填（FastAPI 侧是可选 Query，CLI 侧默认 None）。
        """
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "jd210001"})
        body = r.json()

        assert r.status_code == 200
        assert body["data"]["preview"] is None
        assert body["data"]["buy_url"] == "https://item.example.com/jd210001"

    async def test_no_pic_url_in_response(self, api: httpx.AsyncClient) -> None:
        """``pic_url`` 不再随响应出去（客户端拿它没有用处）。"""
        r = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        assert "pic_url" not in r.json()["data"]
        assert "picUrl" not in json.dumps(r.json(), ensure_ascii=False)

    async def test_size_mismatch_degrades_to_null(self, api: httpx.AsyncClient) -> None:
        """CDN 静默回原图（800×800）→ preview 为 null，且**链接照常返回**。"""
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-origin800", "pic_url": "https://img.alicdn.com/origin800.jpg"},
        )
        body = r.json()
        data = body["data"]

        assert data["preview"] is None
        assert data["buy_url"] == "https://item.example.com/jd-origin800"
        assert any("缩略图未取得" in w for w in body["warnings"])
        # warnings 里只给原因枚举，不回传探测目标（它会被渲染进用户可见的回答）
        assert "size_mismatch" in " ".join(body["warnings"])
        assert "img.alicdn.com" not in " ".join(body["warnings"])

    async def test_redirect_is_not_followed(self, api: httpx.AsyncClient) -> None:
        """白名单 host 返回 302 指向内网 → 判 redirect 失败，**不跟随**。

        跟随的话请求会真的打到 ``169.254.169.254``（云元数据端点）：白名单被绕过。
        """
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-redirect", "pic_url": "https://img.alicdn.com/redirect.jpg"},
        )
        body = r.json()

        assert body["data"]["preview"] is None
        assert "redirect" in " ".join(body["warnings"])
        # 关键：链接不受影响
        assert body["data"]["buy_url"] == "https://item.example.com/jd-redirect"

    async def test_garbage_body_is_unreadable(self, api: httpx.AsyncClient) -> None:
        """返回非图片内容（可能是登录页/错误页）→ 不得当成图片写进表格。"""
        r = await api.get(
            "/api/v1/detail",
            params={"source": 2, "id": "jd-garbage", "pic_url": "https://img.alicdn.com/garbage.jpg"},
        )
        body = r.json()
        assert body["data"]["preview"] is None
        assert "unreadable" in " ".join(body["warnings"])

    async def test_unsupported_width_rejected(self, api: httpx.AsyncClient) -> None:
        """``preview_width`` 是调用方可控维度，只接受已实测的值，其余 400。

        不设白名单的话，传任意值就能让缓存键空间与出口探测流量失控。
        """
        r = await api.get(
            "/api/v1/detail", params={"source": 2, "id": "210001", "preview_width": 9999}
        )
        assert r.status_code == 400
        assert "preview_width" in r.json()["detail"]

    async def test_cache_does_not_change_conclusion(
        self, api: httpx.AsyncClient, api_from_cache: httpx.AsyncClient
    ) -> None:
        """缓存只做优化，不承担正确性：命中缓存与首次探测结论必须一致。"""
        first = await api.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        second = await api_from_cache.get("/api/v1/detail", params={"source": 2, "id": "210001"})
        assert first.json()["data"]["preview"] == second.json()["data"]["preview"]


class TestDetailUnauthorizedChannel:
    async def test_warns_when_target_url_missing(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 3, "id": "310001"})
        body = r.json()

        assert body["status"] == "OK"
        assert body["data"]["buy_url"] == ""
        assert body["data"]["coupon_code"] == ""
        assert any("未授权" in w for w in body["warnings"])
        # 拿不到链接的原因不止「未授权」：商品下架/不支持转链同样会返回空，
        # 措辞要带上渠道名并列出其它可能，避免把平台一律说成「未授权」。
        assert any("拼多多" in w for w in body["warnings"])
        assert any("下架" in w for w in body["warnings"])


class TestDetailValidation:
    async def test_missing_id_rejected(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"source": 2})
        assert r.status_code == 422

    async def test_missing_source_rejected(self, api: httpx.AsyncClient) -> None:
        r = await api.get("/api/v1/detail", params={"id": "210001"})
        assert r.status_code == 422


class TestInvoiceParsing:
    """专票判定必须保守：证据不足时返回 None，不默认按支持处理。"""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("支持开具增值税专用发票", True),
            ("本店可开13%专票", True),
            ("仅支持普通发票", False),
            ("不开发票", False),
            ("商品标题里出现了发票二字", None),
            ("完全没有相关字样", None),
        ],
    )
    def test_supported_flags(self, text: str, expected: bool | None) -> None:
        assert parse_invoice(text)["supported"] is expected

    def test_negative_signal_beats_positive_word(self) -> None:
        # 「不开专票」里含「专票」，必须判为不支持
        assert parse_invoice("本店不开专票，请知悉")["supported"] is False


class TestWarrantyParsing:
    @pytest.mark.parametrize(
        ("text", "kind", "term"),
        [
            ("全国联保 3年", "全国联保", "3年"),
            ("整机质保：2年", "整机质保", "2年"),
            ("提供上门服务", "上门服务", None),
            ("保修12个月", "保修", "12个月"),
            ("无相关说明", None, None),
        ],
    )
    def test_kind_and_term(self, text: str, kind: str | None, term: str | None) -> None:
        result = parse_warranty(text)
        assert result["kind"] == kind
        assert result["term"] == term

    def test_unlabeled_returns_none_confidence(self) -> None:
        assert parse_warranty("")["confidence"] == "none"
