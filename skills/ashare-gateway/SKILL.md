---
name: ashare-gateway
description: 通过羊毛伞 MCP 查询 A 股、可转债与 ETF 数据；字典未命中时先探索上游能力，保存成功取法并复用。
---

# 羊毛伞 MCP

使用已连接的 `ashare-gateway`，Streamable HTTP，默认 `http://127.0.0.1:8765/mcp`，以用户提供的地址为准。Skill 不会自动建立连接；无需索要厂商密钥。

## 调用顺序

1. **跨券或全市场行情先用专用市场工具**：名单用 `query_market_universe`，多券／全市场日线用 `query_market_daily`，区间收益排名用 `query_market_returns`，不要循环旧单券工具。`symbols=None`（省略）才是全市场，空数组无效。`provider="auto"` 的市场查询优先原生全量／批量能力，不沿用旧单券逐券优先级。
2. 单券及其他需求用 `search_metrics` 找常用字段或个人取法。只有含义匹配才复用；相近字段不能替代用户所要的名单、范围或口径。需要时用 `data_catalog(dataset, field)` 定点查定义，不读整本字典。
3. **没有精确匹配时，统一使用多源探针 `explore_field`**：直接传入需求描述、证券（单券 `symbol` / 多券 `symbols` / 省略即全市场）与时间参数。`request` **最多 300 字符**，批量代码必须放 `symbols` 数组，不要写进 `request`。`explore_field` **不重查字典、不早停**，按路由受控并发探查全部可用来源（4 家 MCP + Tushare Pro 目录 + AKShare 本地索引）。若想指定某来源的工具或 SDK 接口，传 `tool_overrides={"tushare": "cb_daily"}`。Wind 日线/OHLC/成交量请走 `get_stock_kline`，不要用 `get_risk_metrics` 或 `get_stock_fundamentals` 取历史价格。`get_risk_metrics` 与 `get_stock_fundamentals` 很贵；不要把一段估值或价格历史拆成多个短窗口，也不要并行重试同一失败窗口。Choice 批量资金流内置受控并发分片（约 240 行预算、最多 40 只/批）、历史单券缓存与异常隔离，金额列统一为元；无日期行为 `row_kind=snapshot`。有资金流但无总市值（如新上市）会标注 `market_cap_status=unpublished_or_unlisted`，不要直接算流入/市值比。
4. **预览 + `describe` + 本地 CSV（防爆 Token）**：大表工具（`explore_field`、`query_market_cross_section`、`query_market_time_series`、`helper_market_symbols`、`query_etf_daily`、资讯检索及三大扩展源）会在返回 JSON **最顶部**给出 `csv_path`、`preview_notice`、`full_row_count`、`full_col_count`，正文仅保留受字节预算约束的少量行列预览。需要做统计计算（全市场回撤/年化/排名/画图）时，**直接用 Python/`pandas.read_csv(csv_path)` 读取本地 CSV**，切勿把预览当全量。上市公司新闻/公告/研报用 `search_news`、`search_announcements`、`search_research_reports`，不要走 `explore_data` 或循环通用自然语言工具；默认响应只有短摘要，正文在 CSV。`fund_research_content` 仅覆盖盈米基金投研资讯，不能替代上市公司公告或券商研报。
5. **批量与频控最佳实践**：
   - 全市场 ETF 一整年日线/复权收益回撤计算：优先用 `query_market_time_series(scope="etf", adjust="hfq", provider="tushare")`（已修复全市场 50 列截断并内置 Tushare 历史日线并发+磁盘缓存）；若首次冷缓存跨度超 6 个月，可按季度/半年分 2~3 段并发拉取再在 pandas 拼接，避免触发客户端 30s 超时。
   - 华泰柏瑞 `fund_return_risk` 内置 3 秒频控，**单批建议 ≤ 50 只、串行或 ≤ 2 并发**；`Sharpe`/`Info` 为日度未年化值（年化约 ×√252），`indexCycle=998`（今年以来）不满一年时 `AnnualReturn` 为 `NaN`，请取 `ReturnSum` 自行年化；`etf-active-list` 仅含主动管理型 ETF，查全市场 ETF 请用 `helper_market_symbols(scope="etf")`。
   - 易方达 `etf_screen_advanced` 单页上限 100 条（支持 `page_num` 翻页及 `sort_field`/`sort_order` 服务端排序）；**拉全市场 ETF 档案/规模/成交额/净流入请直接传 `fetch_all=True`**（网关内部 6 并发翻页，约 2–3 秒返回单个完整 CSV，无需手写翻页循环）。
   - **ETF 分层资金流（超大/大/中/小单）能力速查与提速范式**：
     - **东方财富妙想（Choice）**：支持 ETF 四档委托单净流入（`小单净流入资金`等）与多券并发批量查询（`explore_field(providers=["choice"], tool_overrides={"choice": "mx_fund_finance_data"}, symbols=[...])`，已内置并发分片与历史缓存）。
     - **华泰柏瑞（HTBR）**：`etf_capital_flow` 有逐笔主动买卖小单口径（单券自适应限流 + 历史与内码持久化缓存），适合对筛选出的 **Top N 标的做交叉验证**，勿对全市场 1,700 只逐只循环。
     - **易方达（Efund）**：无分单小单，但可 3 秒拉全市场 1,800 只 ETF 的最新 `fundScale`（规模）、`amount1W`（近一周成交额）、`netInflow1W`（总净流入）。
     - **Wind / iFinD / Tushare**：ETF 仅有总净流入/量价，无分单小单净流入，无需重复探查。
     - **全市场“小单占市值比 Top N”上界剪枝提速**：因数学上 `N日小单净流入 / 市值 ≤ N日总成交额 / 市值`，先用 `etf_screen_advanced(fetch_all=True)` 拿到全市场成交额与规模并按 `成交额/规模` 倒排，从高到低分批查 Choice，当已查到的第 K 名占比高于剩余未查 ETF 的 `总成交额/规模` 上界时即可严格提前终止（通常只需查 200–350 只，比全扫快 5 倍以上）。
   - 盈米 `fund_diagnosis` 的 `riskOpp` 自动评语偶发模板失真，请以结构化业绩/风险数值为准，切勿直接转述评语文案；`getFundBrinsonIndicator` 仅支持默认近一年（`LAST_YEAR`），传 3 年等不支持的周期会返回空串。
5. **由 Agent 汇总口径并决定入库**：收到 `explore_field` 对比包后，横向比较各家来源的列名、单位、数值与口径差异，自行判断或请用户拍板；确认后调用 `save_explored_field(exploration_id, label, sources=[...])`，**一次将一家或多家来源同时写入个人字典**，后续走常规查询自动补齐复用。
6. 回答注明实际来源、日期和单位，保留缺值。查看 `coverage` 与完整结果路径，不把前100行预览、搜索片段或保存成功说成已经取全。市场探索响应不裁100行，但仍须看上游总数与截断证据；基本信息当前档案不能冒充历史时点资料。

可转债与股票、ETF 分开：
- 可转债代码如 `113050.SH`、`123001.SZ`。用 `cb_basic` 搜当前档案，`cb_daily` 搜历史行情与估值，`cb_clauses` 搜条款公告事件。未知指标用 `explore_field(..., scope="convertible_bond")`。
- ETF 代码如 `510300.SH`、`588000.SH`、`159915.SZ`。用 `query_etf_basic` 查档案与跟踪基准（管理人、托管人、管理/托管费率、跟踪指数等），用 `query_etf_daily` 查历史日线（支持前/后复权）、复权因子、单位净值、累计净值与场内份额；多券/全市场截面、时序、代码列表与搜索均支持 `scope="etf"`；未知 ETF 指标直接用 `explore_field(..., scope="etf")`（自动路由至妙想基金接口、iFinD 基金市场、通达信 `JJ` 市场及 Tushare/AKShare ETF 接口）。
- **公募与财富管理扩展源（华泰柏瑞 + 易方达 + 盈米）**：用于六家核心行情源未覆盖的深度 ETF/基金/投顾场景——
  - **易方达**：股票反查 ETF（`etf_search_by_stock`）、多因子 ETF 筛选（`etf_screen_advanced`，金额单位为**元**）、批量 ETF 深度档案与重仓股（`etf_detail_and_holdings`，规模/资金流单位为**万元**）。
  - **华泰柏瑞**：最新/历史 PCF 申赎清单（`etf_pcf_data`）、单只/全市场 ETF 资金流与资金报表（`etf_capital_flow`）、ETF 融资融券（`etf_margin_data`）、基金多周期收益风险与同类排名（`fund_return_risk`）。
  - **盈米（且慢 MCP）**：市场温度计（`market_temperature`）、单只基金诊断与 Brinson/Campisi 归因（`fund_diagnosis`）、基金组合全面诊断/回测/相关性（`portfolio_diagnosis`）、财经资讯/基金经理观点/实时 AI 解读/热点榜（`fund_research_content`）。
  - **通用逃生舱**：`fund_skill_invoke` 可直调三家全部 180+ 接口（`provider="htbr"|"efund"|"yingmi"`，`action="catalog"` 查目录）。
- **投研直答、独立研究口径与核心 MCP 只读逃生舱**：当需要定性/综合研究简报、市场主线叙事、大类资产复盘、跨源自然语言选股，或结构化接口数据不全/跨实体加工兜底时——
  - **`ask_research`**：并发获取 Wind 全域投研简报（`stock_get_company_updates`、`stock_get_industry_research`、`stock_get_market_narratives`、`stock_get_asset_market_performance`、`stock_get_company_earnings_estimate`、`get_financial_data`）、iFinD（`get_stock_summary`、`get_security_sections`、含 `data_source="中国证监会"` 权威信源过滤的 `search_news`、`fetch_edb`）、东方财富妙想与通达信研报摘要。返回按来源标明 `evidence_kind` 的预览，完整未截断正文落盘至 `markdown_path` / `result_path`；引用上游合成简报（`synthesized_brief`）中的关键财务/行情数值做定量结论前，仍应核对结构化数据工具。
  - **`screen_securities`**：把多维自然语言选股/选基/选转债条件并发交给 Wind / 妙想 / iFinD / 通达信，返回各源结果、至少两家共同命中的 `consensus_symbols` 及本地 `csv_path`。
  - **`mcp_native_invoke`**：核心四家 MCP（`wind`/`choice`/`ifind`/`tdx`）只读逃生舱。`action="catalog"` 查目录，`action="search"` 搜索工具与精确参数 schema（Wind 走全域 `vserver_wind_tools` 60+ 工具），`action="invoke"` 直接调用任意只读工具（Wind 全域子工具自动包装为 `market_call_tool`，如 `general_get_document` 读研报正文、`company_traverse_equity` 查股权穿透、`bond_get_convertible_analytics` 查转债股债性）。禁止写操作与宿主 UI 卡片工具。

## 工具

| 工具 | 用途 |
| --- | --- |
| `helper_trade_calendar` | 辅助函数：拉取 A 股交易日历（多源路由，优先 Tushare/AKShare 原生；空结果不视为成功，自动回退指数推导日历；错误带来源名） |
| `helper_market_symbols` | 辅助函数：拉取全市场 A 股／可转债代码列表（返回 `symbols` 数组及明细，支持多源探测与截断标注） |
| `helper_search_securities` | 辅助函数：按名称/简称或代码双向搜索 A 股与可转债（名称搜代码 / 代码搜名称），多源自动路由 |
| `helper_capabilities` | 辅助函数：查看六家数据源在交易日历、全市场代码与搜索证券上的实测能力矩阵与限制 |
| `query_market_cross_section` | 截面数据：指定日期，多券或全市场 × 一个或多个指标；返回 `index=codes, columns=fields` 及能力矩阵 |
| `query_market_time_series` | 时序数据：日期区间（日/周/月频），多券或全市场 × 单个指标；返回 `index=dates, columns=codes` 及能力矩阵 |
| `market_panel_capabilities` | 查看六家数据源在多券/全市场取数上属于一次性全市场、多券批量还是单券轮询 |
| `query_market_universe` | 当前或历史时点的全市场 A 股／转债名单 |
| `query_market_daily` | 显式多代码或全市场日线；默认完整 JSON，`top_n` 仅裁剪响应 |
| `query_market_returns` | 同源区间价格收益及稳定排名；检查 `ranking_complete` 和排除原因 |
| `search_metrics` | 搜常用字段和个人取法；返回 `query_tool` / `query_id` 时按提示复用 |
| `search_capabilities` | 搜上游工具能力，区分已适配、尚未适配和未验证 |
| `explore_field` | 统一多源探针：并发查全六家来源（MCP+SDK），返回预览、`describe` 与本地 `csv_path`。`request` 限 300 字，批量代码用 `symbols`。Wind 日线用 `get_stock_kline`，勿用 `get_risk_metrics`/`get_stock_fundamentals` 取价；这两项很贵，勿把估值或价格历史拆成短窗口或并行重试失败窗口 |
| `save_explored_field` | 基于 `exploration_id` 一次将一家或多家来源入库到个人字典 |
| `sync_sdk_catalog` | 刷新 Tushare 官方 skills 目录与本地 AKShare 函数索引 |
| `query_data` | 按 `query_id` 复用已保存的记录型个人取法，可更换证券和时间 |
| `data_catalog` | 查字段定义、单位、来源与参数 |
| `query_convertible_bond_basic` | 可转债基本信息当前档案 |
| `query_convertible_bond_daily` | 可转债日期区间行情及估值 |
| `query_convertible_bond_clauses` | 可转债条款公告事件，不重建历史状态 |
| `query_etf_basic` | ETF 基本档案与跟踪基准（简称、跟踪指数、管理/托管人、费率、上市/退市日） |
| `query_etf_daily` | ETF 历史日线（支持前/后复权）、复权因子、单位净值、累计净值与场内份额 |
| `etf_search_by_stock` | 公募 Skill（易方达）：按股票代码反查持有该股的 ETF 及持仓权重 |
| `etf_screen_advanced` | 公募 Skill（易方达）：多因子 ETF 筛选器（规模/估值分位/资金流/费率/跟踪误差；金额单位为元） |
| `etf_detail_and_holdings` | 公募 Skill（易方达）：批量 ETF 深度档案（规模/净流入单位为万元）与前十大重仓股 |
| `etf_pcf_data` | 公募 Skill（华泰柏瑞）：ETF 最新含权重申赎清单或历史多日原始 15 列 PCF 清单 |
| `etf_capital_flow` | 公募 Skill（华泰柏瑞）：单只 ETF 分层资金流、资金报表或全市场 ETF 净流入统计 |
| `etf_margin_data` | 公募 Skill（华泰柏瑞）：单只 ETF 融资融券明细（日/周/月/季/年） |
| `fund_return_risk` | 公募 Skill（华泰柏瑞）：基金/ETF 多周期收益风险指标（夏普/卡玛/IR/最大回撤）与同类排名 |
| `market_temperature` | 盈米 MCP（且慢）：全市场与核心指数估值温度计及评级 |
| `fund_diagnosis` | 盈米 MCP（且慢）：基金一站式诊断 + 可选股票 Brinson / 债券 Campisi 收益归因 |
| `portfolio_diagnosis` | 盈米 MCP（且慢）：基金组合资产配置穿透、历史回测、评分与相关性矩阵 |
| `fund_research_content` | 盈米 MCP（且慢）：基金投研资讯、基金经理观点、实时 AI 解读、热点榜与投顾专栏搜索（不能替代上市公司新闻/公告/券商研报） |
| `search_news` | 财经新闻：个股用证券/关键词；市场用 `topic`（A股/可转债/固收+，不必给代码）；短摘要 + 本地 CSV；auto 个股先 AKShare；Choice 研报/附件不当作新闻；预览缩短不等于 truncated |
| `search_announcements` | 上市公司公告与官方披露；正文只在 CSV |
| `search_research_reports` | 券商研报目录（标题/评级/PDF）；个股用证券/关键词；主题用 `topic`（策略/转债/金工）；不含研报全文 |
| `ask_research` | 投研直答/独立口径/缺数兜底：`company_brief`（个股动态综述/一致预期/摘要/研报）、`topic_brief`（行业研究/市场叙事 `market_narratives`/大类资产 `asset_performance`/权威信源新闻 `data_source`）、`fallback_qa`（开放问题直交上游语义计算/检索）；完整正文在 `markdown_path` |
| `screen_securities` | 跨源自然语言选股/选基/选转债（Wind/妙想/iFinD/通达信并发筛选 + `consensus_symbols` 交叉验证 + `csv_path`） |
| `mcp_native_invoke` | 核心四家 MCP（`wind`/`choice`/`ifind`/`tdx`）只读逃生舱（`action='catalog'|'search'|'invoke'`；Wind 自动支持 `vserver_wind_tools` 60+ 全域子工具） |
| `fund_skill_invoke` | 扩展源通用调用入口（华泰柏瑞 67 / 易方达 46 / 盈米 71 接口，`action='catalog'` 查目录） |
| `query_basic_info` | 公司档案、名称历史、行业与板块 |
| `query_daily_prices` | 日期区间内的日线与复权 |
| `query_valuations` | 指定交易日估值，省略日期查最新 |
| `query_financials` | 指定报告期财务 |
| `query_technical_indicators` | 按字典定义的周期、日期和复权查技术指标 |
| `provider_status` | 来源连接状态、本地统计与账户记录 |

近 5 个交易日跌幅最大的转债：

```text
query_market_returns(scope="convertible_bond", end_date="2026-11-20",
  trading_days=5, order="asc", top_n=10)
```

窗口包含结束日在内的 5 个交易日，另取前一交易日收盘价为基准；网关只取基准日和结束日两次全市场收盘价，不取窗口中间行情。股票使用同源前复权，转债使用同源不复权；缺失、停牌无行、失败或混合来源不当作 0，也不进入排名。`ranking_complete=false` 时只能说明是合格输入中的 Top N，不能称为完整全市场排名。

市场日期自动对齐：日期范围的非交易日开始日顺延、结束日提前；单日的非交易日优先取前一交易日。`query_market_returns` 同样顺延开始日、提前结束日。原请求与实际日期见 `window`，回答必须使用实际交易日。

证券代码如 `600519.SH`，日期用 `YYYY-MM-DD`。`provider="auto"` 沿用户偏好，指定来源不换源；参数以工具 schema 为准。实际记录形态和可调用范围以能力搜索、探索返回为准，不把通用入口理解为所有类型均已适配。
