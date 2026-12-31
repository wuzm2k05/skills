# 办公设备易采买 —— 云端服务

为 WorkBuddy / OpenClaw 「办公设备易采买」技能提供后端能力。技能端只做 HTTP 转发，
所有上游请求、限流、品类识别、耗材映射与未命中日志落盘都在本服务内完成。

## 1. 快速开始

依赖与解释器由 [uv](https://docs.astral.sh/uv/) 管理（`pyproject.toml` + `uv.lock`），
本机无需预装 Python：uv 会按 `.python-version`（3.11）自动准备。

```bash
cd server

# 安装 uv（若尚未安装）
# Windows: powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
# macOS/Linux: curl -LsSf https://astral.sh/uv/install.sh | sh

# 安装依赖（含开发/测试组）
uv sync --all-groups

# 开发运行（自动重载）
uv run uvicorn app.main:app --host 0.0.0.0 --port 11443 --reload

# 或直接运行
uv run python -m app.main
```

启动后访问：

- 服务信息 <http://localhost:11443/>
- 健康检查 <http://localhost:11443/health>
- 交互式文档 <http://localhost:11443/docs>

> 服务默认监听 `11443`（`app/config.py` 中的 `Settings.port`），可用 `PORT` 环境变量覆盖。
> 技能端默认连生产地址，本机自测时设 `OFFICE_BUYER_SERVER_URL=http://localhost:11443`。
>
> 上面两条是开发用的前台运行（终端一关就没了）。要在服务器上**后台常驻**，见
> [第 7 节：后台常驻运行](#7-后台常驻运行启动脚本) —— `./scripts/start.sh` 一行即可。

**想看用户都查了什么**：`logs/api.log`（每次调用一行 JSON），或
`curl localhost:11443/api/v1/ops/api-log/stats` 看聚合。见
[第 4.3 节](#43-api-访问日志logsapilog回看用户查了什么)。

## 2. 接口一览

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/v1/search` | 品类识别 + 主设备/耗材/配件并发比价；`source=0` **扇出**查全部渠道（见下） |
| POST | `/api/v1/detail/batch` | **客户端唯一入口**：一次取回最多 20 行的购买链接、淘口令与**已校验的缩略图**（`results[].data.preview`） |
| GET | `/api/v1/detail` | 单条详情，**兼容保留**（skill 端已不再使用，见下） |
| POST | `/api/v1/feedback` | **LLM 上报使用中遇到的问题**（只落盘 `logs/feedback.log`，**没有读取端点**，见 4.4） |
| GET | `/api/v1/consumable/unmatched` | 未命中关键词统计（**运维，不在 skill 端暴露**，用 curl 直调服务端） |
| POST | `/api/v1/consumable/reload` | 热重载 `app/data/*.json`（运维） |
| GET | `/api/v1/ops/api-log/stats` | **API 访问日志统计**：调用量、Top 查询词、独立 IP 数（运维） |
| GET | `/api/v1/ops/api-log/search` | **按关键词/商品 ID 检索调用记录**（已脱敏，运维） |
| GET | `/health` | 健康检查（含映射表条数、两份日志的路径与滚动状态） |

> **为什么批量是客户端唯一入口**：宿主 AI 每调一次工具就要停下推理一轮，逐行调用会把
> 一次问答拖成 N 轮往返（实测一次 15 行的回答在客户端侧约 2 分钟，其中绝大部分是轮次
> 之间的推理空隙，而不是请求本身）。所以 skill 端**只暴露** `detail-batch`
> （`skill/scripts/main.py` 里没有 `detail` 子命令），单条 `GET /detail` 保留供既有外部
> 调用方与测试使用，两边共用同一段逐行逻辑（`detail._resolve_row`），契约不会漂移。

### `detail/batch` 请求与响应

```bash
curl -X POST "http://localhost:11443/api/v1/detail/batch" \
  -H 'Content-Type: application/json' \
  -d '{"preview_width":48,"items":[
        {"source":2,"id":"123456789","pic_url":"https://img14.360buyimg.com/..."},
        {"source":1,"id":"NB0b...","pic_url":"https://img.alicdn.com/..."}]}'
```

| 字段 | 说明 |
| :--- | :--- |
| `items` | 1~20 行，每行 `{source, id, pic_url}`，与单条接口的三个查询参数一一对应。上限 20，超出返回 **400** 并提示分批（刻意不做服务端分批：那样响应与请求就不再一一对应）。 |
| `preview_width` | **整批统一**的缩略图边长，缺省 24。刻意不支持逐行不同宽度——混用会让表格行高参差。吸附后的实际值在顶层 `preview_width` 回报。 |
| `results[]` | **顺序与请求 `items` 完全对应**（内部并发不影响顺序）。每项与单条 `GET /detail` 的响应体**完全同构**。 |
| `count` / `succeeded` / `failed` | 汇总。**单行失败不影响整批**：那一行 `status` 为 `UPSTREAM_ERROR`（或 `INTERNAL_ERROR`）、`data` 为 `null`，整批仍是 200。 |

并发有两道独立的闸：`detail_batch_concurrency`（同时在飞的行数，默认 5）与各行内部仍然
复用的 `upstream_concurrency` / `preview_concurrency`（对外出口速率）。

### 详情行的两个可选参数

（单条 `GET /detail` 与 `detail/batch` 里的每一行语义相同。）

| 参数 | 为什么需要 |
| :--- | :--- |
| `pic_url` | **缩略图的输入**，把该行 `search` 结果里的 `items[].picUrl` 原样传回来。**实测京东的详情接口未授权**（上游恒返回 `code 202 jd未授权`、`data: null`），服务端自己拿不到图片地址——不传这个参数，京东整列都没有缩略图。它是**第三方上游数据、属不可信输入**，服务端按白名单 + 四道校验处理，不合格降级为纯文字。**故意不是必填**：漏传只让该行没图，绝不影响 `buy_url`。 |
| `preview_width` | 缩略图边长，缺省 24（≈一行文字高）。调用方按行文字高度估一个统一值传进来。取值不在支持集里会**就近吸附**（如 28→30、96→100），只有超出 16~320 才 400。 |

### 示例

```bash
# 关键词命中映射表（打印机会自动带出原装 + 兼容耗材）
curl "http://localhost:11443/api/v1/search?keyword=%E6%83%A0%E6%99%AE%20M126a&source=0&page=1"

# 关键词未命中（写入 logs/unmatched.log，返回 matched=false）
curl "http://localhost:11443/api/v1/search?keyword=%E6%9C%AA%E7%9F%A5%E5%86%B7%E9%97%A8%E8%AE%BE%E5%A4%87%E5%9E%8B%E5%8F%B70123"

# 商品详情（批量，最多 20 行）：含已校验的缩略图 preview；为 null 表示该行降级为纯文字
# pic_url 取自 search 结果的 items[].picUrl（京东等未授权渠道必须传，否则没有缩略图）
curl -X POST "http://localhost:11443/api/v1/detail/batch" -H 'Content-Type: application/json' \
  -d '{"preview_width":48,"items":[{"source":2,"id":"123456789","pic_url":"https://img14.360buyimg.com/..."}]}'

# 单条（兼容保留；skill 端不再使用）
curl "http://localhost:11443/api/v1/detail?source=2&id=123456789&preview_width=48"
```

### 扇出：`source=0` 真的查全部渠道

**问题**：上游的 `sourceType=0`（"全部"）实际只返回 1/2/3 三家。过去的后果不只是
覆盖不全——调用方（宿主 AI）为了让答案可信，会**自己写循环逐渠道补搜**：
线上日志实测同一个关键词被"全部 + 逐个渠道"搜了 8~10 次（调用间隔中位数 1.0s，
是脚本循环而非人手动点），一次回答里 60~70% 的搜索调用是重复的。

**做法**：`source=0` 的**主查询**由服务端并发查询 `OFFICE_BUYER_FANOUT_CHANNELS`
（默认 7 家）再合并去重。

| 维度 | 行为 |
| :--- | :--- |
| 触发 | **默认生效**，只对 `source=0` 的**主查询**。显式 `source=1..8` 行为完全不变；关联查询（耗材/配件/纸品）不扇出 |
| 分页 | 第 N 页 = **各渠道各取第 N 页的并集**（上游 `source=0` 没有真正的第 2 页）。每页固定 7 次上游调用，无状态、无需缓存 |
| 去重 | 键是 `title + shopName`（**不是 `goodsId`**——实测同一商品每次调用的 `goodsId` 都会变）。保留先到的那一行，丢掉的数量在 `duplicates_removed` |
| 条数 | 每渠道上限 `OFFICE_BUYER_FANOUT_ITEM_LIMIT`（默认 20），合并后 ≤ 140 条 |
| 延迟 | 典型 8~12s（上游 7 家并发 + 全局限速 `upstream_min_interval=0.15`），最坏由预算封顶 |
| 超时 | 每家 `OFFICE_BUYER_FANOUT_UPSTREAM_TIMEOUT`（8s）× `FANOUT_UPSTREAM_RETRIES`（1 次）；整体 `OFFICE_BUYER_SEARCH_BUDGET`（30s）墙钟预算 |

**两个关键的降级语义**（这是扇出最要紧的部分）：

1. **单渠道失败绝不影响整次请求**：HTTP 仍 200，其余渠道照常返回。
   若全军覆没则报 `UPSTREAM_ERROR`（**而不是 `NO_RESULTS`**——后者会让用户以为
   "这个商品全网没有"，而真相是"这次没查成"）。
2. **预算到点放弃慢渠道并如实标记**。三者含义严格区分：

   | 出现位置 | 含义 |
   | :--- | :--- |
   | `queries[].channels` | **有数据** |
   | `channels_attempted` 里 `NO_RESULTS` | 答了，但没货（如苏宁/唯品会只有第 1 页） |
   | `channels_attempted` 里 `UPSTREAM_ERROR` / `TIMEOUT` + `uncovered_channels` | **本次未覆盖**，回答必须如实说明 |

   只给"未覆盖"是不够的——"答了但没货"与"压根没答"对用户的含义完全不同。
   `TIMEOUT` 只能由服务端判定（渠道自己看不到整体的截止时间）。

**并发**：扇出有自己的闸门 `OFFICE_BUYER_FANOUT_CONCURRENCY`（默认 = 渠道数 7），
并且**跳过**共用的 `upstream_concurrency`（默认 5）——否则 7 家会被压成队列，
"一起发出"名存实亡（尤其当并发的 `detail` 也在抢那 5 个名额时）。
放宽的只是**并发数**，出口速率仍由全局 `_RateLimiter` 兜住。

**关掉扇出**：设 `OFFICE_BUYER_FANOUT_CHANNELS=1,2,3`（等价于上游默认池）。
注意设成**空串**不是"关掉"，而是"没配置"→ 回退到全 7 家。

### `search` 响应结构

```jsonc
{
  "matched": true,                  // false 时客户端宿主 AI 需走两轮兜底（见下）
  "keyword": "惠普 M126a",
  "category": "多功能一体机",
  "matched_by": "consumables",      // consumables | server_hardware | paper_spec | none
  "match_key": "M126a",
  "device_name": "惠普 HP LaserJet Pro MFP M126a",
  "attributes": { "consumable_type": "碳粉盒/硒鼓", "model_code": "CC388A / 88A",
                  "model_keywords": ["惠普 88A 碳粉盒"], "match_how": "key_substring" },
  "unit_calculation": null,         // 纸品/文具才有值，如 calculate_per_pack_price
  "channels_covered": [             // 本次**实际**返回数据的渠道（由数据推导，非请求参数回显）
    { "source": 1, "platform": "淘宝/天猫", "count": 21 },
    { "source": 2, "platform": "京东",      "count": 21 },
    { "source": 3, "platform": "拼多多",     "count": 21 },
    { "source": 4, "platform": "苏宁",      "count": 19 },
    { "source": 5, "platform": "唯品会",     "count": 20 },
    { "source": 7, "platform": "抖音",      "count": 21 },
    { "source": 8, "platform": "快手",      "count": 21 }
  ],
  "queries": [
    {
      "keyword": "惠普 HP LaserJet Pro MFP M126a",
      "kind": "primary",            // primary | consumable | accessory | variant
      "label": "主设备/主商品",
      "source": 0,                  // 用户要的是"全部"——如实回显，不因扇出而改
      "platform": "全部",
      "status": "OK",               // OK | NO_RESULTS | UPSTREAM_ERROR
      "count": 144,                 // 7 家合并去重后的条数
      "fanout": true,               // 扇出专有：非扇出的查询**不带**这个键
      "channels": [ { "source": 1, "platform": "淘宝/天猫", "count": 21 }, "…" ],
      "channels_attempted": [       // 每个渠道本次的**确切结局**
        { "source": 1, "platform": "淘宝/天猫", "status": "OK",           "count": 21 },
        { "source": 4, "platform": "苏宁",      "status": "NO_RESULTS",   "count": 0 },
        { "source": 7, "platform": "抖音",      "status": "TIMEOUT",       "count": 0 },
        "…"
      ],
      "uncovered_channels": [7],    // = attempts 里 UPSTREAM_ERROR / TIMEOUT 的渠道
      "duplicates_removed": 5,
      "items": [
        {
          "goodsId": "…", "source": 2, "platform": "京东",
          "title": "…", "shopName": "…",
          "originalPrice": 1299.0, "actualPrice": 1099.0, "couponPrice": null,
          "coupon_desc": "原价 ¥1299.0，券后 ¥1099.0，省 ¥200.0",
          "attributes": { "supply_type": "原装", "supply_tier": "oem_likely",
                          "model_code": "CC388A" },
          "unit_price": null          // 整机/耗材类恒为 null，仅纸品文具类有折算结果
        }
      ]
    },
    { "kind": "consumable", "label": "惠普 88A 碳粉盒", "items": [] }
  ]
}
```

> ⚠️ **`kind` 是查询分类，不是供应类型判定**。`original` / `compatible` 这组
> 旧标签已下线：上游对关键词里的「原装」「适用」**不做筛选**——「惠普 88A 碳粉盒
> 原装」上游 52 条里 `oem_likely` 只有 2 条（¥529 / ¥1009），`compatible` 47 条
> （最低 ¥5.0、中位 ¥28.0）；「联想 LT2451 粉盒 原装」48 条里 `oem_likely` 4 条
> （¥279–365）、`compatible` 28 条（¥12.6 起）。
> 供应类型一律看每行的 `attributes.supply_type`（文本信号）与
> `attributes.supply_tier`（更保守的旁路判断）。

> ℹ️ **`source=0`（"全部"）由服务端扇出**：上游自身的 `sourceType=0` 只覆盖
> 淘宝/天猫、京东、拼多多三家（跨 8 个关键词 × 2 页的并集 `{1:309, 2:320, 3:170}`），
> 所以服务端对 `source=0` 的**主查询**并发查询全部渠道再合并去重。
> 覆盖范围仍**必须**读 `channels_covered`（它由实际数据推导）；
> `queries[].channels_attempted` 给出每个渠道的确切结局，
> `uncovered_channels` 列出本次**没覆盖**的渠道。
> 显式 `source=1..8` 行为不变（只查那一家）。详见「扇出」一节。

纸品/文具类的 `unit_price` 结构：

```jsonc
{
  "total_price": 69.9,
  "unit_price": 13.98,
  "unit": "包",
  "basis": "box",                     // box | multi_pack | sheet_count | single_pack
                                      // per_sheet | basis_unknown | ambiguous | no_price
  "basis_note": "按整箱 5包折算",
  "unit_calculation": "calculate_per_pack_price",
  "candidates": []                    // 仅 basis=ambiguous 时非空，列出各解读供客户端并列展示
}
```

服务器配件的 `attributes.spec_match`（**只标注，绝不过滤**）：

```jsonc
{
  "supply_type": "原装", "supply_tier": "unknown",
  "spec_match": {
    "verdict": "conflict",            // match | conflict | unknown
    "matched": [],
    "conflicts": ["3.5寸"]            // 要 2.5 寸却出现 3.5 寸这类同族冲突
  }
}
```

> 同批结果里 RDIMM 与 UDIMM 会共现（「戴尔 R750 服务器内存 DDR4 ECC」20 条里
> 两者都有），2.5 寸与 3.5 寸也 6/6 共现——按规格过滤会把结果清空，所以只标
> `conflict` 交给宿主 AI 提示用户核对。

未命中时响应形如：

```jsonc
{
  "matched": false,
  "keyword": "未知冷门设备型号123",
  "hint": "云端静态映射表未命中该设备…请宿主 AI 走**两轮**兜底…第 2 轮**不要再带型号代码**…",
  "queries": [{ "kind": "primary", "label": "原始关键词直搜", "items": [] }]
}
```

> **未命中时宿主 AI 走两轮兜底**（`hint` 字段就是这条指令的载体）：
> 第 1 轮用型号做基线搜索，从 `items[].title` 读出**品牌**与**产品名**；
> 第 2 轮改用「品牌 + 产品名 + 耗材类别词」再查，**不再带型号代码**。
> 原因是家电/数码品类的官方标题不写型号——实测小米台式净饮机
> 「小米 台式净饮机 滤芯」官方/自营 12 条，加回型号的「… 滤芯 MRH152」降到 **0 条**。
> 完整规则见 `../skill/references/answer-rules.md` 第 1 节。

> ⚠️ **响应只回比价用得上的信息**。日志原文（`log_line`）、调用方 IP（`client_ip`）、
> 上游原始结构（`raw_summary` 等字段名清单）、推广佣金（`commission`）都不返回：
> 前三者是服务端运维数据，最后一项与本服务的比价定位无关。要排查未命中情况，直接读
> `logs/unmatched.log`（路径见 `/health`）或看 `/api/v1/consumable/unmatched` 的统计。

> ⚠️ **`pic_url` 也不返回了**（原 skill 端 `thumb.py` 已迁入服务端）。它唯一的用途是
> "构造缩略图地址"，而这件事现在由服务端在详情接口内完成（`data.preview`）。
> 少了这个字段，客户端**在结构上就不可能**把 800×800 的原图写进表格——过去这条规则
> 是靠四处文档加一个检查器在拦，现在靠字段不存在。

### 详情行的 `preview` 字段

```jsonc
{
  "status": "OK",
  "goodsId": "…", "source": 2, "platform": "京东",
  "invoice_data_available": false,
  "warnings": ["缩略图未取得（size_mismatch），该行按纯文字展示"],
  "data": {
    "buy_url": "…", "coupon_code": "…",
    "preview": { "url": "https://img.alicdn.com/…_24x24.jpg", "width": 24 },
    // 取不到时： "preview": null
    "invoice": { … }, "warranty": { … }
  }
}
```

| 要点 | 说明 |
| :--- | :--- |
| **已校验** | `preview` 非 null 即表示服务端**读过图片头**确认过真实像素，可直接写进表格。 |
| **best-effort** | 依赖一次可能超时/被拦的外部探测，**同一 `goodsId` 两次调用可以不同**，不要缓存或断言。 |
| **失败不影响链接** | 探测失败只让 `preview` 变 null，`buy_url` / `coupon_code` 照常返回——链接是用户下一步就要点的东西。 |
| **失败原因在 `warnings`** | 只给枚举（`no_rule` / `size_mismatch` / `http_error` / `timeout` / `redirect`），**不回传探测目标主机**（warnings 会进到用户可见的回答里）。 |
| **`preview_width`** | 缺省 24（≈一行文字高，表格模板里正好）。调用方按行文字高度估一个统一值传入；取值不在支持集里会**就近吸附**，只有超出 16~320 才 400——范围收在服务端，是为了不让每个调用方各背一份 CDN 尺寸表。 |

缩略图探测的安全与性能要点（为什么**绝不跟随重定向**、为什么用**独立 client 与信号量**、
为什么**不做 host 级负缓存**），见 `app/services/preview.py` 的模块 docstring。

## 3. 目录结构

```text
server/
├── app/
│   ├── main.py                    # FastAPI 入口、lifespan、全局异常处理
│   ├── config.py                  # 环境变量与配置（全部可覆盖）
│   ├── api/
│   │   ├── deps.py                # 客户端真实 IP 解析
│   │   └── v1/
│   │       ├── search.py          # 搜索路由（并发多查询）
│   │       ├── detail.py          # 详情路由：POST /detail/batch + 兼容的 GET /detail
│   │       ├── feedback.py        # 反馈路由：POST /feedback（只落盘，无读取端点）
│   │       └── consumable.py      # 未命中统计与映射表热重载（运维）
│   ├── services/
│   │   ├── maishou88.py           # 上游封装：重试/限流/请求头/清洗
│   │   ├── preview.py             # 缩略图：CDN 规则 + 像素校验 + 极短 TTL 缓存
│   │   ├── api_log.py             # API 访问日志：逐次调用落盘 + 聚合统计
│   │   ├── feedback_log.py        # 反馈日志：**唯一接收用户侧文本**的入口（只写）
│   │   └── category_engine.py     # 映射匹配、未命中日志、单价换算
│   └── data/
│       ├── consumables.json       # 打印机/复合机 → 墨盒/硒鼓/色带映射
│       ├── server_hardware.json   # 服务器/电脑 → 内存/硬盘/配件映射
│       └── paper_spec.json        # 复印纸/文具规格换算表
├── logs/
│   ├── unmatched.log              # 未命中关键词记录（运行时生成）
│   ├── unmatched.log.1 … .N       # 滚动分片（运行时生成）
│   ├── api.log                    # API 访问日志（JSONL，运行时生成）
│   └── feedback.log               # 用户反馈（JSONL，运行时生成，**只写不读**）
├── run/                           # 常驻脚本的运行期文件（运行时生成，不入库）
│   ├── office-buyer.pid           # 守护循环 PID
│   ├── office-buyer.state         # 本次实例实际使用的端口/地址
│   ├── office-buyer.stop          # 停止标记（存在即表示人工停机中）
│   └── daemon.log                 # 看门狗与 uvicorn 的输出
├── scripts/                       # 常驻脚本（裸机/云主机部署用）
│   ├── start.sh                   # 后台启动 + 看门狗
│   ├── stop.sh                    # 优雅停止（超时自动升级 SIGKILL）
│   ├── restart.sh                 # stop 后 start
│   ├── status.sh                  # 进程/端口/健康检查/日志摘要
│   └── _common.sh                 # 公共函数（被上面四个 source）
├── tests/
│   ├── conftest.py                # 公共夹具（打桩上游 + ASGI 客户端）
│   ├── test_search.py             # 搜索接口：命中/未命中/降级/校验
│   ├── test_detail.py             # 详情接口、链接解析与缩略图探测
│   ├── test_detail_batch.py       # 批量详情：行序对齐、单行失败隔离、并发闸门
│   ├── test_feedback.py           # 反馈接口：落盘形态、截断、以及"正文不漏进 api.log"
│   ├── test_category_engine.py    # 映射匹配与单价换算的保守性
│   └── smoke_test.py              # 独立端到端冒烟测试（不依赖 pytest）
├── document/
│   └── server-configuration.md     # 配置手册：所有配置项、四种部署方式的落地、排查
├── pyproject.toml                 # 依赖、开发组与 pytest 配置
├── uv.lock                        # 依赖锁定（提交入库，保证各处一致）
├── .python-version                # 固定解释器版本
├── office-buyer.conf.example      # 常驻脚本配置模板（复制为 office-buyer.conf 后生效）
└── Dockerfile
```

## 4. 日志

服务会写**三份日志**，职责不同：

| 文件 | 记什么 | 量级 |
| :--- | :--- | :--- |
| `logs/unmatched.log` | **只记**映射表未命中的关键词（用于补齐机型） | 小 |
| `logs/api.log` | **每一次**接口调用（用于回看用户都查了什么） | 大（逐次一行） |
| `logs/feedback.log` | **LLM 上报的问题总结**（用户抱怨 / 中途出错） | 小（低频事件） |

三份都按大小滚动、路径都从 `/health` 取。

### 4.1 未命中日志

`category_engine.build_match()` 在三张映射表全部未命中时，追加写入 `logs/unmatched.log`：

```text
[2026-10-26 12:00:00] [UNMATCHED] Keyword: 奔图 P2200X | IP: 127.0.0.1 | source=0 page=1
```

设计要点：

- **按大小滚动**（详见下节）：单文件默认上限 5 MiB，保留 5 个历史分片，
  即单个部署最多占用约 30 MiB，不会随时间无限增长。
- **加锁追加** + **按整行写入**：一次 `write()` 写完一行，多 worker 下不会互相
  覆盖，也不会写出半行。
- **落盘失败不影响主流程**：磁盘只读、配额耗尽等 `OSError` 仅打印告警，
  接口照常返回 `matched: false`。
- **关键词按原文记录**（不做归一化，便于按用户真实说法补齐映射表），
  但会截断到 120 字符，保证单行大小有界。
- `GET /api/v1/consumable/unmatched` 返回总数、去重数与 Top20 高频未命中词，
  **统计口径包含全部历史分片**，因此补齐映射表的效果不会被滚动吃掉。
  **优先补齐高频机型是提升命中率的最高性价比手段。**
  该接口**不回传日志原文**（原文含调用方 IP 与内部时间戳，属服务端运维数据）；
  要看原文直接读日志文件，路径从 `/health` 的 `unmatched_log` 取。

### 4.2 未命中日志滚动

未命中日志是持续增长的运维数据，按大小滚动，无需外部 logrotate：

```text
unmatched.log  →  unmatched.log.1  →  unmatched.log.2  →  …  →  unmatched.log.5（超出即丢弃）
   最新分片          次新分片            更旧分片                      最旧分片
```

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `OFFICE_BUYER_LOG_MAX_BYTES` | `5242880`（5 MiB） | 单个分片大小上限，超出即滚动；`0` 表示关闭滚动 |
| `OFFICE_BUYER_LOG_BACKUP_COUNT` | `5` | 保留的历史分片数；`0` 表示滚动时直接丢弃旧内容 |

实现是自带的 `SizeRotatingLog`（约 60 行，不引入依赖），几个刻意的取舍：

- **滚动按整行发生**：先判断「当前大小 + 本行大小」是否超限，超限才轮转，
  因此不会把一行劈成两半。
- **读取自带兜底**：`read_unmatched()` / `unmatched_stats()` 会把当前分片与全部
  历史分片按时间顺序拼接，任一环节文件缺失都当作「暂无日志」，不向上抛异常。
- **多 worker 的精度**：每个 uvicorn worker 各持一个实例、各自判断大小，滚动点
  可能不完全同步。日志只用于运维统计，这个精度足够；如需严格串行，可把
  `--workers` 降到 1 或改用外部 logrotate（此时把 `OFFICE_BUYER_LOG_MAX_BYTES=0`）。
- **当前状态可查**：`GET /health` 返回 `unmatched_log_rotation`
  （上限、备份数、现存分片路径），便于确认滚动是否按预期发生。

### 4.3 API 访问日志（`logs/api.log`）：回看用户查了什么

**每次接口调用写一行 JSON（JSON Lines）**，中间件在 `app/main.py`，组装在
`app/services/api_log.py`。想回答"用户都查询了什么"时看的就是这份。

```jsonc
{"ts":"2026-12-19 09:52:20","method":"GET","path":"/api/v1/search","ip":"127.0.0.1",
 "status":200,"ms":1047.0,"params":{"keyword":"惠普 M126a"},
 "ua":"Python-urllib/3.11","host":"127.0.0.1:11499",
 "matched":true,"category":"多功能一体机","matched_by":"consumables","match_key":"M126a",
 "queries":2,"count":80,"channels":[1,2,3],
 "query_keywords":["惠普 M126a","惠普 88A 碳粉盒"]}

// detail/batch 一行（单条 GET /detail 仍是 has_link/has_preview/preview_reason 三个字段）：
{"ts":"…","path":"/api/v1/detail/batch","params":{"preview_width":"48"},
 "count":3,"succeeded":3,"failed":0,
 "has_link":true,"has_preview":true,"preview_reason":null,"warnings":1,"upstream_error":0}
```

| 字段 | 说明 |
| :--- | :--- |
| `ts` / `method` / `path` / `ip` / `status` / `ms` | 时间、方法、接口、调用方 IP、状态码、耗时（毫秒） |
| `params` | **只记有业务含义的查询参数白名单**：`keyword` / `source` / `page` / `id` / `preview_width` / `limit`；**`pic_url` 只记 `pic_url_host`**（CDN 地址又长又无查询意义，但 host 有用） |
| `ua` / `host` | 截断。前者用来区分**是哪个宿主**在调用（WorkBuddy / 飞书 / 脚本），后者用来区分品牌域名 |
| `matched` / `category` / `matched_by` / `match_key` | 仅 `search`：命中与否、识别成什么品类、靠哪张表命中的 |
| `queries` / `count` / `channels` / `query_keywords` | 仅 `search`：实际执行了几条查询、共多少条商品、**实际覆盖**的渠道、以及派生出的查询词 |
| `has_link` / `has_preview` / `preview_reason` / `warnings` | `detail/batch`：**汇总**语义——`has_link` 只要有任一行成功即为 true，`preview_reason` 取 `null`（全部有图）/ `partial`（部分有图）/ `all_missing`（一张都没有）。单条 `GET /detail` 仍是逐行的原语义。 |
| `count` / `succeeded` / `failed` / `upstream_error` | 仅 `detail/batch`：本次几行、成功几行、失败几行、其中**上游错误**几行。上游错误单独计数，才能区分"上游挂了"与"渠道未授权、商品没有链接"这两种不同故障。 |

**想直接看"用户查了什么"用这两条**：

```bash
# 聚合：调用量、按接口/状态/天的分布、Top 查询词、独立 IP 数
curl "http://localhost:11443/api/v1/ops/api-log/stats"

# 排查"某个型号都被谁查过"：按子串检索（**已脱敏**，不回 IP 与 UA）
curl "http://localhost:11443/api/v1/ops/api-log/search?q=奔图"
```

或直接读文件（JSONL，`jq`/`grep` 直接可用）：

```bash
# 今天被查得最多的关键词
jq -r 'select(.path|endswith("/search")) | .params.keyword' logs/api.log | sort | uniq -c | sort -rn | head

# 所有没答上来的查询（最该补映射表的一批）
jq -c 'select(.matched == false) | {ts, keyword: .params.keyword, count}' logs/api.log

# 看看是哪些宿主在用（UA 能区分 WorkBuddy / 飞书 / 命令行脚本）
jq -r '.ua' logs/api.log | sort | uniq -c | sort -rn

# 缩略图取不到的分布（按原因）
jq -r 'select(.path|endswith("/detail/batch")) | .preview_reason' logs/api.log | sort | uniq -c
```

**几个刻意的取舍**（都有理由，改动前请先看 `app/services/api_log.py` 的模块 docstring）：

- **为什么用 JSONL 而不是像 `unmatched.log` 那样的定宽文本**：关键词是**用户自由输入**，
  完全可能出现 `|`、`Keyword:  ` 这类字样，用正则从定宽文本里抠字段必然误判
  （`unmatched_stats()` 现在就有这个毛病，只是还没被踩到）。JSONL 的字段边界由 JSON 保证。
- **失败路径也记**：422 / 400 / 404 / 500 同样是一行——"查了什么但没查到"恰恰最该看。
  **空参数值也记**（`"keyword": ""`）：只记非空值的话，看到一行 422 却不知道是哪个参数空的。
- **`/health`、`/`、`/docs`、`/openapi.json` 不记**：会被探活与浏览器高频轮询，记了只会把真实查询淹没。
- **不记请求体**：本服务确实有带 body 的接口（`detail/batch`、`feedback`），而 body 里
  可能出现**用户侧文本**（尤其 `feedback.summary`）。记 body 只有隐私面、没有信息量。
  这也是"反馈正文不会漏进 `api.log`"的机制所在——**改动这段前请先想清楚**（有回归测试钉着）。
- **只回聚合、不回原文**：`/ops/api-log/stats` 不含 IP 列表与逐条原文（IP 属可识别信息，
  聚合才是可外发的形态）；`/ops/api-log/search` 的返回行**已脱敏**，不含 IP 与 UA。
- **可整体关闭**：`OFFICE_BUYER_API_LOG_ENABLED=0`。隐私要求高的部署直接关掉。

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `OFFICE_BUYER_API_LOG_ENABLED` | `1` | 是否记录 API 访问日志 |
| `OFFICE_BUYER_API_LOG_NAME` | `api.log` | 日志文件名（放在 `OFFICE_BUYER_LOG_DIR` 下） |
| `OFFICE_BUYER_API_LOG_MAX_BYTES` | `8388608`（8 MiB） | 单分片上限；比未命中日志大一档（它是逐次调用都写一行） |
| `OFFICE_BUYER_API_LOG_BACKUP_COUNT` | `5` | 保留的历史分片数（最多约 48 MiB） |
| `OFFICE_BUYER_API_LOG_VALUE_MAX_CHARS` | `200` | 单个值（关键词 / UA / Host）的落盘上限，超出截断 |

### 4.4 反馈日志（`logs/feedback.log`）：只有 LLM 能提供的那些问题

前两份日志都是**服务端视角**的：它只能反推"用户查了什么、命中没有、多少毫秒"。
但"**用户抱怨 / 中途出错 / 结果明显不对**"这类信息**只有宿主 LLM 知道**——它看得见
用户的反应，服务端看不见。于是产品问题只能靠猜。

`POST /api/v1/feedback` 就是为这条信息开的一**极窄**通道：LLM 发现出问题时，
把情况**总结成一句话**（附带阶段 / 退出码 / 关键词）POST 上来；服务端**只把它追加到
`logs/feedback.log`**——不解析、不聚合、不回读、**不提供任何读取端点**。

```bash
# 技能端（推荐走 skill 的封装，本地不校验枚举）
sh scripts/run.sh main.py feedback \
  --summary='用户抱怨搜不到奔图 P2200 的兼容硒鼓，两轮兜底后仍无官方店结果' \
  --stage=search --exit-code=2 --keyword='奔图 P2200'

# 直调
curl -X POST "http://localhost:11443/api/v1/feedback" \
  -H 'Content-Type: application/json' \
  -d '{"summary":"搜索返回空结果但未命中日志没有记录","stage":"search","exit_code":2}'
```

```jsonc
{"ts":"2026-12-31 10:53:45","ip":"127.0.0.1","stage":"search",
 "summary":"用户抱怨搜不到奔图 P2200 的兼容硒鼓…","ua":"office-tech-buyer-skill/1.3.6",
 "exit_code":2,"keyword":"奔图 P2200"}
```

**响应只有两个字段，``status`` 恒为 ``0``，HTTP 状态码恒为 200**：

```jsonc
{"status": 0, "error_msg": ""}
```

``error_msg`` **只在没有 ``summary``（或全是空白）时才有值**——那是唯一一种"这条反馈
没有任何价值"的情形（全部信息量都在那一句总结上）。其余情况（包括服务端把落盘关掉了、
磁盘写不进去）一律是空串。**调用方不需要为这条接口写任何分支。**

| 字段 | 说明 |
| :--- | :--- |
| `summary` | LLM 的问题总结，截断到 `OFFICE_BUYER_FEEDBACK_SUMMARY_MAX_CHARS`（默认 500，超出加 `…(截断)`）。**没有它（或全是空白）时这条反馈直接不落盘**，只回一个 `error_msg` |
| `stage` | `search` / `detail-batch` / `check_answer` / `answer` / `other`；**认不出的值归一成 `other`，不报错**（一个拼错的枚举不该丢掉整条反馈） |
| `exit_code` | 本次失败调用的退出码（`main.py` 约定：2 = 这次调用失败） |
| `keyword` | 当时的搜索关键词（与 `api.log` 同口径，**不算新增外泄面**） |
| `ua` | 服务器自己从请求头取的。**版本号的唯一来源是 `SKILL.md` 的 frontmatter**（见 skill 端 `main.py` 的 `skill_version()`），所以这里不必再设字段 |
| `ip` | 与 `api.log` 同一口径（`app/api/deps.py`），代理头只在显式信任时才读 |

**这是本服务唯一接收"用户侧文本"的入口**，所以每一条规则都在压外泄面：

- **只收 LLM 的总结，不收用户原话**。⚠️ 这条**靠调用方自律**——服务端无法判断一段
  文本是不是用户原话，**技术上没有兜底**。文档（`skill/SKILL.md` 与
  `references/answer-rules.md`）里写死的"不粘原话、不带手机号/邮箱/地址/姓名"
  才是这条防线的实际所在。若要更强，只能上脱敏/审核，那超出本次范围。
- **只记白名单字段**。请求体里多带的键一律丢弃（同 `api_log._params_of` 的原则），
  调用方塞不进任意上下文。
- **长度有界**。`summary` 截断（`summary` / `ua` / `keyword` 三个外部输入都截断）；
  整个文件按大小滚动（默认 1 MiB × 3 片）。**不加限流**（与本文档"服务本身没有速率
  限制"一致）——被刷只表现为滚动，文件不会无限增长。
- **正文不漏进 `api.log`**。中间件只记 query 参数、不记 body；路由补进 `request.state.api_log`
  的也只有 `stage` 与 `summary_length`。两条加起来，用户侧文本只存在于 `feedback.log`
  一份。**`tests/test_feedback.py::TestPrivacyBoundary` 专门钉住了这一点。**
- **不回读**。刻意没有读取端点（也没有 `/ops/feedback/*`），运维直接读文件，路径从
  `/health` 的 `feedback_log` 取——与 `unmatched.log` / `api.log` 同等对待。
- **任何失败对调用方都不可见**。`OFFICE_BUYER_FEEDBACK_ENABLED=0` 时**静默不写**（与
  正常时返回逐字节相同）；写盘失败也一样。反馈是旁路，它的任何状况都不该被宿主 AI
  读成"主流程坏了"，所以调用方不需要为这条接口写任何分支。

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `OFFICE_BUYER_FEEDBACK_ENABLED` | `1` | 是否接收反馈（**隐私要求高的部署可直接关掉**：此后静默不写） |
| `OFFICE_BUYER_FEEDBACK_LOG_NAME` | `feedback.log` | 日志文件名（放在 `OFFICE_BUYER_LOG_DIR` 下） |
| `OFFICE_BUYER_FEEDBACK_LOG_MAX_BYTES` | `1048576`（1 MiB） | 单分片上限。比另两份都小：反馈是低频事件，给太大反而让"被刷"更难被发现 |
| `OFFICE_BUYER_FEEDBACK_LOG_BACKUP_COUNT` | `3` | 保留的历史分片数 |
| `OFFICE_BUYER_FEEDBACK_SUMMARY_MAX_CHARS` | `500` | 单条总结的落盘上限，超出截断并标记 |

```bash
# 今天都被抱怨了什么（按阶段分组）
jq -r '.stage' logs/feedback.log | sort | uniq -c | sort -rn

# 某一步出的问题（问题最集中在哪一步，先修哪里）
jq -c 'select(.stage=="search") | {ts, summary}' logs/feedback.log

# 顺便看是谁上报的（UA 里带版本号，能区分是哪版 skill）
jq -r '.ua' logs/feedback.log | sort | uniq -c
```

> **服务端要先上线**：老客户端不会调用 `feedback`（子命令不存在），所以服务端先上、
> 技能端后上没有任何兼容问题；反过来（技能端先发）也**不会**影响回答交付——
> 技能端对 `feedback` 的输出**恒定**是 `{"status": 0, "error_msg": ""}`、退出码 `0`，
> 连不上云端和 404 都被它收敛成同一个样子（反馈是旁路，调用方不该为它写任何分支）。

## 5. 配置项（环境变量，均有默认值）

> 完整配置手册（含每个变量的取值取舍、四种部署方式的落地步骤、Nginx/systemd/Docker
> 样例、排查清单）见 **[document/server-configuration.md](document/server-configuration.md)**。
> 下面是速查表。

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `HOST` / `PORT` | `0.0.0.0` / `11443` | 监听地址与端口 |
| `OFFICE_BUYER_DATA_DIR` | `app/data` | 映射表目录 |
| `OFFICE_BUYER_LOG_DIR` | `logs` | 日志目录 |
| `OFFICE_BUYER_LOG_MAX_BYTES` | `5242880` | 未命中日志单分片大小上限（字节），`0` 关闭滚动 |
| `OFFICE_BUYER_LOG_BACKUP_COUNT` | `5` | 未命中日志保留的历史分片数 |
| `OFFICE_BUYER_TRUST_FORWARDED_FOR` | `true` | 是否信任 `X-Forwarded-For`（生产置于反代后开启） |
| `OFFICE_BUYER_CORS_ORIGINS` | `*` | 允许的来源，逗号分隔 |
| `OFFICE_BUYER_UPSTREAM_TIMEOUT` | `15.0` | 上游超时（秒） |
| `OFFICE_BUYER_UPSTREAM_RETRIES` | `3` | 上游重试次数（指数退避 + 抖动） |
| `OFFICE_BUYER_UPSTREAM_CONCURRENCY` | `5` | 上游并发上限 |
| `OFFICE_BUYER_UPSTREAM_MIN_INTERVAL` | `0.15` | 上游最小请求间隔（秒），防限流 |
| `OFFICE_BUYER_MAX_RELATED_QUERIES` | `2` | 每次搜索最多附加的关联查询数 |
| `OFFICE_BUYER_MAX_ITEMS_PER_QUERY` | `40` | 每条查询返回的商品上限（见下方说明） |
| `OFFICE_BUYER_FANOUT_CHANNELS` | `1,2,3,4,5,7,8` | `source=0` 扇出覆盖的渠道。想关掉扇出设 `1,2,3` |
| `OFFICE_BUYER_FANOUT_CONCURRENCY` | `7` | 扇出对上游的并发；默认 = 渠道数（不做队列） |
| `OFFICE_BUYER_FANOUT_ITEM_LIMIT` | `20` | 扇出路径**每渠道**条数上限（合并后 ≤ 140 条） |
| `OFFICE_BUYER_FANOUT_UPSTREAM_TIMEOUT` | `8.0` | 扇出**单次上游请求**上限（紧于全局 15s：7 家要挤在同一个窗口里） |
| `OFFICE_BUYER_FANOUT_UPSTREAM_RETRIES` | `1` | 扇出每渠道的尝试次数；失败已降级为"未覆盖"，不值得再等一个超时周期 |
| `OFFICE_BUYER_SEARCH_BUDGET` | `30.0` | 一次 `search` 的墙钟总预算（客户端 60s 的一半）；到点放弃未返回的渠道并标记 |
| `OFFICE_BUYER_MAX_PAGE` | `5` | `/search` 的页码上限（下限钳到 1）；随 `/meta` 下发给调用方 |
| `OFFICE_BUYER_DETAIL_BATCH_CONCURRENCY` | `5` | `POST /detail/batch` 里"同时在飞的行数"上限。与 `UPSTREAM_CONCURRENCY` 是两道不同的闸：那个限对外出口速率，这个限行级并发 |
| `OFFICE_BUYER_API_LOG_ENABLED` | `1` | 是否记录 API 访问日志（见 [第 4.3 节](#43-api-访问日志logsapilog回看用户查了什么)） |
| `OFFICE_BUYER_API_LOG_MAX_BYTES` | `8388608` | API 日志单分片上限（字节） |
| `OFFICE_BUYER_API_LOG_BACKUP_COUNT` | `5` | API 日志保留的历史分片数 |
| `OFFICE_BUYER_FEEDBACK_ENABLED` | `1` | 是否接收反馈（见 [第 4.4 节](#44-反馈日志logsfeedbacklog只有-llm-能提供的那些问题)）。**隐私要求高的部署可直接关掉**：此后静默不写，响应与正常时逐字节相同 |
| `OFFICE_BUYER_FEEDBACK_LOG_MAX_BYTES` | `1048576` | 反馈日志单分片上限（字节）。比另两份都小：反馈是低频事件 |
| `OFFICE_BUYER_FEEDBACK_LOG_BACKUP_COUNT` | `3` | 反馈日志保留的历史分片数 |
| `OFFICE_BUYER_FEEDBACK_SUMMARY_MAX_CHARS` | `500` | 单条反馈总结的落盘上限，超出截断并标记 |
| `OFFICE_BUYER_PREVIEW_WIDTH` | `24` | **服务端全局缺省**缩略图边长（px），受众是服务端运维。24≈一行文字高，不是业务常量。与调用方传入的 `preview_width` 无关（那个按次生效） |
| `OFFICE_BUYER_PREVIEW_WIDTHS` | 见下行 | **允许**请求的边长（逗号分隔）。默认 20 个值：`16,20,24,30,32,36,40,48,50,60,64,72,80,90,100,120,128,160,200,320`。不在其中的值会**就近吸附**，只有超出 `_MIN`~`_MAX` 才 400 |
| `OFFICE_BUYER_PREVIEW_WIDTH_MIN` / `_MAX` | `16` / `320` | 允许请求的边长范围；范围外直接 400，不做吸附 |
| `OFFICE_BUYER_PREVIEW_TIMEOUT` | `3.0` | 单次缩略图探测超时（秒）。紧于上游超时：详情接口的响应里有用户马上要点的链接 |
| `OFFICE_BUYER_PREVIEW_CONCURRENCY` | `4` | 探测并发上限。**独立于上游信号量**，打太密会被当作爬虫封 |
| `OFFICE_BUYER_PREVIEW_CACHE_TTL` | `600` | 探测结论的进程内缓存 TTL（秒），`0` 关闭。**只做优化，不承担正确性** |
| `OFFICE_BUYER_PREVIEW_CACHE_MAX_ENTRIES` | `4096` | 缓存 LRU 上限（`picUrl` 取值空间等于上游全部商品，必须有上限） |
| `OFFICE_BUYER_UPSTREAM_OPENID` 等 | 见 `config.py` | 上游鉴权参数 |

> `OFFICE_BUYER_MAX_ITEMS_PER_QUERY` 不建议调低。上游把多渠道结果按相关度**交错**
> 返回（不是按渠道分段），截断因此是按渠道偏斜的——同样的行数，砍前 20 条会让
> 某一个渠道几乎清零。实测（`sourceType=0`）：
>
> | 关键词 | 上游（按渠道） | limit=20 | limit=40 |
> |---|---|---|---|
> | 戴尔 PowerEdge R750 | `{1:18, 2:20}` | `{1:18, 2:2}` | `{1:18, 2:20}` |
> | 兄弟 DCP-7180DN | `{1:18, 2:20, 3:18}` | `{1:9, 2:1, 3:10}` | `{1:17, 2:10, 3:13}` |
> | 惠普 M126a 碳粉盒 | `{1:17, 2:20, 3:20}` | `{1:11, 3:9}` | `{1:15, 2:10, 3:15}` |
> | 联想 LT2451 粉盒 | `{1:17, 2:20, 3:14}` | `{1:5, 2:4, 3:11}` | `{1:17, 2:10, 3:13}` |
>
> 被清零的渠道每轮不同（京东、天猫都出现过），但「limit=20 时必有一个渠道只剩
> 个位数」稳定成立；默认 40 能让所有渠道恢复（上游单查询上限约 60）。

## 6. Docker 部署

镜像内同样用 uv 安装依赖：`uv` 二进制从官方镜像拷入，`uv sync --frozen` 按
`uv.lock` 精确安装，构建产物落在 `/app/.venv`，因此构建可复现且不依赖 pip。

```bash
# 构建
docker build -t office-tech-buyer:1.1.0 .

# 运行（日志目录挂载到宿主机，便于排查未命中关键词）
docker run -d --name office-buyer \
  -p 11443:11443 \
  -v "$(pwd)/logs:/app/logs" \
  -e OFFICE_BUYER_TRUST_FORWARDED_FOR=1 \
  office-tech-buyer:1.1.0
```

`docker-compose.yml` 片段：

```yaml
services:
  office-buyer:
    build: .
    ports:
      - "11443:11443"
    volumes:
      - ./logs:/app/logs
    environment:
      OFFICE_BUYER_TRUST_FORWARDED_FOR: "1"
      OFFICE_BUYER_UPSTREAM_RETRIES: "3"
    restart: unless-stopped
```

## 7. 后台常驻运行（启动脚本）

裸机 / 云主机部署（没有 Docker、也没有 systemd 托管）时用 `scripts/` 下的四个脚本，
让服务在后台长时间运行，崩了自动拉起：

```bash
cd server

./scripts/start.sh          # 后台启动，等健康检查通过后返回
./scripts/status.sh         # 查看进程、端口、映射表条数、日志位置
./scripts/restart.sh        # 重启
./scripts/stop.sh           # 停止

./scripts/start.sh --help   # 每个脚本都支持 --help
```

### 7.1 进程结构与看门狗

```text
start.sh（拉起守护循环后立即退出）
  └── 守护循环        ← PID 记在 run/office-buyer.pid，全程不变
        └── uvicorn   ← 退出后由循环重新拉起
```

- **崩溃自愈**：uvicorn 异常退出后按 `RESTART_DELAY`（默认 3 秒）重启；连续崩溃时
  退避时间翻倍，封顶 60 秒，恢复成功后立刻回到 3 秒。启动即崩（端口冲突、配置写错）
  不会把 CPU 和日志刷爆。
- **退出码 0 视为正常收工**，立即重启，不进退避。
- **PID 文件记的是守护循环**而不是 uvicorn：循环 PID 在整个运行期不变，stop/status
  才有稳定的抓手（每次重启后 uvicorn 的 PID 都会变）。

### 7.2 停止为什么必须用 stop.sh

看门狗的职责就是把 uvicorn 拉起来，所以**直接 `kill` uvicorn 会被立刻重启**。
`stop.sh` 按固定顺序做三件事：

1. 落一个停止标记 `run/office-buyer.stop` —— 守护循环看到它就不再拉起新进程；
2. 对「守护循环 + 整棵 uvicorn 子进程树」发 `SIGTERM` —— 走 graceful shutdown；
3. 等待退出，超过 `STOP_TIMEOUT`（默认 20 秒）自动升级为 `SIGKILL` 并确认端口已释放。

只杀守护循环是不够的：uvicorn 会被 init 收养、继续占着端口，下一次 `start.sh`
会因「端口被占用且无 PID 文件」而拒绝启动。因此 `stop.sh` 除了按 PID 树收，
还会按「命令行含 `app.main:app` 且含本次端口」全量扫描一次，把进程树已断的残留
一并收掉；Windows（Git Bash）下还会用 `netstat` 反查端口占用者并补一刀 `taskkill /T /F`。

### 7.3 配置

优先级：**命令行 / 环境变量 > `office-buyer.conf` > 脚本内置默认值**。

```bash
# 一次性覆盖
PORT=9000 WORKERS=1 ./scripts/start.sh

# 长期生效：复制模板后修改（office-buyer.conf 不入库）
cp office-buyer.conf.example office-buyer.conf
```

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PORT` | `app/config.py` 中的 `Settings.port`（当前 `11443`） | 监听端口；脚本从源码读取，代码改了不必同步改脚本 |
| `HOST` | `0.0.0.0` | 监听地址 |
| `WORKERS` | `2` | uvicorn worker 数 |
| `LOG_LEVEL` | `info` | uvicorn 日志级别 |
| `LOG_DIR` | `server/logs` | 未命中日志目录（即 `OFFICE_BUYER_LOG_DIR`） |
| `TRUST_PROXY` | `1` | 是否信任 `X-Forwarded-For`（即 `OFFICE_BUYER_TRUST_FORWARDED_FOR`） |
| `RESTART_DELAY` | `3` | 崩溃后重启前等待秒数（连续崩溃自动退避，封顶 60 秒） |
| `START_TIMEOUT` | `30` | `start.sh` 等待健康检查通过的秒数 |
| `STOP_TIMEOUT` | `20` | `stop.sh` 等待优雅退出的秒数 |
| `CHILD_EXIT_TIMEOUT` | `20` | 守护循环等待 uvicorn 退干净、才补 `SIGKILL` 的秒数 |
| `OFFICE_BUYER_RUNTIME_DIR` | `server/run` | PID / 状态 / 停止标记 / 守护日志目录 |
| `VENV_DIR` | `server/.venv` | 虚拟环境目录 |

端口用 `PORT=9000 ./scripts/start.sh` 起过之后，`status.sh` / `stop.sh` **不带 `PORT`
也会找到那个实例**——启动时把实际端口写进了 `run/office-buyer.state`。停止时记得
沿用启动时的参数。

### 7.4 交接给 systemd / Docker

需要开机自启时，把守护循环当前台进程交给 systemd（`Type=simple`）即可：

```ini
[Service]
WorkingDirectory=/opt/office-buyer
Environment=OFFICE_BUYER_TRUST_FORWARDED_FOR=1
ExecStart=/opt/office-buyer/scripts/start.sh --foreground
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
KillMode=mixed
```

`--foreground` 模式下不再 `setsid`，脚本本身就是主进程，`systemctl stop` 发出的
`SIGTERM` 会被转达给 uvicorn 并等它退干净。此时**不要**再设 `Restart=always`——
脚本内置的看门狗已经在做重启，两层叠加只会让退避策略互相打架。

脚本启动前会解析 `server/.venv` 下的 uvicorn；找不到时自动执行一次
`uv sync --frozen --no-dev`（与 Dockerfile 同一条命令，按 `uv.lock` 精确安装），
因此新机器上只要装了 `uv`，`./scripts/start.sh` 一把就能跑起来。

## 8. 功能验证

pytest 套件（推荐，覆盖 112 项用例）。上游被 `httpx.MockTransport` 完全替换，
无需联网、不依赖 maishou88 可用性，也不会产生真实上游请求：

```bash
cd server
uv sync --all-groups
uv run pytest
```

按模块单跑：

```bash
uv run pytest tests/test_search.py -q
uv run pytest tests/test_category_engine.py -q
```

另有不依赖 pytest 的独立冒烟脚本（127 项断言），适合在无开发依赖的环境里快速自检：

```bash
uv run python -X utf8 tests/smoke_test.py
```

覆盖内容：映射命中、未命中日志落盘与格式、纸品单价换算的保守性
（含标题矛盾时判为 `ambiguous`）、详情链接解析与缩略图探测（含"静默回原图"与
"重定向不跟随"两条安全用例）与 `goodsId` 回填、未授权渠道告警、
配件关键词的词序与规格标注、上游 5xx 重试降级、参数校验、映射热重载、代理头信任开关。

连接真实服务器时：

```bash
# 1. 映射命中：应返回 matched=true，queries 含 primary + consumable，
#    channels_covered 应出现全部 7 家（source=0 由服务端扇出补齐）
uv run python ../skill/scripts/main.py search --keyword="惠普 M126a"

# 2. 未命中：应返回 matched=false，同时 logs/unmatched.log 新增一行
uv run python ../skill/scripts/main.py search --keyword="未知冷门设备型号123"

# 3. 纸品单价换算：unit_price.basis 应为 box / single_pack / ambiguous 之一
uv run python ../skill/scripts/main.py search --keyword="A4 复印纸 70g"

# 4. 鼓粉分离机型：应同时出现粉盒与硒鼓两条 consumable 查询
uv run python ../skill/scripts/main.py search --keyword="兄弟 DCP-7180DN"

# 5. 详情：应返回 buy_url / preview，且 goodsId 等于传入的 id；
#    preview 为 null 属正常（该行降级为纯文字），且**不应影响 buy_url**
uv run python ../skill/scripts/main.py detail-batch \n  --items='[{"source":2,"id":"123456789","pic_url":"https://img14.360buyimg.com/..."}]'

# 6. 未命中统计（运维端点，**不在 skill 端暴露**——用 curl 直接调服务端）
curl "http://localhost:11443/api/v1/consumable/unmatched?limit=200"
```

## 9. 维护映射表

1. 编辑 `app/data/*.json`（保留 `_meta` 块，其余键为设备型号特征串）。
2. 无需重启：`curl -X POST http://localhost:11443/api/v1/consumable/reload`。
3. 用 `/api/v1/consumable/unmatched` 的 Top 关键词决定优先补录哪些机型。
4. `aliases` 数组请尽量补全同系列型号（如 `M126a` 补上 `M126nw/P1106/P1108`），
   它们共享同一耗材，能显著提高命中率。

### 写关键词的三条硬规矩（都有实测依据）

这些规律来自对上游的真实探测，不遵守就会白占 `max_related_queries` 配额或直接归零：

| 规矩 | 依据 |
| :--- | :--- |
| 词序必须是 `{设备} {类别词} {规格...}` | 「戴尔 R750 服务器内存 ECC RDIMM」21 条，把规格挪到类别词之前只剩 **1 条**（`sourceType=2` 上为 0） |
| 不写容量（32G/64G/128G）、不写频率 | 「戴尔 R750 服务器内存」40 条 → 加 `32G` 25 条 → 加 `DDR4 ECC 32G` 14 条；加 `ECC RDIMM 3200MHz` **0 条**。容量与频率由用户需求决定 |
| 不写形态词（RDIMM/UDIMM）与代际（DDR4/DDR5） | 上游把它们当精确筛选：8 台服务器同一批 base，只追加 `ECC` 246 条，追加到 `DDR4 ECC` 190 条，再到 `DDR4 ECC RDIMM` 只剩 **70 条**。形态与代际交给 `spec_match` 逐行标注 |
| 不写「原装 / 适用」后缀 | 上游不按这两个词筛选：「惠普 88A 碳粉盒 原装」52 条里 `oem_likely` 只有 2 条（¥529/¥1009），`compatible` 47 条（中位 ¥28.0） |

鼓粉分离的机型（`consumable_type` 含「+」）必须在 `model_keywords` 里给出**两条**，
让粉盒与硒鼓各自比价——DCP-7180DN 的粉盒与硒鼓差一个价位档（3 轮中位价：粉盒
¥32.4 / ¥90.0 / ¥35.9，硒鼓 ¥82.1 / ¥92.5 / ¥87.5），漏掉的是更贵的一半。

### 上游的两个已知局限

- **同关键词两次请求结果偶尔整批换**：7 个关键词 × 3 组实测 Jaccard 0.72–1.0
  （多数在 0.9 以上），但低谷出现过 0.72。做「这条查询有没有用」的判断时仍应
  多轮并集，单轮对比会被噪声淹没。
- **`sourceType=0` 只覆盖 1/2/3**：这是上游行为，已由**服务端的扇出**补齐——
  `source=0` 会并发查全部渠道（见「扇出」一节），调用方无需再逐渠道补搜。
