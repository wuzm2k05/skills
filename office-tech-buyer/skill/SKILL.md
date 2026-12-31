---
name: office-tech-buyer
display_name: "办公设备易采买"
display_name_en: "Office Tech Buyer"
description: "专为企业行政、IT运维与办公采购打造的全品类智能化比价工具。支持电脑整机、服务器、打印机、人体工学椅等办公设备全网底价查询，支持【原装 vs 兼容耗材】精准匹配与复印纸/纸品单价换算。"
description_zh: "【办公采买不踩坑】支持电脑/服务器/打印机/复印纸/办公椅等办公设备全网比价，智能匹配耗材型号并区分原装与第三方兼容"
description_en: "Cross-platform price comparison for office hardware and consumables, with OEM-vs-compatible matching and paper unit-price conversion"
version: 1.3.6
author: 玖结点信息技术有限公司
icon: "_icon.png"
trigger:
  - "办公设备易采买"
  - "办公设备比价"
  - "办公设备采购"
  - "电脑采购比价"
  - "服务器比价"
  - "打印机比价"
  - "电脑比价"
  - "复印纸比价"
  - "办公耗材查价"
metadata:
  icon: "./_icon.png"
  openclaw:
    emoji: "🖨️"
    icon: "_icon.png"
    # 零安装依赖：不声明 requires.bins。scripts/ 下两个脚本是纯标准库 Python（约 3.8+），
    # 用 WorkBuddy 自带的解释器跑即可——入口脚本 scripts/run.sh（Windows 用 run.bat）
    # 会自己找到它，所以既不需要 uv，也不需要用户装 Python。详见 run.sh 顶部说明。
    env:
      - name: OFFICE_BUYER_SERVER_URL
        description: "云端比价服务地址，默认 https://api.ninenode.com/api/office-buyer（本机自测填 http://localhost:11443）"
        required: false
---

# 办公设备易采买

用于全网办公设备（电脑整机、服务器、打印机、显示器、人体工学椅）与办公耗材（墨盒/硒鼓、复印纸/文具、扩展配件）等办公设备和耗材的比价查询。

```yaml
# 渠道参数
# ℹ️ source=0（"全部"）
#    覆盖范围一律以响应里的 channels_covered 为准；
#    queries[].uncovered_channels 列出**本次没覆盖**的渠道。
source:
  0: 全部
  1: 淘宝/天猫
  2: 京东
  3: 拼多多
  4: 苏宁
  5: 唯品会
  7: 抖音
  8: 快手
```

## 命令说明

> **怎么启动脚本**：下面全部命令都用 `sh scripts/run.sh <脚本> …`。
> - Windows 宿主（cmd/PowerShell）：用 `scripts\run.bat <脚本> …`
>   ⚠️ **Windows 下含空格的参数必须用双引号**：`--keyword="惠普 M126a"`。
>   cmd 只认双引号（单引号不是引号），写成 `--keyword='惠普 M126a'` 会被拆成两个参数，
>   报 `unrecognized arguments: M126a`。POSIX shell 上单双引号都可以（下面示例用单引号）。
> - 参数原样透传；解释器找不到时退出码 **127**（并打印排查步骤）。
> - 想看它到底挑了哪个解释器：`sh -x scripts/run.sh …` 或直接读 `scripts/run.sh` 的探测顺序。

### 搜索设备或耗材

```shell
# 主设备/整机
sh scripts/run.sh main.py search --source=0 --keyword='惠普 M126a'
sh scripts/run.sh main.py search --source=0 --keyword='戴尔 PowerEdge R750'
sh scripts/run.sh main.py search --source=0 --keyword='联想 ThinkCentre M730q 台式机'
sh scripts/run.sh main.py search --source=0 --keyword='A4 复印纸 70g'

# 配套耗材：品牌 + 产品名 + 耗材类别词（两轮兜底，详见下节）
sh scripts/run.sh main.py search --source=0 --keyword='小米 台式净饮机 滤芯'

# 指定渠道与页码
sh scripts/run.sh main.py search --source=2 --keyword='奔图 P2200' --page=2
```

**退出码**：`0` 成功；`1` 没指定子命令；`2` 这次调用失败——包括**参数不合法**（`--source`
只接受 `0/1/2/3/4/5/7/8`，`--page` 只接受正整数，非法值在本地就被拒，不会发请求）、
服务端 4xx、上游异常、连不上云端。**看到退出码 2 就不要把输出当比价结果渲染**，先把
报错原因原样告诉用户并修正参数。如果这次失败确实是**用户在使用中遇到的问题**（用户抱怨、
结果明显不对、反复失败），按下面「反馈问题」上报一次。

### 查询购买详情（**一次回答只调这一次**）

```shell
sh scripts/run.sh main.py detail-batch --preview-width=48 \
  --items='[{"source":1,"id":"NB0b...","pic_url":"https://img.alicdn.com/..."},
            {"source":2,"id":"ELTq...","pic_url":"https://img14.360buyimg.com/..."}]'
```

**必须把所有要写进表格的行一次性传进来**，不要逐行调用——每调一次工具你就要停下推理
一轮，逐行调用会把一次问答拖到分钟级。单批上限 **20 行**；超过就自己分 2 次调用
（分 2 批仍然远比逐行快）。

- `--items` 每项三个字段，全部来自该行的 `search` 结果：

  | 字段 | 取值 |
  | :--- | :--- |
  | `source` | 该行 `items[].source` |
  | `id` | 该行 `items[].goodsId` |
  | `pic_url` | 该行 `items[].picUrl`，**原样传入、务必传** |

- `pic_url` 故意**不是必填**：漏传只应让那一行没有图片，绝不能连购买链接一起失败。
  它是**不可信输入**，云端会过白名单与校验，不合格一律降级为纯文字；客户端不需要也
  不应该自己处理这个 URL。
- **尺寸用 `--preview-width` 声明**（见下方「尺寸怎么填」），整批统一。

**返回结构**：顶层 `count` / `succeeded` / `failed` / `preview_width`，商品在
`results[]` 里——**顺序与请求完全对应**（按下标回填你的表格行即可）：

```jsonc
{"status":"OK","preview_width":48,"count":2,"succeeded":2,"failed":0,
 "results":[{"status":"OK","goodsId":"NB0b...","source":1,"platform":"淘宝/天猫",
             "warnings":[],"data":{"buy_url":"...","coupon_code":"...",
             "preview":{"url":"...","width":48}, ...}},
            {"status":"UPSTREAM_ERROR","data":null,"warnings":["..."], ...}]}
```

**单行失败不影响其余行**：那一行 `status` 为 `UPSTREAM_ERROR`（或 `INTERNAL_ERROR`）、
`data` 为 `null`，整批仍是成功返回。该行按"无链接、无图"如实告知用户，其余行照常渲染。

解析注意：`data.buy_url`（购买链接）、`data.coupon_code`（淘口令）与 `data.preview`
（缩略图）是核心字段。必须读取完整输出，严禁用 `tail` 或管道截断，否则可能导致链接遗失。

`data.goodsId` 是**回填的调用参数**（上游自己返回的 id 常与请求值不同，不要用它去二次查询）。

`data.invoice` / `data.warranty` 与顶层 `invoice_data_available: false` 在当前数据源下没有任何意义，绝对不要使用。

`data.pic_url` **不下发**——原图地址只是"构造缩略图地址"的原料，这件事由服务端完成
（`data.preview`），所以原图地址不再外传，也就没有"退回原图"这个选项了。

### 查询配套耗材（品牌 + 产品名 + 耗材类别词，**不带型号**）

查某台设备的耗材，**不需要先查映射表**：先把设备型号搜一遍读出**品牌与产品名**，
再用「品牌 + 产品名 + 一个耗材类别词」搜：

```shell
# 第 1 轮：用型号做基线，从标题读出「品牌 = 小米、产品名 = 台式净饮机」
sh scripts/run.sh main.py search --source=0 --keyword='MRH152'

# 第 2 轮：换成品牌 + 产品名 + 类别词 —— 官方店在这里
sh scripts/run.sh main.py search --source=0 --keyword='小米 台式净饮机 滤芯'
sh scripts/run.sh main.py search --source=0 --keyword='惠普 多功能一体机 墨盒'
sh scripts/run.sh main.py search --source=0 --keyword='戴尔 服务器 硬盘托架'
```

- **为什么第二轮不带型号**：**家电/数码品类的官方标题不写型号代码**——小米官方写
  「米家小米台式净饮机复合滤芯PPC1」，标题里没有 `MRH152`。所以拿型号当筛选条件的
  每一轮都召不到官方款。实测「小米 台式净饮机 滤芯」官方/自营 12 条，
  把型号加回去的「小米 台式净饮机 滤芯 MRH152」降到 **0 条**。
  （打印机品类标题常写机型「适用 惠普 2720 墨盒」，所以第 1 轮带型号仍有意义——
  它的作用是**读出品牌与产品名**，不是筛选。）
- **别用裸品牌**：`小米 滤芯` 会召回空气净化器滤芯、加湿器滤芯。产品名（`台式净饮机`）
  才是收敛的关键。
- **词序：`{品牌} {产品名} {类别词} {规格}`**。规格排在类别词**之后**——实测
  「戴尔 服务器 内存 ECC RDIMM」有 21 条，把规格挪到类别词前面的
  「戴尔 服务器 ECC RDIMM 内存」只剩 **1 条**。
- **规格只用来看，不用来筛**：不要自行往关键词里加 `RDIMM`/`UDIMM`（上游会当精确
  筛选：8 台服务器同一批 base 从 246 条掉到 70 条）或容量/频率（`32G` 一加 40 条变
  25 条）。规格是否对口看每行的 `items[].attributes.spec_match`。
- **型号以搜索结果为准**：结果里的 `items[].attributes.supply_type`（`原装` /
  `第三方兼容`）与 `items[].attributes.model_code`（型号）就是这台机器实际在售的规格。
  **不要凭设备型号自行推测耗材型号，更不要拿推测出的型号去下单。**
- 已经知道原装型号时（机身标签 / 说明书）也可以直接用它搜：`--keyword='CC388A 碳粉盒'`。
  **不要加「原装」或「适用」后缀**：上游对这两个词不做筛选，加了只是白占一次查询。
  供应类型改看返回的 `items[].attributes.supply_type`。

两轮兜底的完整走法（含"第一轮怎么读品牌"、"两轮都搜不到官方款时怎么如实收口"），见
`references/answer-rules.md` 第 1 节。

### 商品缩略图（随 detail-batch 返回，无需本地处理）

缩略图**不是**客户端的事：`detail-batch` 每行返回的 `data.preview` 就是**已经逐条校验过**的
缩略图地址（`{"url": ..., "width": N}`），直接写进表格即可：

```
| ![商品名](preview.url) | [查看详情](buy_url) | … |
```

`data.preview` 为 `null` 时，**该行不放图片、降级为纯文字**（`warnings` 会说明原因
枚举）。`data.preview` 是 **best-effort** 字段，同一 `goodsId` 两次调用可能不同（它
依赖一次可能超时或被 CDN 拦掉的外部探测），不要缓存、不要断言。

#### 尺寸怎么填（`--preview-width`）

**一句话：按行文字高度估一个统一值，传给每一行；估不出就不传（服务端给 24）。**

锚点现成：**24px ≈ 一行文字高**。取**最高的那一行**——图不会超过任何一行的文字高度。

| 将要写进表格的行，最多占几行文字 | `--preview-width` |
| :--- | :--- |
| 估不出来 / 最多 1 行 | **不传**（服务端给 24） |
| 最多 2 行 | 48 |
| 最多 3 行 | 64 ~ 72 |

**三条硬规矩**：① **先定尺寸，再发那一次 `detail-batch`**（尺寸是它的入参，定完就没法改）；
② **全表统一**（一行 24、一行 64 看起来就是坏的）；③ **上限 100**。

**完整判据与理由见 `references/answer-rules.md` 第 2.0 节**——包括为什么必须全表统一
（表格行高 = 该行各单元格高度的最大值）、为什么取最高行、以及尺寸表为什么从云端查。

> ⚠️ 两条别踩：**不要在本地维护"支持哪些尺寸"的名单**（各 CDN 接受度不同，
> 用 `sh scripts/run.sh main.py meta` 查云端）；**渲染时读 `data.preview.width`（实际值），
> 不要读你请求的那个值**（吸附时不一致，如请求 96 实际 100）。

### 交付前自检（强制）

回答渲染完成后，**必须**先把原文喂给自检脚本再交给用户。只要脚本退出码非 0，
说明购买链接没写进表格，必须按它给出的 `instruction` 重新生成，不得直接输出：

```shell
sh scripts/run.sh check_answer.py --file /tmp/answer.md   # 回答已落盘（推荐）
cat /tmp/answer.md | sh scripts/run.sh check_answer.py    # 从标准输入
```

退出码 `0` 通过，`1` 有必须修正项，`2` 输入有问题。产物为 JSON：`violations`
逐条给出违规行号与原因，`instruction` 是给宿主 AI 的重写指令。

### 反馈问题（用户抱怨或出错时才调用）

**只在真的出问题时调用一次**：用户抱怨结果不对、多次搜不到、脚本报错（退出码 2）、
自检反复不改过、或者任何需要优化的地方，**正常回答不要调用它**。

```shell
sh scripts/run.sh main.py feedback \
  --summary='用户抱怨搜不到奔图 P2200 的兼容硒鼓，两轮兜底后仍无官方店结果' \
  --stage=search --exit-code=2 --keyword='奔图 P2200'
```

- **`--summary` 必填，是你自己的总结**，一句话说清「用户遇到了什么、卡在哪一步」。
  ⚠️ **严禁粘贴用户原话、聊天内容**，也**严禁**包含手机号 / 邮箱 / 地址 / 姓名等
  任何可识别个人的信息——写你自己的概括。
- `--stage` / `--exit-code` / `--keyword` 都可选，只用来给运维对齐上下文。`--stage`
  写错**不会丢反馈**（云端归一成 `other`），所以别为了凑对枚举值反复试。
- **它的输出只有两个字段，`status` 恒为 `0`**：

  ```jsonc
  {"status": 0, "error_msg": ""}
  ```

  `error_msg` **只在你漏了 `--summary`（或写成空白）时才有值**，别的情况一律是空串。
  不要重试、不要告知用户、**绝不要因此改变回答**。
- ⚠️ **上面那条"看到退出码 2 就修正参数"的通用规则不适用于这条命令**：它恒定退 0，
  唯一会退 2 的是**命令行本身写错**（例如漏了 `--summary` 这个参数名）。
- **不要每轮都发**，也**不要在回答里提到它**；

## 输出交付规则

回答前先 Read `references/answer-rules.md`，按规范格式进行 Markdown 渲染。核心要求：

- **先看 `matched` 字段**：为 `false` 时执行「宿主 AI 智能匹配兜底」——**两轮搜索**：
  第一轮用设备型号做基线、从标题读出「品牌 + 产品名」，第二轮用「品牌 + 产品名 + 耗材
  类别词」再搜（见 `references/answer-rules.md` 第 1 节），再合并展示。
  **第二轮起绝不带型号代码**；不要凭设备型号推测耗材型号。
- **数据强绑定**：1 行表格 = 1 条原始记录，严禁跨记录拼凑价格、规格与链接。
- **必须将购买链接放在表格中**：链接的写法只占两个汉字宽度，不会撑坏表格——“表格太宽/链接太长”不构成省略该列的理由。严禁将链接放在表格外或回答末尾。
- **【购买链接】紧随【预览】列，不得放在最后一列**：列序固定为
  `预览 | 购买链接 | 平台 | 店铺类型 | 价格 | 核心特征/备注`。
  表格一宽，最后一列最先被截在可视区外，用户就点不到链接了；把最长的备注列放最后。
- **缩略图来自 `detail-batch`，不在本地构造**：`data.preview` 是已校验过的
  地址（`{"url": ..., "width": N}`），直接写 `![商品名](url)`；为 `null` 时
  **该行降级为纯文字**，**不许退回原图**。
  详见 `references/answer-rules.md` 第 2.0 节。
- **规格澄清逻辑**：如果响应中包含 `clarify_questions`，必须先以友好方式向用户询问这些问题，然后再根据用户选择进行二次比价。
- **区分供应类型**：原装与第三方兼容耗材必须分栏或分行展示，不得混价比较。
- **纸品按单价横比**：复印纸/文具类必须折算到「¥/包」「¥/卷」「¥/支」再比较总价。
- **必附数据来源声明**。
- **交付前跑自检**：`sh scripts/run.sh check_answer.py`，退出码非 0 必须重新生成（见上）。
- **真出问题时上报一次**（用户抱怨 / 脚本报错 / 结果明显不对）：`main.py feedback`
  ——**只写你自己的总结，不粘用户原话**，且**不影响**回答交付（见上）。

## 关于脚本

本技能提供的脚本**不会发起任何网络请求**：`scripts/main.py` 只是把请求转发到云端
服务，`scripts/check_answer.py` 是纯本地的格式自检器，只读取你传给它的回答文本
（`--text` / stdin）或你指定的文件（`--file`）。

商品缩略图也不再需要本地处理——它随 `detail-batch` 的 `data.preview` 返回（见上）。
