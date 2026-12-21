"""Independent research perspectives, fallback QA, NL screening, and read-only MCP escape hatch.

Complements the strict tabular/dictionary layer (`core.py`, `explorer.py`, `info.py`) by
exposing upstream MCP capabilities that directly answer research questions, return
synthesized briefs/narratives, run cross-entity semantic computations, screen securities
by natural language, or access read-only vendor tools (including Wind `vserver_wind_tools`).

Guardrails:
- Every upstream response is explicitly tagged with `evidence_kind`
  (`synthesized_brief`, `research_report`, `authoritative_news`, `document_snippet`,
  `computed_query`, `screener`, `native_raw`) so callers never confuse upstream AI
  narratives with audited tabular data.
- Full outputs are persisted to `local/results/` (JSON + Markdown / CSV) while inline MCP
  responses stay within strict preview character budgets.
- Read-only enforcement blocks mutating tools (e.g. `tdx_add_favorite`) and UI-card tools
  (`tdx_present_research_ui`), and strips TDX UI prompt-injection suffixes.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from . import config, core
from .generic_data import cached_tools, ensure_tools
from .market_provider import normalize_symbol
from .parsing import tables
from .tabular import preview_notice, preview_rows_within_budget, write_csv_and_describe

McpProvider = Literal['wind', 'choice', 'ifind', 'tdx']
ResearchMode = Literal['auto', 'company_brief', 'topic_brief', 'fallback_qa']
ScreenScope = Literal['stock', 'fund', 'etf', 'convertible_bond', 'index', 'hk_stock', 'us_stock']

MAX_PREVIEW_CHARS = 1800
MAX_NATIVE_PREVIEW_CHARS = 3600

# Legacy 10 tools served on Wind `vserver_stock_data/mcp/`.
WIND_STOCK_DATA_TOOLS = frozenset({
    'get_stock_price_indicators',
    'get_risk_metrics',
    'get_stock_events',
    'get_stock_kline',
    'get_stock_basicinfo',
    'get_stock_equity_holders',
    'get_stock_fundamentals',
    'get_stock_quote',
    'get_stock_technicals',
    'search_stocks',
})

WIND_META_TOOLS = frozenset({'market_search_tools', 'market_call_tool'})

# Curated catalog of verified Wind `vserver_wind_tools` sub-tools (all callable via
# `mcp_native_invoke(provider='wind', tool_name=...)` with automatic `market_call_tool` wrapping).
WIND_TOOLS_CATALOG: list[dict[str, Any]] = [
    # Stock & Market Research (synthesized briefs / narratives / consensus)
    {'name': 'stock_get_company_updates', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['windCode'], 'description': '汇总公司近期事件、公告、新闻、研究观点与投资者交流资料（合成深度动态综述）。'},
    {'name': 'stock_get_company_profile', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['windCode'], 'description': '上市公司综合画像，形成公司研究基础底稿。'},
    {'name': 'stock_get_company_finance_analysis', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['windCode', 'reportPeriod', 'currency', 'reportType'], 'description': '公司历史财务研究与摘要（三表、盈利质量、成本费用、杠杆与财务分析语料）。'},
    {'name': 'stock_get_company_earnings_estimate', 'domain': 'vserver_stock_research', 'evidence_kind': 'research_report', 'params': ['windCode'], 'description': '机构一致预期、一致评级、目标价及未来三年收入/利润/EPS/ROE/PE 预测。'},
    {'name': 'stock_get_industry_research', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['keyword'], 'description': '按行业、赛道或主题关键词检索合成投研语料（生命周期、产业链、成本与定价）。'},
    {'name': 'stock_get_market_narratives', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['limit'], 'description': '当前市场主线叙事列表（含子叙事ID、因果逻辑链与概念板块）。'},
    {'name': 'stock_get_narrative_details', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['subNarrativeId', 'keyword'], 'description': '按子叙事ID或关键词展开单一市场叙事的详细脉络。'},
    {'name': 'stock_get_asset_market_performance', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': [], 'description': '全球股票、债券、商品、汇率、房地产及现金大类资产阶段表现综述与宏观驱动正文。'},
    {'name': 'stock_get_market_realtime_analysis', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['marketType'], 'description': '当前交易日跨市场与跨资产盘中实时表现概览。'},
    {'name': 'stock_get_sector_realtime_analysis', 'domain': 'vserver_stock_research', 'evidence_kind': 'synthesized_brief', 'params': ['windCode'], 'description': '板块/行业/主题/指数盘中实时表现、涨跌分布与重要成分股。'},
    {'name': 'stock_get_money_flow_analysis', 'domain': 'vserver_stock_research', 'evidence_kind': 'computed_query', 'params': ['windCode'], 'description': '个股成交活跃度、资金流、融资融券与交易行为分析。'},
    {'name': 'stock_get_technical_analysis', 'domain': 'vserver_stock_research', 'evidence_kind': 'computed_query', 'params': ['windCode'], 'description': '个股技术指标与关键价位（趋势、动能、波动通道、均线与回撤）。'},
    {'name': 'stock_screener', 'domain': 'vserver_stock_research', 'evidence_kind': 'screener', 'params': ['question'], 'description': '自然语言条件筛选 A 股及全球股票。'},
    # Cross-entity analytics & global finance data
    {'name': 'get_financial_data', 'domain': 'vserver_analytics_data', 'evidence_kind': 'computed_query', 'params': ['question'], 'description': '自然语言执行结构化数据计算与跨实体对比/聚合加工。'},
    {'name': 'general_query_data', 'domain': 'vserver_finance_data', 'evidence_kind': 'computed_query', 'params': ['question'], 'description': '自然语言查询 Wind 全球全资产（股票/债券/基金/指数/期货/外汇/宏观）标准化指标。'},
    {'name': 'general_search_documents', 'domain': 'vserver_finance_data', 'evidence_kind': 'research_report', 'params': ['documentType', 'keyword', 'windCode', 'startDate', 'endDate'], 'description': '检索全球财经新闻(news)、公司公告(na)、研究报告(rpp)文档清单。'},
    {'name': 'general_get_document', 'domain': 'vserver_finance_data', 'evidence_kind': 'research_report', 'params': ['documentType', 'documentId'], 'description': '按文档编号和类型读取一篇新闻/公告/研报的完整正文。'},
    {'name': 'general_query_documents', 'domain': 'vserver_finance_data', 'evidence_kind': 'document_snippet', 'params': ['question', 'docType', 'queryMode', 'topK', 'startDate', 'endDate'], 'description': '自然语言语义检索海量财经新闻与公司公告片段。'},
    {'name': 'general_search_research_insight', 'domain': 'vserver_finance_data', 'evidence_kind': 'synthesized_brief', 'params': ['keyword'], 'description': '浏览可用参考投研框架与术语清单。'},
    # Macro EDB
    {'name': 'economic_query_indicator_series', 'domain': 'vserver_edb_data', 'evidence_kind': 'computed_query', 'params': ['question', 'startDate', 'endDate', 'observation', 'targetMagnitude', 'targetCurrency', 'targetFrequency'], 'description': '面向探索式宏观研究，从 1500 万+ EDB 指标中发现并提取序列，支持币种/频率/量级对齐。'},
    {'name': 'economic_search_indicator', 'domain': 'vserver_edb_data', 'evidence_kind': 'computed_query', 'params': ['question'], 'description': '检索 Wind EDB 宏观、行业与区域指标元数据及代码。'},
    # Fixed income & convertible bonds
    {'name': 'bond_get_convertible_analytics', 'domain': 'vserver_fic_data', 'evidence_kind': 'computed_query', 'params': ['windCode'], 'description': '单只可转债最新股性、债性分析（转股/纯债溢价率、YTM）及正股指标。'},
    {'name': 'bond_get_convertible_terms', 'domain': 'vserver_fic_data', 'evidence_kind': 'computed_query', 'params': ['windCode'], 'description': '单只境内可转债最新有效条款（强赎/回售/下修）。'},
    {'name': 'bond_calc_price_yield', 'domain': 'vserver_fic_data', 'evidence_kind': 'computed_query', 'params': ['windCode', 'balanceDate'], 'description': '计算单只债券价格、收益率、久期、凸性与利差。'},
    {'name': 'bond_get_yield_curve', 'domain': 'vserver_fic_data', 'evidence_kind': 'computed_query', 'params': ['curveCode', 'date'], 'description': '查询指定日期收益率曲线期限节点。'},
    # Fund research
    {'name': 'fund_screener', 'domain': 'vserver_fund_research', 'evidence_kind': 'screener', 'params': ['query'], 'description': '自然语言筛选公募基金与 ETF。'},
    {'name': 'fund_get_performance', 'domain': 'vserver_fund_research', 'evidence_kind': 'computed_query', 'params': ['windCodes', 'startDate', 'endDate'], 'description': '基金业绩表现与风险评价数据。'},
    {'name': 'fund_get_top_equity_holdings', 'domain': 'vserver_fund_research', 'evidence_kind': 'computed_query', 'params': ['windCode', 'reportDate'], 'description': '基金披露重仓股票持仓明细。'},
    # Corporate / Entity intelligence
    {'name': 'company_search_entity', 'domain': 'vserver_company_data', 'evidence_kind': 'computed_query', 'params': ['searchKey'], 'description': '按名称/信用代码/品牌匹配企业实体。'},
    {'name': 'company_traverse_equity', 'domain': 'vserver_company_data', 'evidence_kind': 'computed_query', 'params': ['companyKey'], 'description': '企业股权多层穿透公开记录。'},
    {'name': 'company_get_news_sentiment', 'domain': 'vserver_company_data', 'evidence_kind': 'document_snippet', 'params': ['companyKey', 'startDate', 'endDate', 'emotionId'], 'description': '企业公开新闻报道与正负面舆情信息。'},
    {'name': 'company_get_enterprise_score', 'domain': 'vserver_company_data', 'evidence_kind': 'computed_query', 'params': ['companyKey'], 'description': '企业综合评分公开记录。'},
    # Docs
    {'name': 'get_financial_news', 'domain': 'vserver_financial_docs', 'evidence_kind': 'document_snippet', 'params': ['query', 'top_k'], 'description': '检索财经新闻文本片段。'},
    {'name': 'get_company_announcements', 'domain': 'vserver_financial_docs', 'evidence_kind': 'document_snippet', 'params': ['query', 'top_k'], 'description': '检索上市公司公告文本片段。'},
]

# Read-only enforcement for `native_call` / `mcp_native_invoke`.
BLOCKED_NATIVE_TOOLS = frozenset({
    'tdx_add_favorite',
    'tdx_present_research_ui',
    'tdx_open_data_function_panel',
})

_MUTATING_TOOL_RE = re.compile(
    r'(?:^|_|-)(?:add|create|delete|remove|drop|update|modify|edit|write|set|save|put|post|'
    r'place|cancel|submit|trade|order|buy|sell|favorite|present_research_ui|open_.*panel)(?:_|-|$)',
    re.I,
)
_VALID_TOOL_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.:-]{0,99}$')
_TDX_UI_NOISE_RE = re.compile(r'\[MCP App候选元数据\].*$', re.S)
_SYMBOL_IN_TEXT_RE = re.compile(r'\b(\d{6}\.(?:SH|SZ|BJ|OF|CSI))\b', re.I)

_NARRATIVE_TOPICS = {'market_narratives', 'narratives', '市场叙事', '市场主线', '主线', '叙事'}
_ASSET_TOPICS = {'asset_performance', 'assets', '大类资产', '资产表现', '宏观复盘', '大类资产复盘'}


def _strip_tdx_ui_noise(text: str) -> str:
    if not text:
        return ''
    return _TDX_UI_NOISE_RE.sub('', text).strip()


def _check_single_tool_name(tool_name: str) -> None:
    name = str(tool_name or '').strip()
    if not name or not _VALID_TOOL_NAME_RE.fullmatch(name):
        raise ValueError(f'非法的上游工具名：{tool_name}')
    if name in BLOCKED_NATIVE_TOOLS or _MUTATING_TOOL_RE.search(name):
        raise ValueError(f'工具 {name} 属于写操作或宿主 UI 工具，只读逃生舱禁止调用')


def assert_native_tool_allowed(provider: str, tool_name: str | None, arguments: dict[str, Any] | None = None) -> None:
    if provider not in config.MCP_PROVIDERS:
        raise ValueError(f'不支持的核心 MCP 来源：{provider}（仅支持 wind / choice / ifind / tdx）')
    _check_single_tool_name(str(tool_name or ''))
    if provider == 'wind' and tool_name == 'market_call_tool':
        inner = (arguments or {}).get('toolName')
        if not inner:
            raise ValueError('调用 Wind market_call_tool 必须提供 toolName')
        _check_single_tool_name(str(inner))


def fetch_native(name: str, p: dict[str, Any], key: str, call: dict[str, Any]) -> Any:
    """Worker-side fallback for `native_call` when fast MCP pool is disabled."""
    from .providers import Remote

    tool = call.get('tool')
    args = dict(call.get('arguments') or {})
    assert_native_tool_allowed(name, tool, args)
    return Remote(name, p, key).call(tool, args)


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    s = str(value).strip()
    if date.fromisoformat(s).isoformat() != s:
        raise ValueError('日期须使用 YYYY-MM-DD 格式')
    return s


def _norm_symbol_loose(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip().upper()
    if re.fullmatch(r'\d{6}\.(?:SH|SZ|BJ|OF|CSI)', s):
        return s
    norm = normalize_symbol(s)
    if norm:
        return norm
    return s


def _extract_raw_text(raw: Any) -> str:
    if isinstance(raw, dict):
        content = raw.get('content')
        if isinstance(content, list):
            parts = [
                str(item.get('text') or '')
                for item in content
                if isinstance(item, dict) and item.get('text') is not None
            ]
            if parts:
                return _strip_tdx_ui_noise('\n'.join(parts))
        if raw.get('structuredContent') is not None:
            return json.dumps(raw['structuredContent'], ensure_ascii=False)
        return json.dumps(raw, ensure_ascii=False)
    return _strip_tdx_ui_noise(str(raw or ''))


def _try_parse_json(text: str) -> Any:
    s = (text or '').strip()
    if not s or s[0] not in '{[':
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def _render_readable_text(provider: str, tool: str, text: str, parsed: Any) -> str:
    """Extract the most human-readable analytical text from vendor payloads."""
    if parsed is None:
        return text
    # Wind stock_get_company_updates -> recentEvent[].content
    if isinstance(parsed, dict) and isinstance(parsed.get('recentEvent'), list):
        blocks = []
        for item in parsed['recentEvent']:
            if not isinstance(item, dict):
                continue
            head = str(item.get('abstract') or '').strip()
            body = str(item.get('content') or '').strip()
            if head and body:
                blocks.append(f'> 摘要：{head}\n\n{body}')
            elif body or head:
                blocks.append(body or head)
        if blocks:
            return '\n\n---\n\n'.join(blocks)
    # Wind stock_get_industry_research -> [{abstract, content}, ...]
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) and ('content' in parsed[0] or 'abstract' in parsed[0]):
        blocks = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            title = str(item.get('title') or item.get('abstract') or '').strip()
            body = str(item.get('content') or '').strip()
            if title and body:
                blocks.append(f'### {title}\n\n{body}')
            elif body or title:
                blocks.append(body or title)
        if blocks:
            return '\n\n---\n\n'.join(blocks)
    # Wind stock_get_asset_market_performance -> {abstractText, content}
    if isinstance(parsed, dict) and isinstance(parsed.get('content'), str):
        abstract = str(parsed.get('abstractText') or parsed.get('abstract') or '').strip()
        body = parsed['content'].strip()
        return (f'> 摘要：{abstract}\n\n{body}' if abstract else body)
    # Wind general_get_document -> {文档标题, 来源, 发布时间, 文档内容}
    if isinstance(parsed, dict) and '文档内容' in parsed:
        title = parsed.get('文档标题', '')
        pub = parsed.get('发布时间', '')
        src = parsed.get('来源', '')
        body = parsed.get('文档内容', '')
        return f'### {title}\n- 发布时间：{pub}\n- 来源：{src}\n\n{body}'
    # Wind stock_get_market_narratives -> {叙事列表: [...]}
    if isinstance(parsed, dict) and isinstance(parsed.get('叙事列表'), list):
        lines = []
        for item in parsed['叙事列表']:
            if not isinstance(item, dict):
                continue
            sid = item.get('子叙事ID', '')
            theme = item.get('子叙事主题', '')
            dt = item.get('叙事起始日期', '')
            summary = item.get('子叙事摘要', '')
            chain = item.get('逻辑链', '')
            lines.append(f'- **[#{sid}] {theme}**（{dt}）\n  - 摘要：{summary}\n  - 逻辑链：{chain}')
        if lines:
            return '\n'.join(lines)
    # iFinD wrapper {code: 1, data: str | dict}
    if isinstance(parsed, dict) and 'code' in parsed and 'data' in parsed:
        inner = parsed['data']
        if isinstance(inner, str):
            inner_parsed = _try_parse_json(inner)
            if isinstance(inner_parsed, list):
                return _format_news_list(inner_parsed)
            return inner.strip()
        if isinstance(inner, dict):
            if isinstance(inner.get('answer'), dict):
                parts = [str(v) for v in inner['answer'].values() if v]
                return '\n\n'.join(parts)
            if isinstance(inner.get('result'), list):
                return _format_news_list(inner['result'])
    # Choice {data: [{columns, items}]}
    if isinstance(parsed, dict) and isinstance(parsed.get('data'), list) and parsed['data']:
        first = parsed['data'][0]
        if isinstance(first, dict) and isinstance(first.get('columns'), list) and isinstance(first.get('items'), list):
            return _format_choice_table(parsed['data'])
    # TDX wenda_*_query {ok, data: [[header], [row], ...]}
    if isinstance(parsed, dict) and isinstance(parsed.get('data'), list) and len(parsed['data']) >= 2 and isinstance(parsed['data'][0], list):
        headers = [str(h) for h in parsed['data'][0]]
        lines = []
        for row in parsed['data'][1:]:
            if not isinstance(row, list):
                continue
            item = dict(zip(headers, row))
            title = item.get('标题') or item.get('title') or ''
            dt = item.get('时间') or item.get('日期') or ''
            src = item.get('来源') or ''
            summary = item.get('摘要') or ''
            if title:
                lines.append(f'- **{title}**（{dt} | {src}）\n  {summary}')
        if lines:
            return '\n\n'.join(lines)
    return json.dumps(parsed, ensure_ascii=False, indent=2)


def _format_news_list(items: list[Any]) -> str:
    lines = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = item.get('资讯标题') or item.get('title') or ''
        dt = item.get('日期') or item.get('published_at') or ''
        src = item.get('新闻来源') or item.get('信息来源') or item.get('source') or ''
        body = item.get('资讯内容') or item.get('content') or ''
        url = item.get('URL') or item.get('url') or ''
        line = f'- **{title}**（{dt} | {src}）'
        if url:
            line += f'\n  链接：{url}'
        if body:
            line += f'\n  {str(body).strip()}'
        lines.append(line)
    return '\n\n'.join(lines) if lines else json.dumps(items, ensure_ascii=False)


def _format_choice_table(blocks: list[dict[str, Any]]) -> str:
    out = []
    for blk in blocks:
        cols = [str(c) for c in (blk.get('columns') or [])]
        items = blk.get('items') or []
        if not cols or not items:
            continue
        if '标题' in cols and '摘要' in cols:
            idx_t = cols.index('标题')
            idx_s = cols.index('摘要')
            idx_d = cols.index('发布时间') if '发布时间' in cols else -1
            idx_src = cols.index('来源') if '来源' in cols else -1
            for row in items:
                title = row[idx_t] if idx_t < len(row) else ''
                summary = row[idx_s] if idx_s < len(row) else ''
                dt = row[idx_d] if 0 <= idx_d < len(row) else ''
                src = row[idx_src] if 0 <= idx_src < len(row) else ''
                out.append(f'- **{title}**（{dt} | {src}）\n  {str(summary).strip()}')
        else:
            header = '| ' + ' | '.join(cols[:12]) + ' |'
            sep = '| ' + ' | '.join(['---'] * min(len(cols), 12)) + ' |'
            rows_md = [header, sep]
            for row in items[:20]:
                vals = [str(v).replace('\n', ' ')[:80] for v in row[:12]]
                rows_md.append('| ' + ' | '.join(vals) + ' |')
            if len(items) > 20:
                rows_md.append(f'...（共 {len(items)} 行，完整内容见本地结果文件）')
            out.append('\n'.join(rows_md))
    return '\n\n'.join(out)


def _preview_text(text: str, limit: int = MAX_PREVIEW_CHARS) -> tuple[str, bool]:
    s = (text or '').strip()
    if len(s) <= limit:
        return s, False
    return s[:limit].rstrip() + '\n...（已截断，完整内容请读取本地文件）', True


def _is_empty_vendor_text(text: str, parsed: Any) -> bool:
    s = (text or '').strip()
    if not s or s in ('{}', '[]', 'null'):
        return True
    if '暂无该品种的资讯数据' in s or '未找到相关' in s:
        return True
    if isinstance(parsed, dict):
        if 'data' in parsed and parsed.get('data') in ([], {}, None, '') and not parsed.get('content'):
            return True
        if isinstance(parsed.get('总数量'), int) and parsed['总数量'] == 0:
            return True
        if isinstance(parsed.get('recentEvent'), list) and not parsed['recentEvent']:
            return True
    if isinstance(parsed, list) and not parsed:
        return True
    return False


async def _call_native(provider: str, tool_name: str, arguments: dict[str, Any], timeout: float) -> Any:
    """Invoke a read-only upstream MCP tool through `core.invoke`, auto-wrapping Wind sub-tools."""
    actual_tool = tool_name
    actual_args = dict(arguments or {})
    if provider == 'wind' and tool_name not in WIND_STOCK_DATA_TOOLS and tool_name not in WIND_META_TOOLS:
        actual_tool = 'market_call_tool'
        actual_args = {
            'toolName': tool_name,
            'arguments': json.dumps(actual_args, ensure_ascii=False),
        }
    assert_native_tool_allowed(provider, actual_tool, actual_args)
    return await core.invoke(provider, {'native_call': {'tool': actual_tool, 'arguments': actual_args}}, timeout)


def _wind_tools_configured(provider_cfg: dict[str, Any]) -> bool:
    servers = provider_cfg.get('mcp_servers') or {}
    wt = servers.get('wind_tools')
    return bool(isinstance(wt, dict) and str(wt.get('url') or '').strip())


def _provider_available(c: dict[str, Any], name: str, *, require_wind_tools: bool = False) -> tuple[bool, str | None]:
    p = (c.get('providers') or {}).get(name)
    if not p or not core.available(name, p):
        return False, '来源未启用或未配置密钥'
    if name == 'wind' and require_wind_tools and not _wind_tools_configured(p):
        return False, '未配置 Wind 全域工具端点（wind_tools）'
    return True, None


def _default_date_window(start_date: str | None, end_date: str | None, days: int = 90) -> tuple[str, str]:
    ed = end_date or date.today().isoformat()
    sd = start_date or (date.fromisoformat(ed) - timedelta(days=days)).isoformat()
    return sd, ed


def _tdx_setcode_code(symbol: str) -> str | None:
    m = re.fullmatch(r'(\d{6})\.(SH|SZ|BJ)', symbol, re.I)
    if not m:
        return None
    code, ex = m.group(1), m.group(2).upper()
    setcode = {'SZ': '0', 'SH': '1', 'BJ': '2'}.get(ex)
    return f'{setcode}_{code}' if setcode is not None else None


# ---------------------------------------------------------------------------
# 1. ask_research: Independent research perspectives + fallback QA
# ---------------------------------------------------------------------------

class AskResearchRequest(BaseModel):
    question: str | None = Field(default=None, max_length=600)
    mode: ResearchMode = 'auto'
    symbol: str | None = None
    topic: str | None = None
    providers: list[McpProvider] | None = None
    modules: list[str] | None = None
    start_date: str | None = None
    end_date: str | None = None
    data_source: str | None = Field(default=None, max_length=120)
    per_provider_timeout: int = Field(default=30, ge=5, le=90)

    @model_validator(mode='after')
    def valid(self):
        self.question = (self.question or '').strip() or None
        self.topic = (self.topic or '').strip() or None
        self.data_source = (self.data_source or '').strip() or None
        if self.symbol:
            self.symbol = _norm_symbol_loose(self.symbol)
        self.start_date = _iso_date(self.start_date)
        self.end_date = _iso_date(self.end_date)
        if bool(self.start_date) != bool(self.end_date):
            raise ValueError('start_date 与 end_date 须成对提供')
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError('开始日期不能晚于结束日期')
        if self.providers is not None:
            self.providers = list(dict.fromkeys(self.providers))
        if self.modules is not None:
            self.modules = list(dict.fromkeys(str(m).strip().lower() for m in self.modules if str(m).strip()))
        # Resolve auto mode
        if self.mode == 'auto':
            if self.topic:
                self.mode = 'topic_brief'
            elif self.symbol and not self.question:
                self.mode = 'company_brief'
            elif self.symbol and self.question and re.search(r'(综合|画像|动态|概况|简报|基本面|研报|一致预期|分析|怎么看)', self.question):
                self.mode = 'company_brief'
            elif self.question and self.question.casefold() in (_NARRATIVE_TOPICS | _ASSET_TOPICS):
                self.mode = 'topic_brief'
                self.topic = self.question
            else:
                self.mode = 'fallback_qa'
        if self.mode == 'company_brief' and not self.symbol and not self.question:
            raise ValueError('company_brief 模式需要提供 symbol（如 300750.SZ）或包含公司名称的 question')
        if self.mode == 'topic_brief' and not self.topic and not self.question:
            raise ValueError('topic_brief 模式需要提供 topic（如 半导体、market_narratives、asset_performance）或 question')
        if self.mode == 'fallback_qa' and not self.question:
            raise ValueError('fallback_qa 模式需要提供自然语言 question')
        return self


def _plan_company_brief(req: AskResearchRequest, providers: list[str]) -> list[dict[str, Any]]:
    entity = req.symbol or req.question or ''
    sd, ed = _default_date_window(req.start_date, req.end_date, days=90)
    mods = set(req.modules or ['updates', 'earnings', 'summary', 'news_views', 'reports'])
    if 'all' in mods:
        mods |= {'updates', 'earnings', 'profile', 'finance_analysis', 'summary', 'sections', 'news_views', 'reports', 'ai_listening'}
    tasks: list[dict[str, Any]] = []
    if 'wind' in providers:
        if 'updates' in mods:
            tasks.append({'provider': 'wind', 'module': 'updates', 'tool': 'stock_get_company_updates', 'arguments': {'windCode': entity}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
        if 'earnings' in mods:
            tasks.append({'provider': 'wind', 'module': 'earnings', 'tool': 'stock_get_company_earnings_estimate', 'arguments': {'windCode': entity}, 'evidence_kind': 'research_report', 'wind_tools': True})
        if 'profile' in mods:
            tasks.append({'provider': 'wind', 'module': 'profile', 'tool': 'stock_get_company_profile', 'arguments': {'windCode': entity}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
        if 'finance_analysis' in mods:
            tasks.append({'provider': 'wind', 'module': 'finance_analysis', 'tool': 'stock_get_company_finance_analysis', 'arguments': {'windCode': entity}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
        if 'reports' in mods:
            args: dict[str, Any] = {'documentType': 'rpp', 'startDate': sd, 'endDate': ed}
            if req.symbol:
                args['windCode'] = req.symbol
            else:
                args['keyword'] = entity
            tasks.append({'provider': 'wind', 'module': 'wind_reports', 'tool': 'general_search_documents', 'arguments': args, 'evidence_kind': 'research_report', 'wind_tools': True})
    if 'ifind' in providers:
        if 'summary' in mods:
            tasks.append({'provider': 'ifind', 'module': 'summary', 'tool': 'get_stock_summary', 'arguments': {'query': f'{entity} 最新基本面、估值与业绩摘要'}, 'evidence_kind': 'computed_query', 'wind_tools': False})
        if 'sections' in mods:
            q = req.question or f'{entity} 行业主营构成与近期经营重大事项'
            tasks.append({'provider': 'ifind', 'module': 'sections', 'tool': 'get_security_sections', 'arguments': {'market': 'A股', 'query': q}, 'evidence_kind': 'computed_query', 'wind_tools': False})
    if 'choice' in providers and 'news_views' in mods:
        q = req.question or f'{entity} 最新券商研报观点、评级变化、目标价与动态'
        tasks.append({'provider': 'choice', 'module': 'news_views', 'tool': 'mx_finance_search_news', 'arguments': {'query': q, 'size': 5}, 'evidence_kind': 'research_report', 'wind_tools': False})
    if 'tdx' in providers:
        if 'reports' in mods:
            code6 = req.symbol.split('.')[0] if req.symbol and '.' in req.symbol else None
            rargs: dict[str, Any] = {'bdate': sd, 'edate': ed, 'top_k': 5}
            if code6 and code6.isdigit():
                rargs['symbol'] = code6
            else:
                rargs['query'] = entity
            tasks.append({'provider': 'tdx', 'module': 'tdx_reports', 'tool': 'wenda_report_query', 'arguments': rargs, 'evidence_kind': 'research_report', 'wind_tools': False})
        if 'ai_listening' in mods and req.symbol:
            sc = _tdx_setcode_code(req.symbol)
            if sc:
                tasks.append({'provider': 'tdx', 'module': 'ai_listening', 'tool': 'tdx_ai_listening', 'arguments': {'setcode_code': sc, 'date': date.today().isoformat()}, 'evidence_kind': 'synthesized_brief', 'wind_tools': False})
    return tasks


def _plan_topic_brief(req: AskResearchRequest, providers: list[str]) -> list[dict[str, Any]]:
    topic = req.topic or req.question or ''
    topic_key = topic.casefold()
    sd, ed = _default_date_window(req.start_date, req.end_date, days=60)
    tasks: list[dict[str, Any]] = []

    if topic_key in _NARRATIVE_TOPICS:
        if 'wind' in providers:
            tasks.append({'provider': 'wind', 'module': 'market_narratives', 'tool': 'stock_get_market_narratives', 'arguments': {'limit': 8}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
            if req.question and req.question.casefold() not in _NARRATIVE_TOPICS:
                tasks.append({'provider': 'wind', 'module': 'narrative_detail', 'tool': 'stock_get_narrative_details', 'arguments': {'keyword': req.question}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
        if 'ifind' in providers:
            tasks.append({'provider': 'ifind', 'module': 'trending_news', 'tool': 'search_trending_news', 'arguments': {'time_scope': '24小时', 'size': 8}, 'evidence_kind': 'document_snippet', 'wind_tools': False})
        return tasks

    if topic_key in _ASSET_TOPICS:
        if 'wind' in providers:
            tasks.append({'provider': 'wind', 'module': 'asset_performance', 'tool': 'stock_get_asset_market_performance', 'arguments': {}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
            tasks.append({'provider': 'wind', 'module': 'market_realtime', 'tool': 'stock_get_market_realtime_analysis', 'arguments': {'marketType': '全球股票'}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
        if 'choice' in providers:
            tasks.append({'provider': 'choice', 'module': 'macro_views', 'tool': 'mx_finance_search_news', 'arguments': {'query': req.question or '全球大类资产配置 权益 债券 商品 策略观点', 'size': 5}, 'evidence_kind': 'research_report', 'wind_tools': False})
        return tasks

    # Industry / theme / regulatory topic
    q = req.question or topic
    if 'wind' in providers:
        tasks.append({'provider': 'wind', 'module': 'industry_research', 'tool': 'stock_get_industry_research', 'arguments': {'keyword': topic}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
        tasks.append({'provider': 'wind', 'module': 'wind_reports', 'tool': 'general_search_documents', 'arguments': {'documentType': 'rpp', 'keyword': topic, 'startDate': sd, 'endDate': ed}, 'evidence_kind': 'research_report', 'wind_tools': True})
    if 'choice' in providers:
        tasks.append({'provider': 'choice', 'module': 'choice_views', 'tool': 'mx_finance_search_news', 'arguments': {'query': f'{q} 行业研究 券商观点 投资逻辑', 'size': 5}, 'evidence_kind': 'research_report', 'wind_tools': False})
    if 'ifind' in providers:
        news_args: dict[str, Any] = {'query': q, 'time_start': sd, 'time_end': ed, 'size': 5}
        ev_kind = 'document_snippet'
        if req.data_source:
            news_args['data_source'] = req.data_source
            ev_kind = 'authoritative_news'
        tasks.append({'provider': 'ifind', 'module': 'ifind_news', 'tool': 'search_news', 'arguments': news_args, 'evidence_kind': ev_kind, 'wind_tools': False})
    if 'tdx' in providers:
        tasks.append({'provider': 'tdx', 'module': 'tdx_reports', 'tool': 'wenda_report_query', 'arguments': {'query': topic, 'bdate': sd, 'edate': ed, 'top_k': 5}, 'evidence_kind': 'research_report', 'wind_tools': False})
    return tasks


def _classify_question(question: str, symbol: str | None = None, data_source: str | None = None) -> str:
    q = question or ''
    if data_source or re.search(r'(证监会|央行|人民银行|金融监管|国务院|监管政策|官网)', q):
        return 'authoritative_news'
    if re.search(r'(公告|问询函|减持公告|定增预案|董事会决议|年报原文|中报原文)', q):
        return 'notice'
    if re.search(r'(研报|券商怎么看|评级|目标价|盈利预测|投资逻辑|行业观点|一致预期)', q):
        return 'report_or_view'
    if re.search(r'(新闻|资讯|快讯|热点|最近发生了什么|舆情|事件)', q):
        return 'news'
    if re.search(r'(GDP|CPI|PPI|PMI|社融|M2|利率|汇率|进出口|产量|销量|库存|开工率|碳酸锂|多晶硅|原油|宏观|EDB)', q, re.I):
        return 'macro'
    if re.search(r'(可转债|转债|信用债|国债|久期|凸性|纯债|转股溢价)', q) or (symbol and re.match(r'^(?:11\d{4}\.SH|12\d{4}\.SZ)$', symbol)):
        return 'bond'
    if re.search(r'(ETF|公募基金|基金经理|基金净值|重仓股)', q, re.I) or (symbol and re.match(r'^(?:5[1-8]\d{4}\.SH|15\d{4}\.SZ|\d{6}\.OF)$', symbol)):
        return 'fund'
    if re.search(r'(港股|恒生|0\d{4}\.HK)', q, re.I):
        return 'hk'
    if re.search(r'(美股|纳斯达克|标普|英伟达|苹果|特斯拉)', q, re.I):
        return 'us'
    if re.search(r'(对比|比较|增速|趋势|平均|汇总|合计|前\d+|排名|变化|加权)', q):
        return 'analytics'
    return 'general'


def _plan_fallback_qa(req: AskResearchRequest, providers: list[str]) -> list[dict[str, Any]]:
    q = req.question or ''
    if req.symbol and req.symbol not in q:
        q_with_sym = f'{req.symbol} {q}'
    else:
        q_with_sym = q
    intent = _classify_question(q, req.symbol, req.data_source)
    sd, ed = _default_date_window(req.start_date, req.end_date, days=90)
    tasks: list[dict[str, Any]] = []

    if 'wind' in providers:
        if intent == 'macro':
            wargs: dict[str, Any] = {'question': q}
            if req.start_date and req.end_date:
                wargs.update({'startDate': req.start_date, 'endDate': req.end_date})
            else:
                wargs['observation'] = 12
            tasks.append({'provider': 'wind', 'module': 'wind_edb', 'tool': 'economic_query_indicator_series', 'arguments': wargs, 'evidence_kind': 'computed_query', 'wind_tools': True})
        elif intent in ('news', 'notice', 'authoritative_news'):
            doc_types = ['3'] if intent == 'notice' else ['1']
            tasks.append({'provider': 'wind', 'module': 'wind_docs', 'tool': 'general_query_documents', 'arguments': {'question': q_with_sym, 'docType': doc_types, 'topK': 5}, 'evidence_kind': 'document_snippet', 'wind_tools': True})
        elif intent == 'report_or_view' and req.symbol:
            tasks.append({'provider': 'wind', 'module': 'wind_updates', 'tool': 'stock_get_company_updates', 'arguments': {'windCode': req.symbol}, 'evidence_kind': 'synthesized_brief', 'wind_tools': True})
            tasks.append({'provider': 'wind', 'module': 'wind_earnings', 'tool': 'stock_get_company_earnings_estimate', 'arguments': {'windCode': req.symbol}, 'evidence_kind': 'research_report', 'wind_tools': True})
        elif intent == 'analytics':
            tasks.append({'provider': 'wind', 'module': 'wind_analytics', 'tool': 'get_financial_data', 'arguments': {'question': q_with_sym}, 'evidence_kind': 'computed_query', 'wind_tools': True})
        else:
            tasks.append({'provider': 'wind', 'module': 'wind_general', 'tool': 'general_query_data', 'arguments': {'question': q_with_sym}, 'evidence_kind': 'computed_query', 'wind_tools': True})

    if 'choice' in providers:
        choice_map = {
            'macro': ('mx_macro_data', 'computed_query'),
            'notice': ('mx_finance_search_notice', 'document_snippet'),
            'news': ('mx_finance_search_news', 'document_snippet'),
            'authoritative_news': ('mx_finance_search_news', 'document_snippet'),
            'report_or_view': ('mx_finance_search_news', 'research_report'),
            'bond': ('mx_bond_finance_data', 'computed_query'),
            'fund': ('mx_fund_finance_data', 'computed_query'),
            'hk': ('mx_hk_finance_data', 'computed_query'),
            'us': ('mx_us_finance_data', 'computed_query'),
            'analytics': ('mx_ashare_finance_data', 'computed_query'),
            'general': ('mx_comprehensive_finance_data', 'computed_query'),
        }
        ctool, ckind = choice_map[intent]
        cargs: dict[str, Any] = {'query': q_with_sym}
        if ctool in ('mx_finance_search_news', 'mx_finance_search_notice'):
            cargs['size'] = 5
        tasks.append({'provider': 'choice', 'module': 'choice_qa', 'tool': ctool, 'arguments': cargs, 'evidence_kind': ckind, 'wind_tools': False})

    if 'ifind' in providers:
        if intent == 'macro':
            tasks.append({'provider': 'ifind', 'module': 'ifind_edb', 'tool': 'fetch_edb', 'arguments': {'query': q}, 'evidence_kind': 'computed_query', 'wind_tools': False})
        elif intent in ('news', 'authoritative_news'):
            nargs: dict[str, Any] = {'query': q_with_sym, 'time_start': sd, 'time_end': ed, 'size': 5}
            if req.data_source:
                nargs['data_source'] = req.data_source
            elif '证监会' in q:
                nargs['data_source'] = '中国证监会'
            tasks.append({'provider': 'ifind', 'module': 'ifind_news', 'tool': 'search_news', 'arguments': nargs, 'evidence_kind': 'authoritative_news' if nargs.get('data_source') else 'document_snippet', 'wind_tools': False})
        elif intent == 'notice':
            tasks.append({'provider': 'ifind', 'module': 'ifind_notice', 'tool': 'search_notice', 'arguments': {'query': q_with_sym, 'time_start': sd, 'time_end': ed, 'size': 5}, 'evidence_kind': 'document_snippet', 'wind_tools': False})
        elif intent == 'bond':
            tasks.append({'provider': 'ifind', 'module': 'ifind_bond', 'tool': 'bond_market_data', 'arguments': {'query': q_with_sym}, 'evidence_kind': 'computed_query', 'wind_tools': False})
        elif intent == 'fund':
            tasks.append({'provider': 'ifind', 'module': 'ifind_fund', 'tool': 'get_fund_market_performance', 'arguments': {'query': q_with_sym}, 'evidence_kind': 'computed_query', 'wind_tools': False})
        else:
            tasks.append({'provider': 'ifind', 'module': 'ifind_qa', 'tool': 'get_security_indicators', 'arguments': {'market': 'A股', 'query': q_with_sym}, 'evidence_kind': 'computed_query', 'wind_tools': False})

    if 'tdx' in providers:
        if intent == 'report_or_view':
            tasks.append({'provider': 'tdx', 'module': 'tdx_report', 'tool': 'wenda_report_query', 'arguments': {'query': q_with_sym, 'bdate': sd, 'edate': ed, 'top_k': 5}, 'evidence_kind': 'research_report', 'wind_tools': False})
        elif intent == 'notice':
            tasks.append({'provider': 'tdx', 'module': 'tdx_notice', 'tool': 'wenda_notice_query', 'arguments': {'query': q_with_sym, 'bdate': sd, 'edate': ed, 'top_k': 5}, 'evidence_kind': 'document_snippet', 'wind_tools': False})
        elif intent in ('news', 'authoritative_news'):
            tasks.append({'provider': 'tdx', 'module': 'tdx_news', 'tool': 'wenda_news_query', 'arguments': {'query': q_with_sym, 'bdate': sd, 'edate': ed, 'top_k': 5}, 'evidence_kind': 'document_snippet', 'wind_tools': False})
        elif intent not in ('macro',):
            rang = {'fund': 'JJ', 'hk': 'HK-GP'}.get(intent, 'AG')
            tasks.append({'provider': 'tdx', 'module': 'tdx_qa', 'tool': 'tdx_indicator_select', 'arguments': {'message': q_with_sym, 'rang': rang}, 'evidence_kind': 'computed_query', 'wind_tools': False})

    return tasks


async def _run_research_task(c: dict[str, Any], task: dict[str, Any], timeout: float) -> tuple[dict[str, Any], dict[str, Any]]:
    provider = task['provider']
    tool = task['tool']
    module = task['module']
    evidence_kind = task['evidence_kind']
    ok, reason = _provider_available(c, provider, require_wind_tools=bool(task.get('wind_tools')))
    if not ok:
        meta = {
            'provider': provider, 'module': module, 'tool': tool,
            'evidence_kind': evidence_kind, 'status': 'skipped', 'reason': reason,
            'elapsed_seconds': 0.0, 'full_chars': 0, 'truncated': False, 'preview': '',
        }
        return meta, {**meta, 'full_text': ''}

    tick = time.monotonic()
    try:
        raw = await _call_native(provider, tool, task['arguments'], timeout)
        elapsed = round(time.monotonic() - tick, 2)
        raw_text = _extract_raw_text(raw)
        parsed = _try_parse_json(raw_text)
        if _is_empty_vendor_text(raw_text, parsed):
            core.record(provider, True)
            meta = {
                'provider': provider, 'module': module, 'tool': tool,
                'evidence_kind': evidence_kind, 'status': 'empty',
                'elapsed_seconds': elapsed, 'full_chars': len(raw_text),
                'truncated': False, 'preview': '',
            }
            return meta, {**meta, 'full_text': raw_text}
        readable = _render_readable_text(provider, tool, raw_text, parsed)
        preview, truncated = _preview_text(readable, MAX_PREVIEW_CHARS)
        core.record(provider, True)
        meta = {
            'provider': provider, 'module': module, 'tool': tool,
            'evidence_kind': evidence_kind, 'status': 'ok',
            'elapsed_seconds': elapsed, 'full_chars': len(readable),
            'truncated': truncated, 'preview': preview,
        }
        return meta, {**meta, 'full_text': readable, 'raw_text': raw_text}
    except Exception as exc:
        elapsed = round(time.monotonic() - tick, 2)
        err = config.redact(str(exc) or '上游调用超时')
        core.record(provider, False, err)
        meta = {
            'provider': provider, 'module': module, 'tool': tool,
            'evidence_kind': evidence_kind, 'status': 'error', 'error': err,
            'elapsed_seconds': elapsed, 'full_chars': 0, 'truncated': False, 'preview': '',
        }
        return meta, {**meta, 'full_text': ''}


def _write_research_artifacts(rid: str, header: dict[str, Any], full_items: list[dict[str, Any]]) -> tuple[str, str]:
    folder = config.ROOT / 'local/results'
    folder.mkdir(parents=True, exist_ok=True)
    json_path = folder / f'{rid}.research.json'
    md_path = folder / f'{rid}.research.md'
    config.write_json(json_path, config.redact({'meta': header, 'sources': full_items}))
    md_parts = [
        f'# 投研直答结果（{header.get("mode")}）',
        '',
        f'- 请求：`{header.get("question") or header.get("topic") or header.get("symbol") or ""}`',
        f'- 时间：{header.get("generated_at")}',
        f'- 成功来源数：{header.get("succeeded_count")} / {header.get("total_tasks")}',
        '',
    ]
    for item in full_items:
        title = f'## [{item["provider"]}] {item["module"]} ({item["tool"]}) — {item["status"]} | {item["evidence_kind"]}'
        md_parts.append(title)
        md_parts.append('')
        if item.get('status') == 'ok':
            md_parts.append(str(item.get('full_text') or ''))
        elif item.get('error'):
            md_parts.append(f'> 错误：{item["error"]}')
        elif item.get('reason'):
            md_parts.append(f'> 跳过：{item["reason"]}')
        else:
            md_parts.append('> 无返回内容')
        md_parts.append('')
    config.atomic(md_path, config.redact('\n'.join(md_parts)))
    return str(json_path), str(md_path)


async def run_ask_research(req: AskResearchRequest) -> dict[str, Any]:
    started = time.monotonic()
    c = config.load()
    providers = list(req.providers or ['wind', 'choice', 'ifind', 'tdx'])

    if req.mode == 'company_brief':
        tasks = _plan_company_brief(req, providers)
    elif req.mode == 'topic_brief':
        tasks = _plan_topic_brief(req, providers)
    else:
        tasks = _plan_fallback_qa(req, providers)

    pairs = await asyncio.gather(*(_run_research_task(c, t, float(req.per_provider_timeout)) for t in tasks))
    previews = [p[0] for p in pairs]
    full_items = [p[1] for p in pairs]

    succeeded = [x for x in previews if x['status'] == 'ok']
    rid = uuid.uuid4().hex
    header = {
        'id': rid,
        'mode': req.mode,
        'question': req.question,
        'symbol': req.symbol,
        'topic': req.topic,
        'data_source': req.data_source,
        'generated_at': core.now(),
        'succeeded_count': len(succeeded),
        'total_tasks': len(tasks),
    }
    result_path, markdown_path = _write_research_artifacts(rid, header, full_items)
    any_truncated = any(x.get('truncated') for x in previews)

    return config.redact({
        'id': rid,
        'dataset': 'research_' + req.mode,
        'status': 'success' if succeeded else ('empty' if any(x['status'] == 'empty' for x in previews) else 'failed'),
        'mode': req.mode,
        'symbol': req.symbol,
        'topic': req.topic,
        'question': req.question,
        'result_path': result_path,
        'markdown_path': markdown_path,
        'any_truncated': any_truncated,
        'preview_notice': (
            f'部分来源正文超过 {MAX_PREVIEW_CHARS} 字已截断；完整未截断正文请读取 markdown_path 或 result_path。'
            if any_truncated else '全部返回内容已在下方完整展示，同时已落盘至 markdown_path / result_path。'
        ),
        'succeeded_count': len(succeeded),
        'total_tasks': len(tasks),
        'elapsed_seconds': round(time.monotonic() - started, 2),
        'sources': previews,
        'notes': [
            '本接口返回上游 MCP 独立研究口径（合成简报、研报摘要、语义计算或权威资讯片段），不替代严格结构化定量取数。',
            '每个来源已标注 evidence_kind；引用上游合成简报（synthesized_brief）中的关键财务或行情数值做定量结论前，建议核对结构化数据工具。',
        ],
    })


async def ask_research(
    question: str | None = None,
    mode: str = 'auto',
    symbol: str | None = None,
    topic: str | None = None,
    providers: list[str] | None = None,
    modules: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    data_source: str | None = None,
    per_provider_timeout: int = 30,
) -> dict[str, Any]:
    return await run_ask_research(AskResearchRequest(
        question=question,
        mode=mode,
        symbol=symbol,
        topic=topic,
        providers=providers,
        modules=modules,
        start_date=start_date,
        end_date=end_date,
        data_source=data_source,
        per_provider_timeout=per_provider_timeout,
    ))


# ---------------------------------------------------------------------------
# 2. screen_securities: Multi-source natural-language screening
# ---------------------------------------------------------------------------

class ScreenSecuritiesRequest(BaseModel):
    query: str = Field(min_length=1, max_length=400)
    scope: ScreenScope = 'stock'
    providers: list[McpProvider] | None = None
    limit: int = Field(default=30, ge=1, le=200)
    per_provider_timeout: int = Field(default=25, ge=5, le=90)

    @model_validator(mode='after')
    def valid(self):
        self.query = self.query.strip()
        if not self.query:
            raise ValueError('筛选条件 query 不能为空')
        if self.providers is not None:
            self.providers = list(dict.fromkeys(self.providers))
        return self


def _extract_symbol_from_row(row: dict[str, Any]) -> str | None:
    for key in ('symbol', 'code', 'ts_code', 'windCode', 'sec_code', '证券代码', '股票代码', '基金代码', '债券代码', '代码', 'Wind代码'):
        val = row.get(key)
        if val is None or val == '':
            continue
        s = str(val).strip().upper()
        if not s:
            continue
        norm = normalize_symbol(s)
        if norm:
            return norm
        if re.fullmatch(r'[A-Z0-9]{1,10}\.(?:HK|US|OF|SH|SZ|BJ|CSI)', s):
            return s
        return s
    return None


def _plan_screen_task(provider: str, req: ScreenSecuritiesRequest) -> dict[str, Any] | None:
    if provider == 'wind':
        if req.scope in ('stock', 'hk_stock', 'us_stock'):
            return {'provider': 'wind', 'tool': 'stock_screener', 'arguments': {'question': req.query}, 'wind_tools': True}
        if req.scope in ('fund', 'etf'):
            return {'provider': 'wind', 'tool': 'fund_screener', 'arguments': {'query': req.query}, 'wind_tools': True}
        return None
    if provider == 'choice':
        return {'provider': 'choice', 'tool': 'mx_stocks_screener', 'arguments': {'query': req.query}, 'wind_tools': False}
    if provider == 'ifind':
        if req.scope in ('fund', 'etf'):
            return {'provider': 'ifind', 'tool': 'search_funds', 'arguments': {'query': req.query}, 'wind_tools': False}
        if req.scope in ('stock', 'hk_stock', 'us_stock'):
            return {'provider': 'ifind', 'tool': 'search_securities', 'arguments': {'market': '股票', 'query': req.query}, 'wind_tools': False}
        return None
    if provider == 'tdx':
        rang_map = {'stock': 'AG', 'fund': 'JJ', 'etf': 'JJ', 'index': 'ZS', 'hk_stock': 'HK-GP'}
        rang = rang_map.get(req.scope)
        if not rang:
            return None
        return {'provider': 'tdx', 'tool': 'tdx_screener', 'arguments': {'message': req.query, 'rang': rang, 'pageNo': 1, 'pageSize': min(req.limit, 50)}, 'wind_tools': False}
    return None


def _parse_markdown_table(text: str, provider: str, tool: str) -> list[dict[str, Any]]:
    """Parse standard GitHub-style markdown pipe tables (e.g. TDX screener / iFinD)."""
    lines = [ln.strip() for ln in (text or '').splitlines()]
    out: list[dict[str, Any]] = []
    i = 0
    while i + 2 < len(lines):
        if lines[i].startswith('|') and lines[i + 1].startswith('|') and re.fullmatch(r'[\|\s:\-]+', lines[i + 1]):
            headers = [h.strip() for h in lines[i].strip('|').split('|')]
            j = i + 2
            while j < len(lines) and lines[j].startswith('|'):
                vals = [v.strip() for v in lines[j].strip('|').split('|')]
                if len(vals) >= 2:
                    d = dict(zip(headers, vals))
                    sym = _extract_symbol_from_row(d)
                    if sym:
                        d.setdefault('symbol', sym)
                    d['_provider'] = provider
                    d['_tool'] = tool
                    out.append(d)
                j += 1
            if out:
                return out
            i = j
        else:
            i += 1
    return out


def _parse_screen_rows(raw: Any, raw_text: str, provider: str, tool: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # First try gateway's battle-tested tables() parser
    try:
        for row, _units in tables(raw):
            if isinstance(row, dict) and row:
                clean = dict(row)
                sym = _extract_symbol_from_row(clean)
                if sym:
                    clean.setdefault('symbol', sym)
                clean['_provider'] = provider
                clean['_tool'] = tool
                rows.append(clean)
    except Exception:
        pass
    if rows:
        return rows
    # Next try Markdown pipe tables (TDX screener, iFinD markdown responses)
    md_rows = _parse_markdown_table(raw_text, provider, tool)
    if md_rows:
        return md_rows
    # Fallback: parse Choice {data:[{columns,items}]}, Wind {columnNames,rows} / {data:{data:[{columns,rows}]}}, or list[dict]
    parsed = _try_parse_json(raw_text)
    blocks: list[tuple[list[str], list[list[Any]]]] = []
    if isinstance(parsed, dict):
        if isinstance(parsed.get('columnNames'), list) and isinstance(parsed.get('rows'), list):
            blocks.append(([str(c) for c in parsed['columnNames']], parsed['rows']))
        elif isinstance(parsed.get('columns'), list) and isinstance(parsed.get('rows'), list):
            cols = [str(c.get('name') if isinstance(c, dict) else c) for c in parsed['columns']]
            blocks.append((cols, parsed['rows']))
        elif isinstance(parsed.get('data'), list) and parsed['data']:
            blk = parsed['data'][0]
            if isinstance(blk, dict) and isinstance(blk.get('columns'), list) and isinstance(blk.get('items'), list):
                blocks.append(([str(c) for c in blk['columns']], blk['items']))
        elif isinstance(parsed.get('data'), dict) and isinstance(parsed['data'].get('data'), list):
            for blk in parsed['data']['data']:
                if isinstance(blk, dict) and isinstance(blk.get('columns'), list) and isinstance(blk.get('rows'), list):
                    cols = [str(c.get('name') if isinstance(c, dict) else c) for c in blk['columns']]
                    blocks.append((cols, blk['rows']))
    for cols, items in blocks:
        for item in items:
            if not isinstance(item, list):
                continue
            d = dict(zip(cols, item))
            sym = _extract_symbol_from_row(d)
            if sym:
                d.setdefault('symbol', sym)
            d['_provider'] = provider
            d['_tool'] = tool
            rows.append(d)
    if not rows and isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                d = dict(item)
                sym = _extract_symbol_from_row(d)
                if sym:
                    d.setdefault('symbol', sym)
                d['_provider'] = provider
                d['_tool'] = tool
                rows.append(d)
    return rows


async def _run_screen_provider(c: dict[str, Any], provider: str, req: ScreenSecuritiesRequest) -> dict[str, Any]:
    task = _plan_screen_task(provider, req)
    if not task:
        return {'provider': provider, 'status': 'skipped', 'reason': f'{provider} 筛选器暂不支持 scope={req.scope}', 'matched_symbols': [], 'row_count': 0, 'rows': []}
    ok, reason = _provider_available(c, provider, require_wind_tools=bool(task.get('wind_tools')))
    if not ok:
        return {'provider': provider, 'tool': task['tool'], 'status': 'skipped', 'reason': reason, 'matched_symbols': [], 'row_count': 0, 'rows': []}
    tick = time.monotonic()
    try:
        raw = await _call_native(provider, task['tool'], task['arguments'], float(req.per_provider_timeout))
        elapsed = round(time.monotonic() - tick, 2)
        raw_text = _extract_raw_text(raw)
        rows = _parse_screen_rows(raw, raw_text, provider, task['tool'])[:req.limit]
        symbols = list(dict.fromkeys(r['symbol'] for r in rows if r.get('symbol')))
        if not symbols and raw_text:
            symbols = list(dict.fromkeys(m.upper() for m in _SYMBOL_IN_TEXT_RE.findall(raw_text)))[:req.limit]
        core.record(provider, True)
        preview_txt, truncated = _preview_text(raw_text, 900) if not rows else ('', False)
        return {
            'provider': provider,
            'tool': task['tool'],
            'status': 'ok' if (rows or symbols) else 'empty',
            'evidence_kind': 'screener',
            'elapsed_seconds': elapsed,
            'row_count': len(rows),
            'matched_symbols': symbols,
            'rows': rows,
            'text_preview': preview_txt if not rows else None,
            'truncated': truncated,
        }
    except Exception as exc:
        elapsed = round(time.monotonic() - tick, 2)
        err = config.redact(str(exc) or '筛选调用超时')
        core.record(provider, False, err)
        return {'provider': provider, 'tool': task['tool'], 'status': 'error', 'error': err, 'elapsed_seconds': elapsed, 'matched_symbols': [], 'row_count': 0, 'rows': []}


async def run_screen_securities(req: ScreenSecuritiesRequest) -> dict[str, Any]:
    started = time.monotonic()
    c = config.load()
    providers = list(req.providers or ['choice', 'wind', 'ifind', 'tdx'])
    results = await asyncio.gather(*(_run_screen_provider(c, p, req) for p in providers))

    # Cross-source consensus calculation
    sym_providers: dict[str, list[str]] = {}
    all_rows: list[dict[str, Any]] = []
    for res in results:
        if res['status'] == 'ok':
            for sym in res['matched_symbols']:
                sym_providers.setdefault(sym, []).append(res['provider'])
            all_rows.extend(res['rows'])

    consensus = [
        {'symbol': sym, 'providers': provs, 'count': len(provs)}
        for sym, provs in sorted(sym_providers.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(provs) >= 2
    ]

    rid = uuid.uuid4().hex
    folder = config.ROOT / 'local/results'
    folder.mkdir(parents=True, exist_ok=True)
    result_path = folder / f'{rid}.screen.json'
    config.write_json(result_path, config.redact({
        'query': req.query, 'scope': req.scope, 'consensus': consensus, 'sources': results,
    }))

    csv_path = None
    full_row_count = len(all_rows)
    full_col_count = 0
    if all_rows:
        csv_file = folder / f'{rid}.csv'
        _, desc = write_csv_and_describe(all_rows, csv_file)
        csv_path = str(csv_file)
        full_col_count = desc.get('col_count', 0)

    # Compact per-source summaries for MCP payload
    source_summaries = []
    shown_total_rows = 0
    for res in results:
        rows = res.get('rows') or []
        shown_rows, shown_cols, total_cols = preview_rows_within_budget(rows, max_rows=10, max_cols=12) if rows else ([], 0, 0)
        shown_total_rows += len(shown_rows)
        entry = {
            'provider': res['provider'],
            'tool': res.get('tool'),
            'status': res['status'],
            'evidence_kind': 'screener',
            'elapsed_seconds': res.get('elapsed_seconds', 0.0),
            'row_count': res.get('row_count', 0),
            'matched_symbols': res.get('matched_symbols', [])[:req.limit],
            'preview_rows': shown_rows,
            'preview_col_count': shown_cols,
            'total_col_count': total_cols,
        }
        if res.get('error'):
            entry['error'] = res['error']
        if res.get('reason'):
            entry['reason'] = res['reason']
        if res.get('text_preview'):
            entry['text_preview'] = res['text_preview']
        source_summaries.append(entry)

    succeeded = [r for r in results if r['status'] == 'ok']
    return config.redact({
        'id': rid,
        'dataset': 'screen_securities',
        'status': 'success' if succeeded else ('empty' if any(r['status'] == 'empty' for r in results) else 'failed'),
        'query': req.query,
        'scope': req.scope,
        'csv_path': csv_path,
        'result_path': str(result_path),
        'full_row_count': full_row_count,
        'full_col_count': full_col_count,
        'preview_notice': preview_notice(shown_total_rows, full_row_count, csv_path, shown_cols=min(full_col_count, 12), total_cols=full_col_count) if csv_path else None,
        'consensus_symbols': consensus[:req.limit],
        'unique_symbol_count': len(sym_providers),
        'succeeded_providers': [r['provider'] for r in succeeded],
        'elapsed_seconds': round(time.monotonic() - started, 2),
        'sources': source_summaries,
        'notes': [
            '自然语言选股由各上游厂商引擎各自解析执行，不同来源指标口径与更新时点可能存在差异。',
            '当多家来源同时成功时，consensus_symbols 给出至少 2 家共同命中的标的，便于交叉验证。',
        ],
    })


async def screen_securities(
    query: str,
    scope: str = 'stock',
    providers: list[str] | None = None,
    limit: int = 30,
    per_provider_timeout: int = 25,
) -> dict[str, Any]:
    return await run_screen_securities(ScreenSecuritiesRequest(
        query=query,
        scope=scope,
        providers=providers,
        limit=limit,
        per_provider_timeout=per_provider_timeout,
    ))


# ---------------------------------------------------------------------------
# 3. mcp_native_invoke: Read-only escape hatch for core 4 MCP providers
# ---------------------------------------------------------------------------

class NativeInvokeRequest(BaseModel):
    provider: McpProvider
    action: Literal['catalog', 'search', 'invoke'] = 'invoke'
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None
    query: str | None = Field(default=None, max_length=400)
    top_k: int = Field(default=8, ge=1, le=20)
    timeout: int = Field(default=35, ge=5, le=90)

    @model_validator(mode='after')
    def valid(self):
        self.tool_name = (self.tool_name or '').strip() or None
        self.query = (self.query or '').strip() or None
        if self.action == 'search' and not self.query:
            raise ValueError('action=search 必须提供 query 关键词')
        if self.action == 'invoke' and not self.tool_name:
            raise ValueError('action=invoke 必须提供 tool_name')
        return self


def _filter_readonly_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tools:
        name = str(t.get('name') or '')
        if not name or name in BLOCKED_NATIVE_TOOLS or _MUTATING_TOOL_RE.search(name):
            continue
        props = list(((t.get('inputSchema') or {}).get('properties') or {}).keys())
        req = list((t.get('inputSchema') or {}).get('required') or [])
        out.append({
            'name': name,
            'description': str(t.get('description') or '').strip()[:300],
            'required': req,
            'parameters': props[:20],
        })
    return out


async def run_mcp_native_invoke(req: NativeInvokeRequest) -> dict[str, Any]:
    c = config.load()
    prov = req.provider

    if req.action == 'catalog':
        tools, err = await ensure_tools(prov, refresh=False)
        ro_tools = _filter_readonly_tools(tools)
        payload: dict[str, Any] = {
            'provider': prov,
            'action': 'catalog',
            'status': 'success',
            'count': len(ro_tools),
            'tools': ro_tools,
        }
        if err:
            payload['warning'] = err
        if prov == 'wind':
            payload['wind_tools_configured'] = _wind_tools_configured(c['providers']['wind'])
            payload['wind_tools_catalog'] = WIND_TOOLS_CATALOG
            payload['wind_tools_count'] = len(WIND_TOOLS_CATALOG)
            payload['note'] = (
                'Wind 全域工具（wind_tools_catalog 中全部及更多 60+ 工具）可直接用 '
                'action="invoke" 传 tool_name 调用，网关自动包装为 market_call_tool；'
                '不确定参数时先用 action="search", query="..." 查精确参数 schema。'
            )
        return config.redact(payload)

    if req.action == 'search':
        if prov == 'wind':
            ok, reason = _provider_available(c, 'wind', require_wind_tools=True)
            if not ok:
                raise ValueError(reason or 'Wind 全域工具不可用')
            tick = time.monotonic()
            raw = await _call_native('wind', 'market_search_tools', {'question': req.query, 'topK': req.top_k}, float(req.timeout))
            raw_text = _extract_raw_text(raw)
            parsed = _try_parse_json(raw_text)
            matches = []
            if isinstance(parsed, dict) and isinstance(parsed.get('rows'), list):
                for row in parsed['rows']:
                    if not isinstance(row, list) or len(row) < 4:
                        continue
                    tname = str(row[0])
                    if tname in BLOCKED_NATIVE_TOOLS or _MUTATING_TOOL_RE.search(tname):
                        continue
                    matches.append({
                        'tool_name': tname,
                        'domain': row[1],
                        'score': row[2],
                        'description': str(row[3])[:300],
                        'input_schema': row[4] if len(row) > 4 else {},
                    })
            return config.redact({
                'provider': 'wind',
                'action': 'search',
                'query': req.query,
                'status': 'success',
                'count': len(matches),
                'matches': matches,
                'elapsed_seconds': round(time.monotonic() - tick, 2),
                'next_step': '选中 tool_name 后按 input_schema 填 arguments，调用 mcp_native_invoke(provider="wind", action="invoke", tool_name=..., arguments={...})。',
            })
        tools, err = await ensure_tools(prov, refresh=False)
        ro_tools = _filter_readonly_tools(tools)
        q_lower = (req.query or '').casefold()
        terms = [t for t in re.split(r'[\s,，、]+', q_lower) if t]
        scored = []
        for t in ro_tools:
            blob = (t['name'] + ' ' + t['description'] + ' ' + ' '.join(t['parameters'])).casefold()
            score = sum(2 if term in t['name'].casefold() else 1 for term in terms if term in blob)
            if score > 0:
                scored.append((score, t))
        scored.sort(key=lambda x: -x[0])
        matches = [t for _, t in scored[:req.top_k]]
        return config.redact({
            'provider': prov,
            'action': 'search',
            'query': req.query,
            'status': 'success',
            'count': len(matches),
            'matches': matches,
            'warning': err,
        })

    # action == 'invoke'
    tool_name = req.tool_name or ''
    need_wind_tools = prov == 'wind' and tool_name not in WIND_STOCK_DATA_TOOLS
    ok, reason = _provider_available(c, prov, require_wind_tools=need_wind_tools)
    if not ok:
        raise ValueError(reason or f'{prov} 来源不可用')

    assert_native_tool_allowed(prov, tool_name, req.arguments)
    tick = time.monotonic()
    raw = await _call_native(prov, tool_name, req.arguments or {}, float(req.timeout))
    elapsed = round(time.monotonic() - tick, 2)
    core.record(prov, True)

    raw_text = _extract_raw_text(raw)
    parsed = _try_parse_json(raw_text)
    readable = _render_readable_text(prov, tool_name, raw_text, parsed)
    preview, truncated = _preview_text(readable, MAX_NATIVE_PREVIEW_CHARS)

    rid = uuid.uuid4().hex
    folder = config.ROOT / 'local/results'
    folder.mkdir(parents=True, exist_ok=True)
    result_path = folder / f'{rid}.native.json'
    config.write_json(result_path, config.redact({
        'provider': prov,
        'tool_name': tool_name,
        'arguments': req.arguments or {},
        'elapsed_seconds': elapsed,
        'parsed': parsed,
        'readable_text': readable,
        'raw_text': raw_text,
    }))
    markdown_path = None
    if len(readable) > MAX_NATIVE_PREVIEW_CHARS:
        md_file = folder / f'{rid}.native.md'
        config.atomic(md_file, config.redact(readable))
        markdown_path = str(md_file)

    return config.redact({
        'id': rid,
        'provider': prov,
        'action': 'invoke',
        'tool_name': tool_name,
        'evidence_kind': 'native_raw',
        'status': 'empty' if _is_empty_vendor_text(raw_text, parsed) else 'success',
        'elapsed_seconds': elapsed,
        'full_chars': len(readable),
        'truncated': truncated,
        'result_path': str(result_path),
        'markdown_path': markdown_path,
        'preview': preview,
        'preview_notice': (
            f'返回超过 {MAX_NATIVE_PREVIEW_CHARS} 字已截断，完整内容见 markdown_path / result_path。'
            if truncated else '完整内容已展示并落盘至 result_path。'
        ),
    })


async def mcp_native_invoke(
    provider: str,
    action: str = 'invoke',
    tool_name: str | None = None,
    arguments: dict[str, Any] | None = None,
    query: str | None = None,
    top_k: int = 8,
    timeout: int = 35,
) -> dict[str, Any]:
    return await run_mcp_native_invoke(NativeInvokeRequest(
        provider=provider,
        action=action,
        tool_name=tool_name,
        arguments=arguments,
        query=query,
        top_k=top_k,
        timeout=timeout,
    ))
