import csv
import io
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import FastAPI,Request,HTTPException,Query as QueryParam
from pydantic import BaseModel
from fastapi.responses import FileResponse,JSONResponse,Response
from fastapi.staticfiles import StaticFiles
from mcp.server.fastmcp import FastMCP
from . import accounts,config,core,efund,fund_skills,htbr,info,research,yingmi
from .catalog import catalog,dictionary_view
from .dictionary import search_metrics as find_metrics,delete_user_metric
from .exploration import ExplorationRequest,explore,save_exploration
from .explorer import ExploreFieldRequest,SaveExploredFieldRequest,explore_field as run_explore_field,save_explored_field as run_save_explored_field
from .generic_data import ExploreDataRequest,DataQueryRequest,search_capabilities as find_capabilities,explore_data as explore_generic,query_data as query_generic
from .helpers import TradeCalendarRequest,MarketSymbolsRequest,SearchSecuritiesRequest,query_trade_calendar as run_trade_calendar,query_market_symbols as run_market_symbols,search_securities as run_search_securities,get_helper_capabilities
from .market import MarketUniverseRequest,MarketDailyRequest,MarketReturnsRequest,query_market_universe as market_universe,query_market_daily as market_daily,query_market_returns as market_returns
from .panel import CrossSectionRequest,TimeSeriesRequest,query_market_cross_section as market_cross_section,query_market_time_series as market_time_series,get_panel_capabilities
from .sdk_catalog import load_akshare_catalog,sync_tushare_skills_catalog

mcp=FastMCP('羊毛伞',stateless_http=True,json_response=True)
@mcp.tool()
async def query_basic_info(symbol:str,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询股票基本信息：公司档案、证券名称历史、行业归属、板块标签。文本/日期/记录列表按字典返回；不同分类体系分开。无历史时点参数，缺失字段为null，每个字段携带来源。fields=['*']查询全部。"""
    return await core.query(core.Query(dataset='basic_info',symbol=symbol,fields=fields,provider=provider))

@mcp.tool()
async def query_convertible_bond_basic(symbol:str,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询可转债当前档案及合同原文：赎回call_clause、回售put_clause、下修reset_clause。不接受日期，原文不等于公告事件。先 search_metrics(dataset='cb_basic')。"""
    return await core.query(core.Query(dataset='cb_basic',symbol=symbol,fields=fields,provider=provider))

@mcp.tool()
async def query_convertible_bond_daily(symbol:str,start_date:str,end_date:str,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询可转债历史日线与估值。先 search_metrics(dataset='cb_daily')；证券如113050.SH，不走股票接口。"""
    return await core.query(core.Query(dataset='cb_daily',symbol=symbol,start_date=start_date,end_date=end_date,fields=fields,provider=provider))

@mcp.tool()
async def query_convertible_bond_clauses(symbol:str,start_date:str|None=None,end_date:str|None=None,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询可转债历史公告事件（赎回等）。日期指公告日期，不重建历史时点状态；缺失不推定为未触发。合同条款原文请用 query_convertible_bond_basic 的 call_clause/put_clause/reset_clause。未接入来源返回 status=unsupported；真实上游错误仍报告失败。"""
    return await core.query(core.Query(dataset='cb_clauses',symbol=symbol,start_date=start_date,end_date=end_date,fields=fields,provider=provider))

@mcp.tool()
async def query_etf_basic(symbol:str,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询 ETF 当前档案与跟踪基准（简称、全称、跟踪指数、管理人、托管人、管理/托管费率、上市/退市日期、分类等）。不接受日期或复权参数；代码如 510300.SH、159915.SZ。fields=['*'] 查询全部。"""
    return await core.query(core.Query(dataset='etf_basic',symbol=symbol,fields=fields,provider=provider))

@mcp.tool()
async def query_etf_daily(symbol:str,start_date:str,end_date:str,fields:list[str]|None=None,provider:str='auto',adjust:str='none')->dict:
    """查询 ETF 历史日线、复权因子、单位净值、累计净值与场内份额。支持 adjust=none/qfq/hfq；成交量统一为手，成交额统一为元，份额统一为万份。代码如 510300.SH、159915.SZ。"""
    return await core.query(core.Query(dataset='etf_daily',symbol=symbol,start_date=start_date,end_date=end_date,fields=fields,provider=provider,adjust=adjust))

@mcp.tool()
async def etf_search_by_stock(stock_codes:list[str],page_num:int=1,page_size:int=20,sort_by:str|None=None,sort_order:str|None=None)->dict:
    """公募 ETF Skill（易方达 Index-Hub v3）：按 1~多只股票代码反查持有该股的 ETF 及持仓权重占比。支持 6 位代码或带 .SH/.SZ 后缀（如 ['600519']）。"""
    return await efund.search_etf_by_stock(stock_codes=stock_codes,page_num=page_num,page_size=page_size,sort_by=sort_by,sort_order=sort_order)

@mcp.tool()
async def etf_screen_advanced(filters:dict|None=None,page_num:int=1,page_size:int=20,sort_field:str|None=None,sort_order:str|None=None,keyword:str|None=None,fund_codes:list[str]|None=None,fetch_all:bool=False)->dict:
    """公募 ETF Skill（易方达 Index-Hub v3）：服务端多因子 ETF 筛选与排序器（支持 sort_field 如 fundScale/netInflow1W/amount1W/PETtm/dividendYield、sort_order=asc/desc、page_num 翻页；传 fetch_all=True 自动并发拉取全市场全部页并落单个本地 CSV，约 2-3 秒）。注意本接口规模/资金流单位为【元】，单页上限 100 条。"""
    return await efund.search_etf_advanced(filters=filters,page_num=page_num,page_size=page_size,sort_field=sort_field,sort_order=sort_order,keyword=keyword,fund_codes=fund_codes,fetch_all=fetch_all)

@mcp.tool()
async def etf_detail_and_holdings(fund_codes:list[str],include_holdings:bool=True)->dict:
    """公募 ETF Skill（易方达 Index-Hub v3）：批量查询 ETF 深度档案（最多 20 只：规模[万元]、近5日净流入[万元]、跟踪误差、超额收益、夏普、最大回撤、联接基金）及前十大重仓股（最多 10 只）。"""
    return await fund_skills.run_etf_detail_and_holdings(fund_skills.EtfDetailHoldingsRequest(fund_codes=fund_codes,include_holdings=include_holdings))

@mcp.tool()
async def etf_pcf_data(symbol:str,start_date:str|None=None,end_date:str|None=None,mode:str='latest',secu_code:str|list[str]|None=None,cash_substitute_sign:int|list[int]|None=None)->dict:
    """公募 ETF Skill（华泰柏瑞聚源）：查询 ETF 申购赎回清单（PCF）。mode='latest' 查最新一期含收盘价与市值占比（etf-pr-components）；传日期区间或 mode='history' 查历史多日原始 15 列 PCF 明细（etf-pcf-data）。"""
    return await htbr.query_etf_pcf(symbol=symbol,start_date=start_date,end_date=end_date,mode=mode,secu_code=secu_code,cash_substitute_sign=cash_substitute_sign)

@mcp.tool()
async def etf_capital_flow(symbol:str|None=None,start_date:str|None=None,end_date:str|None=None,index_cycle:int=1,unit:int=3,report:bool=False)->dict:
    """公募 ETF Skill（华泰柏瑞聚源）：查询 ETF 资金流。省略 symbol 查全市场 ETF 净流入统计（etf-capital-flow-stats）；传 symbol 且 report=False 查单只 ETF 分层资金流；传 symbol 且 report=True 查资金报表（规模/份额/净申赎/近3/5/20/60日融资净买入）。unit: 1=元..3=万元..6=亿元。"""
    return await htbr.query_etf_capital_flow(symbol=symbol,start_date=start_date,end_date=end_date,index_cycle=index_cycle,unit=unit,report=report)

@mcp.tool()
async def etf_margin_data(symbol:str,start_date:str|None=None,end_date:str|None=None,index_cycle:int=1,unit:int=3)->dict:
    """公募 ETF Skill（华泰柏瑞聚源）：查询单只 ETF 融资融券明细（自动解析内码）。index_cycle: 1=日（默认）/2=周/3=月/4=季/5=年；unit: 1=元..3=万元..6=亿元。"""
    return await htbr.query_etf_margin(symbol=symbol,start_date=start_date,end_date=end_date,index_cycle=index_cycle,unit=unit)

@mcp.tool()
async def fund_return_risk(symbols:list[str],indices:list[str]|None=None,index_cycle:list[int]|None=None,start_date:str|None=None,end_date:str|None=None)->dict:
    """公募 ETF Skill（华泰柏瑞聚源）：查询基金/ETF 多周期收益与风险指标及同类排名（ReturnSum/MaxDD/Sharpe/Calmar/IR/AnnualReturn/AnnualVol）。单批建议 ≤50 只、勿高并发（内置 3s 频控）；indexCycle=998（今年以来）时 AnnualReturn 为空，请用 ReturnSum 自行年化。"""
    return await htbr.query_fund_return_risk(symbols=symbols,indices=indices,index_cycle=index_cycle,start_date=start_date,end_date=end_date)

@mcp.tool()
async def market_temperature(date:str|None=None)->dict:
    """盈米基金 MCP（且慢）：查询全市场与主要指数温度计（估值水温与 L=低估/M=正常/H=高估 评级）。date 为 YYYY-MM-DD，省略默认最近交易日。"""
    return await yingmi.query_market_temperature(date=date)

@mcp.tool()
async def fund_diagnosis(symbol:str,include_attribution:bool=False,attribution_type:str='brinson',time_period:str='LAST_YEAR')->dict:
    """盈米基金 MCP（且慢）：单只基金/ETF 一站式诊断（风险评价、估值、盈利概率、行业分布、资产配置）；include_attribution=True 可附带股票 Brinson 或债券 Campisi 收益归因。"""
    return await yingmi.diagnose_fund(symbol=symbol,include_attribution=include_attribution,attribution_type=attribution_type,time_period=time_period)

@mcp.tool()
async def portfolio_diagnosis(holdings:list[dict],include_correlation:bool=False)->dict:
    """盈米基金 MCP（且慢）：基金组合全面诊断（资产配置穿透、历史回测、风险分散度与三维评分；holdings 每项含 fundCode/symbol 与 amount 持仓金额）；include_correlation=True 附带相关性矩阵。"""
    return await yingmi.diagnose_portfolio(holdings=holdings,include_correlation=include_correlation)

@mcp.tool()
async def fund_research_content(keyword:str|None=None,kind:str='news',start_date:str|None=None,end_date:str|None=None,page:int=1,page_size:int=10)->dict:
    """盈米基金 MCP（且慢）：投研内容搜索。kind 可选 news（财经资讯）、viewpoint（基金经理行业观点）、ai_analysis（实时 AI 资讯解读）、hot_topic（市场热点榜）、advisor（投顾专栏观点）。上市公司新闻/公告/研报请用 search_news、search_announcements、search_research_reports。"""
    return await yingmi.search_research_content(keyword=keyword,kind=kind,start_date=start_date,end_date=end_date,page=page,page_size=page_size)

@mcp.tool()
async def search_news(symbol:str|None=None,keyword:str|None=None,topic:str|None=None,start_date:str|None=None,end_date:str|None=None,provider:str='auto',limit:int=20)->dict:
    """检索财经新闻。个股用 symbol（如 600519.SH）或 keyword。市场总量用 topic，不必给股票代码：A股/a_share、可转债/convertible、固收+/fixed_income_plus。市场主题按沪指/两市/转债指数等判断，不要求标题出现完整查询词，个股公告/SEO/附件仍丢弃。默认短摘要+本地 CSV，不含正文全文。auto 个股先 AKShare；主题则通达信/盈米/Choice 合并。Tushare 专属新闻接口不调用。"""
    return await info.search_news(symbol=symbol,keyword=keyword,topic=topic,start_date=start_date,end_date=end_date,provider=provider,limit=limit)

@mcp.tool()
async def search_announcements(symbol:str|None=None,keyword:str|None=None,start_date:str|None=None,end_date:str|None=None,provider:str='auto',limit:int=20)->dict:
    """检索上市公司公告与官方披露。可按证券代码或关键词。默认短摘要+本地 CSV，公告正文只在 CSV。auto 路由 Choice 公告检索 → 通达信 wenda_notice_query → AKShare 个股公告。Wind/iFinD 公司行动事件不是公告正文；Tushare 专属公告接口不调用。源不可用与空结果可区分。"""
    return await info.search_announcements(symbol=symbol,keyword=keyword,start_date=start_date,end_date=end_date,provider=provider,limit=limit)

@mcp.tool()
async def search_research_reports(symbol:str|None=None,keyword:str|None=None,topic:str|None=None,start_date:str|None=None,end_date:str|None=None,provider:str='auto',limit:int=20)->dict:
    """检索券商研究报告。个股用 symbol 或 keyword。主题用 topic，不必给股票代码：策略/strategy、转债/convertible、金工/quant，以及来源稳定的 固收+/fixed_income_plus。主题路径过滤个股点评，返回报告标题/机构/日期/评级或链接。默认短摘要+本地 CSV，不含研报全文。auto 个股先 AKShare；主题则通达信与 Choice 按主题合并。盈米基金观点不能替代券商研报。"""
    return await info.search_research_reports(symbol=symbol,keyword=keyword,topic=topic,start_date=start_date,end_date=end_date,provider=provider,limit=limit)

@mcp.tool()
async def ask_research(question:str|None=None,mode:str='auto',symbol:str|None=None,topic:str|None=None,providers:list[str]|None=None,modules:list[str]|None=None,start_date:str|None=None,end_date:str|None=None,data_source:str|None=None,per_provider_timeout:int=30)->dict:
    """投研直答与独立研究口径（可作结构化数据不全时的兜底）：并发调取上游 MCP 的合成投研简报、市场叙事、大类资产复盘、机构一致预期、权威信源新闻（如 iFinD data_source='中国证监会'）或语义计算引擎。mode 可选 auto、company_brief（个股动态综述/一致预期/财报摘要/研报，modules 可传 all）、topic_brief（行业研究/市场叙事 market_narratives/大类资产 asset_performance）、fallback_qa（把开放问题直接交给上游语义计算或检索）。返回按来源标注 evidence_kind 的预览，完整未截断正文落盘至 markdown_path 与 result_path。"""
    return await research.ask_research(question=question,mode=mode,symbol=symbol,topic=topic,providers=providers,modules=modules,start_date=start_date,end_date=end_date,data_source=data_source,per_provider_timeout=per_provider_timeout)

@mcp.tool()
async def screen_securities(query:str,scope:str='stock',providers:list[str]|None=None,limit:int=30,per_provider_timeout:int=25)->dict:
    """跨源自然语言选股/选基/选转债：把多维自然语言筛选条件并发交给 Wind（stock_screener/fund_screener）、东方财富妙想（mx_stocks_screener）、iFinD（search_securities/search_funds）与通达信（tdx_screener），返回各源候选清单、至少两家共同命中的 consensus_symbols，以及完整本地 csv_path 与 result_path。scope 可选 stock/fund/etf/convertible_bond/index/hk_stock/us_stock。"""
    return await research.screen_securities(query=query,scope=scope,providers=providers,limit=limit,per_provider_timeout=per_provider_timeout)

@mcp.tool()
async def mcp_native_invoke(provider:str,action:str='invoke',tool_name:str|None=None,arguments:dict|None=None,query:str|None=None,top_k:int=8,timeout:int=35)->dict:
    """四家核心 MCP（wind/choice/ifind/tdx）只读逃生舱（对标 fund_skill_invoke）。action='catalog' 查只读工具目录；action='search' 搜索工具与参数（Wind 走全域 vserver_wind_tools 动态检索 60+ 工具）；action='invoke' 直接调用指定只读工具（Wind 全域子工具自动包装为 market_call_tool，例如 general_get_document 读研报正文、company_traverse_equity 查股权穿透、bond_get_convertible_analytics 查转债股债性）。禁止写操作与宿主 UI 卡片工具，自动脱敏并剥离 TDX 尾部卡片噪声。"""
    return await research.mcp_native_invoke(provider=provider,action=action,tool_name=tool_name,arguments=arguments,query=query,top_k=top_k,timeout=timeout)

@mcp.tool()
async def fund_skill_invoke(provider:str,action:str='invoke',api_id:str|None=None,path:str|None=None,tool_name:str|None=None,method:str='GET',params:dict|None=None,query:dict|None=None,body:dict|None=None)->dict:
    """公募/财富管理扩展源通用调用入口（华泰柏瑞 htbr 67 接口 / 易方达 efund 46 接口 / 盈米 yingmi 71 工具）。传 action='catalog' 可查看对应来源全部接口清单；调华泰柏瑞传 api_id+params，调易方达传 method+path+query/body，调盈米传 tool_name+params。"""
    return await fund_skills.run_fund_skill_invoke(fund_skills.FundSkillInvokeRequest(provider=provider,action=action,api_id=api_id,path=path,tool_name=tool_name,method=method,params=params,query=query,body=body))

@mcp.tool()
def data_catalog(dataset:str|None=None,field:str|None=None)->dict:
    """查看数据目录。传 dataset 和可选 field 可查询字段取法、来源映射、单位转换与接口参数。"""
    return dictionary_view(dataset,field) if dataset else catalog()
@mcp.tool()
async def query_daily_prices(symbol:str,start_date:str,end_date:str,fields:list[str]|None=None,provider:str='auto',adjust:str='none')->dict:
    """查询 A 股或中证指数历史日线。日期 YYYY-MM-DD。股票/ETF 代码如 600519.SH；中证指数须保留 .CSI（如 000922.CSI、932000.CSI），不要改写成 SH/SZ。大结果返回预览和本地路径。"""
    return await core.query(core.Query(dataset='daily_prices',symbol=symbol,start_date=start_date,end_date=end_date,fields=fields,provider=provider,adjust=adjust))

@mcp.tool()
async def helper_trade_calendar(start_date:str,end_date:str,exchange:str='SSE',provider:str='auto')->dict:
    """辅助函数：拉取 A 股交易日历（返回有序交易日列表 dates 及明细）。支持多源自动路由（优先 Tushare/AKShare 原生交易日历，空结果不视为成功并继续回退 Wind/通达信/东方财富妙想/iFinD 上证指数历史交易日），不锁定 Tushare。失败时错误会带来源名。日期格式 YYYY-MM-DD。"""
    return await run_trade_calendar(TradeCalendarRequest(start_date=start_date,end_date=end_date,exchange=exchange,provider=provider))

@mcp.tool()
async def helper_market_symbols(scope:str,as_of_date:str|None=None,include_delisted:bool=False,provider:str='auto')->dict:
    """辅助函数：拉取全市场 A 股(stock)、可转债(convertible_bond)或 ETF(etf)代码清单（返回扁平 symbols 数组及含简称、交易所、上市/退市日期的 data 表）。支持六家数据源探测与路由，不锁定 Tushare；截断或仅当前名单会在 coverage 中明确标注。"""
    return await run_market_symbols(MarketSymbolsRequest(scope=scope,as_of_date=as_of_date,include_delisted=include_delisted,provider=provider))

@mcp.tool()
async def helper_search_securities(query:str|None=None,queries:list[str]|None=None,scope:str='all',limit:int=20,include_delisted:bool=False,provider:str='auto')->dict:
    """辅助函数：双向搜索 A 股、可转债与 ETF（名称/简称搜代码，或代码搜名称）。支持单关键词 query，或传 queries=['贵州茅台','沪深300ETF'] 一次并发批量解析。scope 可选 all（默认）、stock、convertible_bond、etf。"""
    return await run_search_securities(SearchSecuritiesRequest(query=query,queries=queries,scope=scope,limit=limit,include_delisted=include_delisted,provider=provider))

@mcp.tool()
def helper_capabilities()->dict:
    """辅助函数：查看内置辅助函数（交易日历、全市场代码）在六家数据源上的实测能力矩阵、取数方式与限制。"""
    return get_helper_capabilities()

@mcp.tool()
async def query_market_cross_section(scope:str,date:str,symbols:list[str]|None=None,fields:list[str]|None=None,adjust:str='none',provider:str='auto',sort_by:str|None=None,order:str='asc',top_n:int|None=None,include_capabilities:bool=False)->dict:
    """多券/全市场截面数据：取指定日期多个券（省略 symbols 为全市场）的一个或多个指标。scope 为 stock、convertible_bond 或 etf；fields 支持 open/high/low/close/volume/amount/turnover_rate/pre_close/pct_change。返回二维表（index=codes, columns=fields）及本地 csv_path 与 describe；超过 50 行仅返回前 50 行预览。需要能力矩阵时调 market_panel_capabilities 或传 include_capabilities=true。"""
    return await market_cross_section(CrossSectionRequest(scope=scope,date=date,symbols=symbols,fields=fields,adjust=adjust,provider=provider,sort_by=sort_by,order=order,top_n=top_n,include_capabilities=include_capabilities))

@mcp.tool()
async def query_market_time_series(scope:str,start_date:str,end_date:str,field:str='close',frequency:str='daily',symbols:list[str]|None=None,adjust:str='none',provider:str='auto',include_capabilities:bool=False)->dict:
    """多券/全市场时序数据：取日期区间（frequency 支持 daily/weekly/monthly）多个券（省略 symbols 为全市场）的单个指标。scope 为 stock、convertible_bond、etf 或 index；指数代码（000922.CSI、000688.SH、399006.SZ）必须用 scope=index 并显式给 symbols。field 支持 open/high/low/close/volume/amount/turnover_rate/pre_close/pct_change。返回二维表（index=dates, columns=codes）及本地 csv_path 与 describe；超过 50 行仅返回前 50 行预览。"""
    return await market_time_series(TimeSeriesRequest(scope=scope,start_date=start_date,end_date=end_date,field=field,frequency=frequency,symbols=symbols,adjust=adjust,provider=provider,include_capabilities=include_capabilities))

@mcp.tool()
def market_panel_capabilities()->dict:
    """查看多券/全市场截面与时序取数在六家数据源上的能力矩阵（区分一次性全市场、多券批量轮询、单券轮询、复权与周期支持）。"""
    return get_panel_capabilities()

@mcp.tool()
async def query_market_universe(scope:str,as_of_date:str|None=None,provider:str='auto')->dict:
    """查询A股(stock)或可转债(convertible_bond)证券目录。as_of_date用于历史时点名单，含当时仍上市但后来退市/摘牌的证券；返回完整JSON及universe完整性、冲突和未知日期。"""
    return await market_universe(MarketUniverseRequest(scope=scope,as_of_date=as_of_date,provider=provider))

@mcp.tool()
async def query_market_daily(scope:str,start_date:str,end_date:str,symbols:list[str]|None=None,fields:list[str]|None=None,provider:str='auto',adjust:str='none',sort_by:str|None=None,order:str='asc',top_n:int|None=None)->dict:
    """跨券查询A股、转债、ETF 或指数日线。省略symbols查询历史时点全市场（指数必须显式给 symbols）。指数代码（000922.CSI、000688.SH、399006.SZ）须使用 scope=index，不要把普通股票代码当指数。fields支持OHLC、量额、pre_close、pct_change等。非交易日开始日顺延、结束日提前，单日优先取前一交易日，实际日期见window。默认完整JSON，不用旧单券工具循环。top_n只在完整取数排序后裁剪响应；逐券缺失、失败和覆盖率见coverage。"""
    return await market_daily(MarketDailyRequest(scope=scope,start_date=start_date,end_date=end_date,symbols=symbols,fields=fields,provider=provider,adjust=adjust,sort_by=sort_by,order=order,top_n=top_n))

@mcp.tool()
async def query_market_returns(scope:str,end_date:str,start_date:str|None=None,trading_days:int|None=None,symbols:list[str]|None=None,provider:str='auto',order:str='asc',top_n:int|None=None)->dict:
    """查询全市场或代码列表的区间价格收益并排名。start_date/end_date与trading_days=N/end_date二选一；非交易日开始日顺延、结束日提前。只取基准日和结束日两次收盘价，不取窗口中间行情。近5日跌幅最大用trading_days=5、order='asc'、top_n=10。股票同源前复权、转债同源不复权；缺端点价格不当作0，ranking_complete说明是否完整全市场排名。默认完整JSON。"""
    return await market_returns(MarketReturnsRequest(scope=scope,end_date=end_date,start_date=start_date,trading_days=trading_days,symbols=symbols,provider=provider,order=order,top_n=top_n))

@mcp.tool()
async def query_technical_indicators(symbol:str,start_date:str|None=None,end_date:str|None=None,fields:list[str]|None=None,provider:str='auto',parameters:dict[str,int]|None=None,frequency:str='daily',adjust:str='native')->dict:
    """按字典查询A股技术指标。先search_metrics找字段；data_catalog查看参数、单位和复权口径。历史查询需日期范围；Wind历史用wind_history_*，MA/RSI周期可调；Wind *_native最新快照可省略日期，不能代替历史。来源可调与固定参数由字典明确，返回来源与实际日期，不在本地计算。"""
    return await core.query(core.Query(dataset='technical_indicators',symbol=symbol,start_date=start_date,end_date=end_date,fields=fields,provider=provider,parameters=parameters,frequency=frequency,adjust=adjust))
@mcp.tool()
async def query_valuations(symbol:str,date:str|None=None,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询每日估值、股本和交易状态。fields 省略取常用项，["*"] 取全部；date 为空取最新。"""
    return await core.query(core.Query(dataset='valuations',symbol=symbol,date=date,fields=fields,provider=provider))
@mcp.tool()
async def query_financials(symbol:str,period:str,fields:list[str]|None=None,provider:str='auto')->dict:
    """查询报告期财务数据（含累计、单季度和比率，见字段定义）。fields 省略取常用项，["*"] 取全部。period 如 2024-12-31。"""
    return await core.query(core.Query(dataset='financials',symbol=symbol,period=period,fields=fields,provider=provider))
@mcp.tool()
def provider_status()->dict:
    """查看连接状态、官网同步或手动记录的账户积分/额度、本地调用统计；不暴露任何密钥或会话凭证。"""
    return config.redact(accounts.enrich_status(config.status()))

@mcp.tool()
def search_metrics(query:str='',dataset:str|None=None,limit:int=10)->dict:
    """搜索A股与可转债内置字段及已保存个人取法的中文名称、字段代码、别名和来源列；优先使用此工具，不必读取完整目录。未精确命中时直接使用 explore_field 并发探查全部数据源，不能据此判断上游没有数据。"""
    return find_metrics(query,dataset,limit)

@mcp.tool()
async def explore_field(request:str,symbol:str|None=None,symbols:list[str]|None=None,scope:str|None=None,date:str|None=None,start_date:str|None=None,end_date:str|None=None,period:str|None=None,providers:list[str]|None=None,tool_overrides:dict[str,str]|None=None,stop_on_first:bool=False,per_provider_timeout:int=25)->dict:
    """统一多源探针：字典未命中或口径不符时，直接按路由受控并发探查全部可用来源（4 家 MCP + Tushare Pro 目录 + AKShare 本地索引），不重查字典、不早停。request 最多 300 字符，批量代码必须放 symbols 数组。时间参数说明：交易日用 date（YYYY-MM-DD），区间用 start_date+end_date，财报报告期（如年报 2024-12-31）用 period。支持单券 symbol、多券 symbols、全市场（均省略）及 tool_overrides={provider: tool_or_api}。Wind 日线/OHLC/成交量走 get_stock_kline，不要用 get_risk_metrics 或 get_stock_fundamentals 取历史价格。get_risk_metrics 与 get_stock_fundamentals 很贵；不要把一段估值或价格历史拆成多个短窗口，也不要并行重试同一失败窗口。Choice 批量资金流内置受控并发分片（约 240 行预算、最多 40 只/批）、已收盘历史单券缓存与异常隔离；金额列统一为元。每源返回前 10 行 preview + describe + 完整本地 csv_path（看 rows_in_csv，勿把 preview 当全量），确认后调 save_explored_field 入库。"""
    return await run_explore_field(ExploreFieldRequest(request=request,symbol=symbol,symbols=symbols,scope=scope,date=date,start_date=start_date,end_date=end_date,period=period,providers=providers,tool_overrides=tool_overrides,stop_on_first=stop_on_first,per_provider_timeout=per_provider_timeout))

@mcp.tool()
def save_explored_field(exploration_id:str,label:str,sources:list[dict],kind:str='metric',dataset:str|None=None,field_id:str|None=None,unit:str='未注明',description:str='',aliases:list[str]|None=None)->dict:
    """将 explore_field 真实证据中经 Agent/用户确认的取法写入本机个人字典。支持一次同时入库一家或多家来源（sources=[{provider, tool, columns, source_unit, multiplier, prompt, note}, ...]），入库后立即热加载复用。"""
    return run_save_explored_field(SaveExploredFieldRequest(exploration_id=exploration_id,kind=kind,dataset=dataset,field_id=field_id,label=label,unit=unit,description=description,aliases=aliases or [],sources=sources))

@mcp.tool()
def sync_sdk_catalog(refresh_tushare:bool=True,refresh_akshare:bool=True)->dict:
    """刷新本地 SDK 接口索引：从 Tushare 官方 skills 仓库同步 220+ Pro 接口目录，并反射本地已安装的 AKShare 函数签名与文档。"""
    out={}
    if refresh_tushare:out['tushare']=sync_tushare_skills_catalog()
    if refresh_akshare:
        ak_apis=load_akshare_catalog(force_refresh=True)
        out['akshare']={'count':len(ak_apis)}
    return out

@mcp.tool()
async def search_capabilities(query:str,provider:str='auto',refresh:bool=False,limit:int=8,market_hint:str|None=None,query_scope:str='security',market_kind:str|None=None)->dict:
    """搜索字典、远程 MCP 工具目录，以及本地 AKShare/Tushare SDK 接口目录。query_scope=market时不填代码，须同时给market_hint及market_kind=universe|daily。返回已接入、可探索、SDK 目录命中或未适配状态。本地 SDK 目录缺失时记入 errors，不假装已检索。若查询证监会政策/官网新闻而已连接来源没有新闻库，空结果会明确说明，不代表已检索真实新闻语料。"""
    return await find_capabilities(query,provider,refresh,limit,market_hint=market_hint,query_scope=query_scope,market_kind=market_kind)

@mcp.tool()
async def query_data(query_id:str,symbol:str|None=None,period:str|None=None,start_date:str|None=None,end_date:str|None=None,market_hint:str|None=None,query_scope:str|None=None,market_kind:str|None=None)->dict:
    """复用个人字典中已保存的记录型取法。旧单券取法需传 symbol；市场取法省略 symbol 并可换日期。"""
    return await query_generic(DataQueryRequest(query_id=query_id,symbol=symbol,market_hint=market_hint,query_scope=query_scope,market_kind=market_kind,period=period,start_date=start_date,end_date=end_date))

mcp_app=mcp.streamable_http_app()
@asynccontextmanager
async def lifespan(app):
    from . import mcp_pool
    async with mcp.session_manager.run():
        try:
            yield
        finally:
            await mcp_pool.close_all()
            await htbr.close_http_clients()
            await efund.close_http_clients()
app=FastAPI(title='羊毛伞 · MCP Traveler',lifespan=lifespan)
from .agent_access import router as agent_router
app.include_router(agent_router)

@app.middleware('http')
async def local_only(request:Request,call_next):
    host=urlsplit('http://'+request.headers.get('host','')).hostname
    if host not in ['127.0.0.1','localhost','::1','testserver']:
        return JSONResponse({'error':'仅允许本机访问'},status_code=403)
    if request.client and request.client.host not in ['127.0.0.1','::1','testclient']:
        return JSONResponse({'error':'仅允许本机连接'},status_code=403)
    origin=request.headers.get('origin')
    if origin:
        parsed=urlsplit(origin)
        if parsed.scheme not in ['http','https'] or parsed.netloc != request.headers.get('host'):
            return JSONResponse({'error':'不允许跨站请求'},status_code=403)
    response=await call_next(request)
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Cache-Control']='no-store'
    return response

@app.exception_handler(core.QueryFailure)
async def failed_query(request,exc):return JSONResponse({'error':str(exc),'attempts':exc.attempts},status_code=502)
@app.exception_handler(ValueError)
async def value_error(request,exc):return JSONResponse({'error':config.redact(str(exc))},status_code=400)

@app.get('/')
def home():return FileResponse(Path(__file__).parent/'static/index.html')
@app.get('/api/catalog')
def get_catalog():return catalog()
@app.get('/api/dictionary')
def get_dictionary(dataset:str|None=None,field:str|None=None):return dictionary_view(dataset,field)
class SaveMetricRequest(BaseModel):
    field:str|None=None

@app.get('/api/metrics/search')
def metric_search(q:str='',dataset:str|None=None,limit:int=QueryParam(10,ge=1,le=50)):
    return find_metrics(q,dataset,limit)

@app.post('/api/explore-field')
async def field_explore_api(request:ExploreFieldRequest):return await run_explore_field(request)

@app.post('/api/explore-field/save')
def field_explore_save_api(request:SaveExploredFieldRequest):return run_save_explored_field(request)

@app.post('/api/helpers/sync-sdk-catalog')
def sync_sdk_catalog_api(refresh_tushare:bool=True,refresh_akshare:bool=True):
    return sync_sdk_catalog(refresh_tushare=refresh_tushare,refresh_akshare=refresh_akshare)

@app.post('/api/explore')
async def metric_explore(request:ExplorationRequest):
    return await explore(request)

@app.post('/api/explorations/{exploration_id}/save')
async def metric_save(exploration_id:str,request:SaveMetricRequest):
    return await save_exploration(exploration_id,request.field)

@app.delete('/api/metrics/{dataset}/{field}')
def metric_delete(dataset:str,field:str):
    return delete_user_metric(dataset,field)

@app.get('/api/capabilities')
async def capability_search(query:str,provider:str='auto',refresh:bool=False,limit:int=QueryParam(8,ge=1,le=20),market_hint:str|None=None,query_scope:str='security',market_kind:str|None=None):
    return await find_capabilities(query,provider,refresh,limit,market_hint=market_hint,query_scope=query_scope,market_kind=market_kind)

@app.post('/api/explore-data')
async def generic_explore(request:ExploreDataRequest):return await explore_generic(request)

@app.post('/api/data-query')
async def generic_query(request:DataQueryRequest):return await query_generic(request)

@app.get('/api/config')
def get_config():return config.public()
@app.get('/api/status')
def get_status():return config.redact(accounts.enrich_status(config.status()))
@app.patch('/api/providers/{name}')
def save_provider(name:str,patch:dict):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return config.save_provider(name,patch)
@app.post('/api/providers/{name}/test')
async def test_provider(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return await core.probe(name)
@app.put('/api/routes')
def routes(routes:dict):return config.save_routes(routes)
@app.patch('/api/accounts/{name}')
def account(name:str,patch:dict):
    if name not in config.PROVIDERS:raise HTTPException(404)
    allowed=['remaining_credits','remaining_calls','permission_points','expires_at','rate_limit']
    values={k:patch[k] for k in allowed if k in patch}
    for k in ['remaining_credits','remaining_calls','permission_points']:
        if k in values and values[k] is not None:
            values[k]=float(values[k])
            if not __import__('math').isfinite(values[k]) or values[k]<0:raise ValueError('额度应为非负数字')
    values.update({'source':'manual','account_updated_at':core.now(),'last_sync_error':None})
    return config.redact(accounts.enrich_status(config.update_status(name,values)))
@app.post('/api/accounts/refresh-all')
async def refresh_all():
    return await accounts.refresh_all_accounts()
@app.post('/api/accounts/{name}/refresh')
async def refresh(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    res=await accounts.refresh_account(name)
    res['state']=config.redact(accounts.enrich_status(config.status()))
    return res
@app.post('/api/accounts/{name}/login')
async def start_account_login(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return accounts.start_login(name)
@app.get('/api/accounts/{name}/login')
def get_account_login(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return accounts.login_state(name)
@app.post('/api/accounts/{name}/login/cancel')
def cancel_account_login(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return accounts.cancel_login(name)
@app.post('/api/accounts/{name}/login/confirm')
def confirm_account_login(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return accounts.confirm_login(name)
@app.post('/api/accounts/{name}/session-import')
async def import_account_session(name:str,payload:dict):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return await accounts.import_session(name,str(payload.get('raw_text') or ''))
@app.delete('/api/accounts/{name}/session')
def delete_account_session(name:str):
    if name not in config.PROVIDERS:raise HTTPException(404)
    return config.redact(accounts.clear_session(name))
@app.post('/api/query')
async def query(q:core.Query):return await core.query(q)
@app.get('/api/helpers/capabilities')
def helpers_capabilities_api():return get_helper_capabilities()
@app.post('/api/helpers/trade-calendar')
async def helper_trade_calendar_api(request:TradeCalendarRequest):return await run_trade_calendar(request)
@app.post('/api/helpers/market-symbols')
async def helper_market_symbols_api(request:MarketSymbolsRequest):return await run_market_symbols(request)
@app.post('/api/helpers/search-securities')
async def helper_search_securities_api(request:SearchSecuritiesRequest):return await run_search_securities(request)
@app.get('/api/market/capabilities')
def market_capabilities_api():return get_panel_capabilities()
@app.post('/api/market/cross-section')
async def market_cross_section_api(request:CrossSectionRequest):return await market_cross_section(request)
@app.post('/api/market/time-series')
async def market_time_series_api(request:TimeSeriesRequest):return await market_time_series(request)
@app.post('/api/market/universe')
async def market_universe_api(request:MarketUniverseRequest):return await market_universe(request)
@app.post('/api/market/daily')
async def market_daily_api(request:MarketDailyRequest):return await market_daily(request)
@app.post('/api/market/returns')
async def market_returns_api(request:MarketReturnsRequest):return await market_returns(request)
@app.get('/api/fund-skills/catalog')
def fund_skills_catalog_api(provider:str|None=None):return fund_skills.full_catalog(provider)
@app.post('/api/fund-skills/etf-by-stock')
async def fund_skills_etf_by_stock_api(request:fund_skills.EtfByStockRequest):
    return await efund.search_etf_by_stock(stock_codes=request.stock_codes,page_num=request.page_num,page_size=request.page_size,sort_by=request.sort_by,sort_order=request.sort_order)
@app.post('/api/fund-skills/etf-screen')
async def fund_skills_etf_screen_api(request:fund_skills.EtfScreenRequest):
    return await efund.search_etf_advanced(filters=request.filters,page_num=request.page_num,page_size=request.page_size,sort_field=request.sort_field,sort_order=request.sort_order,keyword=request.keyword,fund_codes=request.fund_codes)
@app.post('/api/fund-skills/etf-detail-holdings')
async def fund_skills_etf_detail_holdings_api(request:fund_skills.EtfDetailHoldingsRequest):
    return await fund_skills.run_etf_detail_and_holdings(request)
@app.post('/api/fund-skills/etf-pcf')
async def fund_skills_etf_pcf_api(request:fund_skills.EtfPcfRequest):
    return await htbr.query_etf_pcf(symbol=request.symbol,start_date=request.start_date,end_date=request.end_date,mode=request.mode,secu_code=request.secu_code,cash_substitute_sign=request.cash_substitute_sign)
@app.post('/api/fund-skills/etf-capital-flow')
async def fund_skills_etf_capital_flow_api(request:fund_skills.EtfCapitalFlowRequest):
    return await htbr.query_etf_capital_flow(symbol=request.symbol,start_date=request.start_date,end_date=request.end_date,index_cycle=request.index_cycle,unit=request.unit,report=request.report)
@app.post('/api/fund-skills/etf-margin')
async def fund_skills_etf_margin_api(request:fund_skills.EtfMarginRequest):
    return await htbr.query_etf_margin(symbol=request.symbol,start_date=request.start_date,end_date=request.end_date,index_cycle=request.index_cycle,unit=request.unit)
@app.post('/api/fund-skills/return-risk')
async def fund_skills_return_risk_api(request:fund_skills.FundReturnRiskRequest):
    return await htbr.query_fund_return_risk(symbols=request.symbols,indices=request.indices,index_cycle=request.index_cycle,start_date=request.start_date,end_date=request.end_date)
@app.post('/api/fund-skills/market-temperature')
async def fund_skills_temperature_api(request:fund_skills.YingmiTemperatureRequest):
    return await yingmi.query_market_temperature(date=request.date)
@app.post('/api/fund-skills/fund-diagnosis')
async def fund_skills_diagnosis_api(request:fund_skills.YingmiFundDiagnosisRequest):
    return await yingmi.diagnose_fund(symbol=request.symbol,include_attribution=request.include_attribution,attribution_type=request.attribution_type,time_period=request.time_period)
@app.post('/api/fund-skills/portfolio-diagnosis')
async def fund_skills_portfolio_api(request:fund_skills.YingmiPortfolioDiagnosisRequest):
    return await yingmi.diagnose_portfolio(holdings=request.holdings,include_correlation=request.include_correlation)
@app.post('/api/fund-skills/research')
async def fund_skills_research_api(request:fund_skills.YingmiResearchRequest):
    return await yingmi.search_research_content(keyword=request.keyword,kind=request.kind,start_date=request.start_date,end_date=request.end_date,page=request.page,page_size=request.page_size)
@app.post('/api/info/news')
async def info_news_api(request:info.InfoSearchRequest):
    return await info.search_information(request.model_copy(update={'kind':'news'}))
@app.post('/api/info/announcements')
async def info_announcements_api(request:info.InfoSearchRequest):
    return await info.search_information(request.model_copy(update={'kind':'announcement'}))
@app.post('/api/info/research')
async def info_research_api(request:info.InfoSearchRequest):
    return await info.search_information(request.model_copy(update={'kind':'research'}))
@app.post('/api/research/ask')
async def research_ask_api(request:research.AskResearchRequest):
    return await research.run_ask_research(request)
@app.post('/api/research/screen')
async def research_screen_api(request:research.ScreenSecuritiesRequest):
    return await research.run_screen_securities(request)
@app.post('/api/research/native')
async def research_native_api(request:research.NativeInvokeRequest):
    return await research.run_mcp_native_invoke(request)
@app.post('/api/fund-skills/invoke')
async def fund_skills_invoke_api(request:fund_skills.FundSkillInvokeRequest):
    return await fund_skills.run_fund_skill_invoke(request)
@app.patch('/api/extensions/{name}')
def save_extension_api(name:str,patch:dict):
    if name not in config.EXTENSION_PROVIDERS:raise HTTPException(404)
    return config.save_extension_key(name,patch.get('key',''))
@app.post('/api/extensions/{name}/test')
async def test_extension_api(name:str):
    if name not in config.EXTENSION_PROVIDERS:raise HTTPException(404)
    return await fund_skills.probe_extension(name)
@app.get('/api/results/{rid}/{kind}')
def result(rid:str,kind:str):
    if not re.fullmatch(r'[0-9a-f]{32}',rid):raise HTTPException(404)
    path=config.ROOT/'local/results'/f'{rid}.json'
    if not path.exists():raise HTTPException(404)
    if kind=='raw':return FileResponse(path.with_name(f'{rid}.raw.json'),media_type='application/json')
    if kind=='json':return FileResponse(path,media_type='application/json',filename=f'{rid}.json')
    if kind!='csv':raise HTTPException(404)
    data=json.loads(path.read_text());s=io.StringIO()
    ds_name=str(data.get('dataset',''))
    if ds_name=='panel_cross_section':
        cols=['symbol']+list(data.get('columns',[]))
    elif ds_name=='panel_time_series':
        cols=['date']+list(data.get('columns',[]))
    elif ds_name.startswith('helper_') or ds_name.startswith('info_'):
        cols=list(data.get('fields',{}).keys()) or (list(data['data'][0].keys()) if data.get('data') else [])
    else:
        cols=['symbol','date']+list(data['fields'])
    w=csv.DictWriter(s,fieldnames=cols,extrasaction='ignore');w.writeheader()
    for row in data['data']:w.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else v for k,v in row.items()})
    return Response('\ufeff'+s.getvalue(),media_type='text/csv',headers={'Content-Disposition':f'attachment; filename="{rid}.csv"'})
app.mount('/static',StaticFiles(directory=Path(__file__).parent/'static'),name='static')
app.mount('/',mcp_app)
