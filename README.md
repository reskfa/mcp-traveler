# 羊毛伞 · A 股、可转债与 ETF 数据网关

> **一个 MCP 接入「6 大核心行情源 + 3 家公募/财富管理扩展源」。** Agent 只需连一个本机端点，就能查 A 股、可转债与 ETF 的量价、复权、估值、财务、技术指标、PCF 申赎清单、资金流、股票反查 ETF、市场温度计与基金组合诊断——Tushare、AKShare、Wind、iFinD、通达信、东方财富妙想，叠加华泰柏瑞、易方达、盈米（且慢），缺字段自动向后补齐，每个值标明来源。

```
┌─────────────┐    ┌────────────────────┐    ┌──────────────────────────┐
│  你的 Agent  │───▶│  羊毛伞 (本机网关)  │───▶│  6 大核心行情源           │
│  本地网页    │    │                    │    │  Tushare / AKShare       │
│  Python/HTTP │    │  统一查询核心       │    │  Wind / iFinD MCP        │
│              │    │  路由 → 补齐 → 标注 │    │  通达信 / 东方财富妙想 MCP │
└─────────────┘    └────────────────────┘    ├──────────────────────────┤
                                             │  3 家公募/财富管理扩展源  │
                                             │  华泰柏瑞 ETF Skill (67)  │
                                             │  易方达 Index-Hub (46)   │
                                             │  盈米 MCP · 且慢 (71)    │
                                             └──────────────────────────┘
```

## ✨ 核心价值

| 能力 | 说明 |
|------|------|
| **统一接口** | 网页、Python、HTTP、MCP 共用一个查询核心，Agent 只接一个端点（共 **43 个 MCP 工具**） |
| **A 股 + 转债 + ETF 全覆盖** | 六家核心源均已支持 A 股、可转债与 ETF 日线、基础档案、全市场截面/时序与 **前/后复权（qfq/hfq）** |
| **公募与投顾扩展源** | 独立接入 **华泰柏瑞（67 接口）**、**易方达（46 接口）**、**盈米（71 工具）**，补齐 PCF、ETF 资金流、股票反查 ETF、温度计、Brinson/Campisi 归因与组合诊断 |
| **逐字段补齐** | 优先来源缺的字段自动从下一家补，已有值不动，每个值标明来源 |
| **574+ 内置字段与多源探针** | 常用字段预置映射；字典未命中时用 `explore_field` 并发探查六家来源并一键入库个人字典 |
| **防爆 Token 机制** | 大表（截面、时序、PCF、全市场名单等）仅返回前 50 行预览 + `describe` 摘要 + 本地 `csv_path` |
| **密钥本机管理** | 所有密钥、配置、官网同步会话、结果全部存在本机，返回与日志自动脱敏 |

## 🚀 60 秒启动

需要 Python 3.11+。

```bash
git clone https://github.com/reskfa/mcp-traveler.git
cd mcp-traveler
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m gateway
```

> Windows 将 `python3` → `python`，`.venv/bin/python` → `.venv\Scripts\python.exe`。

打开 http://127.0.0.1:8765 → 在"数据源"页填写你有的密钥 → 完成。

MCP 端点：`http://127.0.0.1:8765/mcp`。端口冲突加 `--port 8766`。

## 🔌 接入 Agent

在支持 Streamable HTTP 的 MCP 客户端中加一行：

```json
{
  "mcpServers": {
    "ashare-gateway": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

然后直接对 Agent 说：

> 用 ashare-gateway 查贵州茅台 2025-11-03 到 2025-11-05 的不复权日线，再查 2024 年年报营业收入和归母净利润，注明来源。

**配套 Skill**：将 `skills/ashare-gateway/` 复制到客户端的 skills 目录，Agent 就知道怎么搜索、探索、保存和复用字段。详见 [SKILL.md](skills/ashare-gateway/SKILL.md)。

## 🛠 三分钟试用

1. **查日线**：默认 `600519.SH`，查 `2025-11-03` ~ `2025-11-05`，看看 Tushare 返回。
2. **切来源**：换 Wind / AKShare / 通达信，对比数据和来源标注。
3. **查财务**：报告期 `2024-12-31`，选营收和归母净利润。
4. **调路由**：上下箭头排序来源优先级并保存，下次"自动"查询生效。
5. **补齐效果**：选"自动"，第一来源缺的字段会从后续来源补入，每个值下方显示来源。

## 📡 MCP 工具速查

**单券查询（A 股 / 可转债 / ETF）**

| 工具 | 用途 |
|------|------|
| `query_daily_prices` | A 股历史日线（支持 `none/qfq/hfq`） |
| `query_valuations` | 估值与每日指标 |
| `query_financials` | 基础财务 |
| `query_technical_indicators` | 技术指标 |
| `query_basic_info` | 公司与证券档案 |
| `query_convertible_bond_basic` / `_daily` / `_clauses` | 可转债档案与条款原文、历史日线估值、条款公告事件 |
| `query_etf_basic` / `query_etf_daily` | ETF 档案与跟踪基准、历史日线/复权因子/净值/场内份额（六家来源均支持前/后复权） |
| `data_catalog` / `search_metrics` | 查字典定义、按中文名或代码搜索字段 |

**公募与财富管理扩展源（华泰柏瑞 + 易方达 + 盈米）**

> 独立于六家核心行情源，专供 PCF 申赎清单、ETF 资金流/两融、股票反查 ETF、多因子选基、市场温度计、基金归因与组合诊断。详细能力对比与错位价值见 [ETF 与扩展源全景梳理](docs/etf-skills-overview.html)。

| 工具 | 来源 | 用途 |
|------|------|------|
| `etf_search_by_stock` | 易方达 | 按 1~多只股票代码反查持有该股的 ETF 及持仓权重 |
| `etf_screen_advanced` | 易方达 | 服务端多因子 ETF 筛选（规模/PE·PB分位/资金流入/费率/跟踪误差/股息率） |
| `etf_detail_and_holdings` | 易方达 | 批量 ETF 深度档案（最多 20 只）与前十大重仓股（最多 10 只） |
| `etf_pcf_data` | 华泰柏瑞 | ETF 最新含权重申赎清单（`etf-pr-components`）或历史多日原始 15 列 PCF（`etf-pcf-data`） |
| `etf_capital_flow` | 华泰柏瑞 | 全市场 ETF 分类净流入统计 / 单只 ETF 分层资金流 / 单只 ETF 资金报表 |
| `etf_margin_data` | 华泰柏瑞 | 单只 ETF 融资融券明细（日/周/月/季/年） |
| `fund_return_risk` | 华泰柏瑞 | 基金/ETF 多周期风险收益指标（夏普/卡玛/IR/最大回撤）与全市场同类排名 |
| `market_temperature` | 盈米（且慢） | 全市场与核心指数估值温度计（低估/正常/高估评级） |
| `fund_diagnosis` | 盈米（且慢） | 单只基金/ETF 一站式诊断 + 可选股票 Brinson / 债券 Campisi 收益归因 |
| `portfolio_diagnosis` | 盈米（且慢） | 基金组合资产配置穿透、历史回测、相关性矩阵与三维评分 |
| `fund_research_content` | 盈米（且慢） | 基金投研资讯、基金经理行业观点、实时 AI 解读、市场热点榜、投顾专栏（不能替代上市公司新闻/公告/券商研报） |
| `fund_skill_invoke` | 三家通用 | 直调三家全部 **184 个原生接口**（`action="catalog"` 查看完整清单） |

**新闻、公告与研究报告**（独立于日线/探索工具；默认短摘要 + 本地 CSV，不含正文全文）

| 工具 | 用途 |
|------|------|
| `search_news` | 财经新闻：个股用 `symbol`/`keyword`；市场总量用 `topic`（`A股`/`可转债`/`固收+`，不必给股票代码）。auto 个股先 AKShare；主题走通达信/盈米/Choice。过滤研报/附件/网页收录。预览缩短不等于不完整 |
| `search_announcements` | 上市公司公告与官方披露；auto 路由 Choice 公告检索 → 通达信 `wenda_notice_query` → AKShare 个股公告 |
| `search_research_reports` | 券商研究报告目录（标题/评级/PDF 链接）；个股用 `symbol`/`keyword`；主题用 `topic`（`策略`/`转债`/`金工`，以及稳定的 `固收+`）。auto 个股先 AKShare；主题过滤个股点评后合并通达信与 Choice |

返回约定：`status` 为 `success` / `partial` / `empty` / `unavailable` / `error`，可区分「没有结果」与「源不可用」。预览只含标题、时间（`published_at`）、证券、来源、链接和短摘要；正文只在 CSV。`truncated`/`incomplete` 只表示来源或 `limit` 截断；预览少展示几行时用 `preview_omitted`/`preview_notice`，CSV 仍含本次全部行，不把预览缩短标成不完整。Tushare 专属新闻/公告/研报接口不调用；Wind/iFinD `get_stock_events` 是结构化公司行动，不是公告正文。HTTP：`POST /api/info/news|announcements|research`。

**投研直答、跨源选股与核心 MCP 只读逃生舱**（独立研究口径 / 结构化数据不全时的语义兜底，与严格定量取数层隔离）

| 工具 | 用途 |
|------|------|
| `ask_research` | 并发汇总上游 MCP 的合成投研简报、市场主线叙事（`market_narratives`）、大类资产复盘（`asset_performance`）、机构一致预期、权威信源新闻（如 iFinD `data_source="中国证监会"`）或跨实体语义计算（`fallback_qa`）；每个来源显式标注 `evidence_kind`，完整未截断正文落盘至 `markdown_path` / `result_path` |
| `screen_securities` | 把多维自然语言选股/选基/选转债条件并发交给 Wind（`stock_screener`/`fund_screener`）、东方财富妙想（`mx_stocks_screener`）、iFinD（`search_securities`/`search_funds`）与通达信（`tdx_screener`），输出各源清单、多源共同命中的 `consensus_symbols` 与完整本地 `csv_path` |
| `mcp_native_invoke` | 四家核心 MCP（`wind`/`choice`/`ifind`/`tdx`）只读逃生舱，对标 `fund_skill_invoke`：支持 `action="catalog"\|"search"\|"invoke"`；Wind 已接入全域 `vserver_wind_tools`（60+ 工具，如研报正文 `general_get_document`、股权穿透 `company_traverse_equity`、可转债分析 `bond_get_convertible_analytics`），网关自动包装 `market_call_tool` 并拦截写操作与 TDX UI 卡片噪声 |

HTTP：`POST /api/research/ask`、`POST /api/research/screen`、`POST /api/research/native`。

**基础辅助函数**（独立于单券查询的公共基础能力，多源自动路由，不锁定 Tushare）

| 工具 | 用途 |
|---|---|
| `helper_trade_calendar` | 拉取 A 股交易日历（优先 Tushare / AKShare 原生，自动回退 Wind / 通达信 / 东方财富妙想 / iFinD 上证指数历史交易日） |
| `helper_market_symbols` | 拉取全市场 A 股（`stock`）、可转债（`convertible_bond`）或 ETF（`etf`）代码列表与简称、上市／退市日期（覆盖六家来源，截断明确标注） |
| `helper_search_securities` | 双向搜索 A 股、可转债与 ETF：输入名称/简称搜代码，或输入代码反查名称与类型（`scope="all|stock|convertible_bond|etf"`） |
| `helper_capabilities` | 查看辅助函数在六家数据源上的实测能力矩阵与边界 |

HTTP：`GET /api/helpers/capabilities`、`POST /api/helpers/trade-calendar`、`POST /api/helpers/market-symbols`、`POST /api/helpers/search-securities`。网页端也在主导航提供独立的「辅助函数」工作台。

**跨券与全市场**（优先用截面 / 时序面板工具，不要让 Agent 循环单券接口）

| 工具 | 用途 |
|---|---|
| `query_market_cross_section` | **截面数据**：指定日期、多券或全市场 × 一个或多个指标（`index=codes, columns=fields`），附六家能力矩阵；默认多券路由 `tushare > choice > ifind > tdx > wind > akshare` |
| `query_market_time_series` | **时序数据**：日期区间（`daily/weekly/monthly`）、多券或全市场 × 单个指标（`index=dates, columns=codes`），附六家能力矩阵 |
| `market_panel_capabilities` | 查看六家数据源在多券/全市场取数上的实测能力矩阵（全市场 / 多券批量 / 单券轮询） |
| `query_market_universe` | A 股/可转债名单（含历史退市） |
| `query_market_daily` | 多券或全市场日线（长表格式） |
| `query_market_returns` | 区间收益排名（如"近 5 日跌幅最大转债"） |

省略 `symbols` 才是全市场，空数组会被拒绝。三个市场工具默认返回完整 JSON；`top_n` 只在完整取数、计算和排序后裁剪响应，完整结果仍保存在本地。`provider="auto"` 对市场查询优先原生全量／批量能力，不让旧单券路由触发数百次逐券请求。非交易日开始日自动顺延、结束日自动提前，单日优先取前一交易日；原请求与实际日期都见 `window`。近 5 日排名使用 `trading_days=5`、`order="asc"`，只提取基准日和结束日两次收盘价，不提取中间行情。缺端点价格、停牌无行或混合来源不当作 0；`coverage.ranking_complete=false` 时只能称为合格输入中的 Top N。

**探索与扩展**

| 工具 | 用途 |
|---|---|
| `explore_field` | **统一多源探针（推荐）**：不重查字典、不早停，并发探查全部六家来源（MCP + Tushare/AKShare SDK 目录）并返回横向对比包 |
| `save_explored_field` | 基于 `exploration_id` 一次将一家或多家确认通过的来源入库到个人字典 |
| `sync_sdk_catalog` | 同步 Tushare 官方 skills 接口目录与本地 AKShare 函数索引 |
| `explore_metric` / `save_metric` / `explore_data` / `query_data` | 旧版探索工具（过渡兼容保留） |
| `search_capabilities` | 搜索供应商工具目录 |

## 🐍 Python / HTTP

```python
import asyncio
from gateway.core import Query, query

result = asyncio.run(query(Query(
    dataset="daily_prices", symbol="600519.SH",
    start_date="2025-11-03", end_date="2025-11-05",
    fields=["close", "volume"], provider="auto"
)))
print(result["data"])
```

HTTP：`POST /api/query`（单券）、`POST /api/market/universe|daily|returns`（跨券）、`POST /api/info/news|announcements|research`（新闻/公告/研报）、`POST /api/research/ask|screen|native`（投研直答/选股筛选/只读逃生舱）。日期 `YYYY-MM-DD`，代码带 `.SH/.SZ/.BJ`。

---

## 📚 详细文档

以下内容适合需要深入了解的用户，日常使用看上面就够了。

<details>
<summary><strong>来源能力与限制</strong></summary>

| 来源 | 已验证 | 限制 |
| --- | --- | --- |
| Tushare | 日线、9 项基础财务；探索期验证历史估值 | 复权采用当前完整因子历史的首／末日基准；财务不是历史时点数据库 |
| AKShare | 东财失败后新浪备用日线、新浪财务及扣非／ROE | 东财可能拒绝连接；百度 PE/PB 为探索接口，市值单位未确认，暂留空 |
| Wind | 固定参数日线、历史估值、基础财务 | 自然语言财务可能以亿元显示；扣非单独调用，PE 标题有时省略 TTM，结果会提示 |
| iFinD | 历史 PE/PB、市值、基础财务 | ROE 使用加权公布值，可能不同于其他来源的平均净资产口径 |
| 通达信 | 固定参数历史日线、三大报表、历史估值 | ROE、K 线换手率暂缺；自动查询可由其他来源补齐 |
| 东方财富妙想 | 自然语言数据浏览器：日线、估值、财务、基本信息、可转债简称 | 返回为指标×日期转置表；技术指标与公告事件未预置，保留 explore_data / explore_metric |

日期、字段、单位尽量统一，但不承诺所有来源同口径。部分字段留空并标明；无法确认日期的历史请求不会用最新快照替代。复权价格不跨源拼接。

</details>

<details>
<summary><strong>逐字段补齐机制</strong></summary>

自动路由遇到缺项时，只向后续来源请求缺失字段，按证券及相同日期／报告期补齐，已有数值保持不变。结果中的 `field_sources` 与 `data` 逐行对应，网页在每个数值下显示来源；原始返回保留各来源及请求。最新估值补齐时锁定首个结果的交易日。复权价格不跨来源拼接。首个正常空结果仍直接返回；补齐过程中遇到空结果、错误或超时，会继续往后，全部来源用完后仍保留已有结果。指定来源时不补齐。默认每个来源最多尝试一次；AKShare 日线内部在东财失败后可改用独立的新浪上游，结果会标明。

</details>

<details>
<summary><strong>配置、账户和数据</strong></summary>

- `.env`：真实密钥。`config.json`：来源开关、地址、鉴权、超时及路由。两者只保存在本机，已忽略于 Git。
- `market`：跨券批量、并发、请求间隔、总时限、最大代码数和证券×交易日上限；旧配置自动使用默认值，无需迁移。
- `local/results/`：原始结果和完整标准表；每次查询独立保存，无自动清理。
- `local/account_status.json`：连接状态、本地查询次数、官网同步或手动记录的账户积分/额度。次数是网关查询次数，一次查询可能调用多个上游工具，不能代表扣费次数。
- **官方额度同步**：数据源管理页支持 Tushare 积分直刷，以及 Wind / iFinD / 通达信 / 东方财富妙想通过本机受限官网会话（Copy as cURL 导入或登录绑定）自动同步真实余额/剩余次数与套餐明细；也支持手动记录。
- **公募与财富管理扩展源密钥**：在 `.env` 或数据源页底部扩展源卡片中按需填写 `HTBR_API_KEY`（华泰柏瑞）、`EFUND_API_KEY`（易方达）、`YINGMI_API_KEY`（盈米）。
- 服务仅监听本机，检查 Host、来源和连接地址；配置读取不返回完整密钥。不要将服务直接暴露到公网。

官方入口：[Wind](https://market.windalice.com/)、[iFinD](https://mcp.51ifind.com/)、[通达信](https://vip.tdx.com.cn/)、[东方财富妙想](https://choice.eastmoney.com/mcp/case)、[Tushare](https://tushare.pro/)、[华泰柏瑞](https://esa.huatai-pb.com/)、[易方达](https://www.etf.com.cn/)、[盈米 AI 开放平台](https://ai.yingmi.com/)。

</details>

<details>
<summary><strong>项目级数据字典</strong></summary>

[总字典表](docs/data-dictionary.md) 列出全部 574 个内置分类字段（量价 7、估值与每日指标 17、财务 169、技术指标 381）在六家来源的取法、返回列、单位转换及缺项。

内置字典是 `gateway/data/dictionary.json`，人读的 Markdown 由它生成；个人扩展保存在 `local/user_dictionary.json`。运行时合并两者，取数执行器、数据目录和字段解析共用合并后的字典。

- `datasets.*.fields`：统一字段含义、单位、别名及每家来源的绑定。
- `recipes`：SDK 方法或 MCP 工具、参数模板、分页、备用接口及问句模板。
- `gateway/dictionary.py`：校验字典并按请求字段生成调用计划。
- `gateway/acquisition.py`：执行计划、标准化数据、合并同一来源的多个接口返回。
- `gateway/providers.py`：凭证、MCP 传输与 SDK 初始化，不再维护业务字段列表。

字段绑定指定 `recipe`、`columns`、可选 `multiplier`、`prompt` 等。一个接口的多个字段合并调用；独立接口分别调用。缺少取法的字段不发出猜测请求。新增已有接口的字段通常只需编辑字典；接入新的返回结构或协议仍需扩展执行器。

字典修改会在下一次查询或搜索时加载，无需重启。修改内置字典后同步文档：

```bash
python scripts/render_dictionary.py
python scripts/render_dictionary.py --check
```

完整机器字典：`GET /api/dictionary`。单字段查询示例：`GET /api/dictionary?dataset=financials&field=net_profit_excl`；MCP 使用 `data_catalog(dataset="financials", field="net_profit_excl")`。

</details>

<details>
<summary><strong>Tushare 字段扩展</strong></summary>

估值与每日指标覆盖 [daily_basic](https://tushare.pro/document/2?doc_id=32) 的全部 17 个业务字段，包括股息率、股本和非默认返回的涨跌停状态。财务覆盖 [fina_indicator](https://tushare.pro/document/2?doc_id=79) 的全部 163 个业务字段，保留原有报表字段后共 169 项。逐项对应见 [覆盖清单](docs/tushare-coverage.json)。

默认仍查询原有常用字段（量价 7、估值 4、财务 9）；API / MCP 传入 `fields=["*"]` 可查询该类别全部字段，或指定如 `fields=["dt_eps", "q_netprofit_yoy"]`。网页可按中文名称或代码搜索，再选择字段。其他来源的对应关系与留空原因见[跨来源核对记录](docs/cross-source-review.md)。

</details>

<details>
<summary><strong>厂商技术指标</strong></summary>

类别 `technical_indicators` 共 **381 个字段**：原有 300 个历史字段，加 iFinD 28 个独立原生日线字段和 Wind 32 个历史字段、21 个独立最新快照字段。原有历史字段包括通达信 29 个指标族、74 个分量；Tushare 技术面因子专业版 78 个输出分量／固定周期项、226 个复权字段。

| 来源 | 已支持范围 | 参数与复权 |
| --- | --- | --- |
| iFinD | 28 个已验证分量，使用独立 `ifind_*` 字段 | 不复权日线；按 profile 调参 |
| Wind | 23 类、32 个 `wind_history_*` 历史字段，以及 21 个 `wind_*_native` 快照字段 | 历史 MA/RSI 周期可调，布林线26日/带宽2 |
| 通达信 | KDJ、MACD、RSI、BOLL、MA 等 29 族 | 按各 profile 调参；日线原生口径 |
| Tushare 专业版 | ASI、ATR、BBI、BIAS、BOLL、BRAR、CCI、CR 等 30 类，含不复权/前复权/后复权 | 来源预计算固定参数 |

查询示例：

```text
query_technical_indicators(symbol="600519.SH", start_date="2026-11-10", end_date="2026-11-13",
  fields=["wind_history_macd_dif", "wind_history_macd_dea"], provider="wind")
query_technical_indicators(symbol="600519.SH", start_date="2026-11-12", end_date="2026-11-13",
  fields=["macd_dif", "macd_dea", "macd_macd"], provider="tdx",
  parameters={"short":12,"long":26,"mid":9})
```

Tushare 全部 226 个源字段及逐项映射见[技术目录边界](docs/technical-inventory.md)和[覆盖清单](docs/tushare-technical-coverage.json)。Wind/iFinD/AKShare 见[其他来源技术指标](docs/technical-other-sources.md)。

</details>

<details>
<summary><strong>搜索、探索与个人字典</strong></summary>

网页进入"取数与指标"，可在"手动试查"和"指标字典"之间切换。按中文名、字段 ID 或别名搜索，已有指标直接"选到试查"。

Agent 探索成功后展示数值、单位、实际来源和尝试记录；取法明确时默认保存，也可通过 `save_metric` 手动保存并自定义英文 ID。之后通过普通查询这个 ID，执行已保存的取法，不再重新探索。

MCP 工具：
- `search_metrics(query, dataset?, limit=10)`：搜索匹配的指标。
- `explore_metric(name, dataset, symbol, ...)`：未知指标按路由尝试。
- `save_metric(exploration_id, field?)`：将成功候选写入个人字典。

HTTP 对应 `GET /api/metrics/search?q=净息差`、`POST /api/explore`、`POST /api/explorations/{id}/save`、`DELETE /api/metrics/{dataset}/{field}`。

**探索边界**：只探索 A 股数值指标；默认最多尝试两个已配置来源。可保存候选必须匹配证券、实际日期和指标名称。保存的是可复用的字段绑定，不是当次答案。个人字典 `local/user_dictionary.json` 被 Git 忽略，更新代码不覆盖。

</details>

<details>
<summary><strong>股票基本信息</strong></summary>

56 个字典字段，分为公司与证券档案、证券名称历史、行业归属、板块与标签四组。网页选择"股票基本信息"，或使用 MCP `query_basic_info(symbol="300308.SZ", fields=["company_name", "ownership_type", "name_history", "ths_concepts"])`。详见 [基本信息字段、取法与验证](docs/basic-info.md)。

</details>

<details>
<summary><strong>可转债</strong></summary>

可转债沿用"搜索字典 → 探索 → 保存 → 复用"流程，独立于股票接口。用 `search_metrics(dataset="cb_basic" / "cb_daily" / "cb_clauses")` 查定义，再调用 `query_convertible_bond_basic`、`query_convertible_bond_daily` 或 `query_convertible_bond_clauses`。

三来源已实测：AKShare 当前档案、历史 OHLC 与估值；iFinD 当前档案及历史债券指标；TDX 固定历史日K与简称。详见[逐来源能力与证据](docs/convertible-bonds-expansion.md)。

</details>

<details>
<summary><strong>通用数据探索（explore_data / query_data）</strong></summary>

字典未命中时，先在网关内探索，不直接转外部搜索。

- `search_capabilities(query, provider="auto", query_scope="security", market_hint?, market_kind?)`：匹配缓存的供应商工具目录。
- `explore_data(request, symbol?, ...)`：在网关内尝试取数，成功后保存可复用取法。全市场探索省略 `symbol`，传 `query_scope="market"`、`market_hint="equity|convertible_bond"`、`market_kind="universe|daily"`；名单历史时点用 `end_date`。
- `query_data(query_id, symbol?, ...)`：复用已保存取法；旧单券取法仍传代码，市场取法省略代码并可换日期。

市场探索只接受 `universe` 和 `daily`，逐行验证真实证券代码、市场类型、实际日期和所请求字段，按 `(symbol,date)` 检查重复与冲突。响应不裁 100 行，但只有上游总数一致且无节选证据时才标记本次完整；保存取法不等于已经取全，保存内容不含代码清单。

</details>

## 验证

```bash
.venv/bin/python -m pytest -q
```

离线测试覆盖逐字段补齐、已有值及零值保留、日期对齐、换源、配置持久化、密钥遮罩、本机访问限制等。真实接口测试会消耗厂商额度，不包含在默认测试中。

## 许可证

代码使用 [MIT License](LICENSE)。各数据源的账户、数据使用及再分发权限仍由相应厂商条款决定。本项目与上述数据厂商无隶属关系。

---

**这是可试用的早期 MVP。** 欢迎提交 [Issue](https://github.com/reskfa/mcp-traveler/issues)，附上来源、查询参数和脱敏后的报错；不要上传密钥或账户信息。
