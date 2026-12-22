"""Unified multi-provider field explorer (Probe -> Agent/User Judge -> Multi-Source Save).

Replaces brittle regex-based auto-validation with:
1. `explore_field`: Direct, non-blocking, controlled-concurrency probe across ALL enabled
   providers (4 MCPs + Tushare Pro SDK catalog + AKShare local SDK catalog), never re-checking
   the dictionary or short-circuiting on similar fields.
2. `save_explored_field`: Evidence-anchored multi-source declarative persistence into
   `local/user_dictionary.json`, enabling cross-source fill on subsequent regular queries.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from . import config, core, dictionary
from .generic_data import (
    cached_tools,
    ensure_tools,
    market_tool_score,
    relevance,
    runnable,
)
from .coverage import requested_explore_fields
from .index_series import (
    align_index_identities,
    drop_cloned_index_base_row,
    looks_like_price_request,
    queried_identity,
)
from .market_provider import (
    IDENTITY_COLUMNS,
    INDEX_SYMBOL_RE,
    STOCK_SYMBOL_RE,
    VENDOR_INDEX_BODY_RE,
    VENDOR_INDEX_SUFFIX_ALT,
    is_cb_symbol,
    is_etf_symbol,
    is_index_symbol,
    is_vendor_index_symbol,
    normalize_symbol,
    symbol_body,
)
from .panel import PANEL_DEFAULT_ROUTE
from .parsing import choice_identity, cn_today_iso, explode_wide_symbol_columns, json_objects, norm_date, normalize_exploration_rows, tables
from .sdk_catalog import (
    build_akshare_params,
    build_tushare_params,
    load_akshare_catalog,
    load_tushare_catalog,
    search_sdk_candidates,
    tushare_api_for_index_symbols,
    tushare_override_entry,
)
from .tabular import describe_rows, preview_notice, write_csv_and_describe

Scope = Literal['stock', 'convertible_bond', 'etf', 'index']


def _iso(value):
    if value and date.fromisoformat(value).isoformat() != value:
        raise ValueError('日期使用 YYYY-MM-DD')
    return value


WIND_KLINE_TOOL = 'get_stock_kline'
WIND_PRICE_MISMATCH_TOOLS = frozenset({'get_risk_metrics', 'get_stock_fundamentals'})
_WIND_INDEX_RE = re.compile(r'^\d{6,8}\.WI$')
_DAILY_PRICE_KLINE_RE = re.compile(
    r'日线|K\s*线|kline|OHLC|ohlc|开高低收|'
    r'开盘价|收盘价|最高价|最低价|'
    r'成交量|成交额|成交金额|'
    r'历史行情|每日收盘|每日行情',
    re.I,
)
_VALUATION_ONLY_RE = re.compile(r'市盈率|市净率|市销率|PE_?TTM|PB_?LF|PS_?TTM|股息率', re.I)
_OHLC_OR_VOLUME_RE = re.compile(
    r'日线|K\s*线|kline|OHLC|ohlc|开高低收|'
    r'开盘价|收盘价|最高价|最低价|成交量|成交额|成交金额',
    re.I,
)
# Index-name asks with an SH/SZ/BJ stock code and no explicit suffix in the text.
_INDEX_HINT_RE = re.compile(r'指数|中证')
# Explicit suffixes only — never a bare 6-digit code (that would invent SH/SZ).
_EXPLICIT_CODE_IN_TEXT_RE = re.compile(
    r'(?i)(?<![A-Z0-9])('
    r'\d{6,8}\.WI|'
    r'\d{6}\.(?:CSI|SH|SZ|BJ)|'
    rf'{VENDOR_INDEX_BODY_RE}\.(?:{VENDOR_INDEX_SUFFIX_ALT})'
    r')(?![A-Z0-9])'
)


def _is_fund_like(sym: str) -> bool:
    return bool(re.fullmatch(r'\d{6}\.OF', sym) or re.fullmatch(r'16\d{4}\.SZ', sym) or is_etf_symbol(sym))


def _is_wind_index_symbol(sym: str) -> bool:
    return bool(_WIND_INDEX_RE.fullmatch(str(sym or '').strip().upper()))


def _explore_symbol_kind(sym: str) -> Scope:
    if is_index_symbol(sym) or _is_wind_index_symbol(sym):
        return 'index'
    if is_cb_symbol(sym):
        return 'convertible_bond'
    if _is_fund_like(sym):
        return 'etf'
    return 'stock'


def is_daily_price_kline_request(text: str) -> bool:
    """True for daily prices / OHLC / volume / kline — not PE/PB/PS or risk metrics."""
    source = str(text or '')
    if not _DAILY_PRICE_KLINE_RE.search(source):
        return False
    if _VALUATION_ONLY_RE.search(source) and not _OHLC_OR_VOLUME_RE.search(source):
        return False
    return True


def _explicit_codes_in_text(text: str) -> list[str]:
    """Pull already-suffixed codes out of request text. Never invent a suffix."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _EXPLICIT_CODE_IN_TEXT_RE.finditer(str(text or '')):
        try:
            code = _normalize_explore_symbol(match.group(1))
        except ValueError:
            continue
        if code not in seen:
            seen.add(code)
            found.append(code)
    return found


def _normalize_explore_symbol(raw: str) -> str:
    s = str(raw or '').strip().upper()
    if re.fullmatch(r'\d{6}\.OF', s):
        return s
    if _is_wind_index_symbol(s):
        return s
    if re.fullmatch(INDEX_SYMBOL_RE, s):
        norm = normalize_symbol(s)
        if norm != s:
            raise ValueError(f'证券代码格式不正确：{raw}')
        return s
    norm = normalize_symbol(s)
    if not norm or not re.fullmatch(STOCK_SYMBOL_RE, norm):
        raise ValueError(f'证券代码格式不正确：{raw}')
    if s.endswith('.CSI') or ('.CSI' in s and not re.fullmatch(STOCK_SYMBOL_RE, s)):
        raise ValueError(f'证券代码格式不正确：{raw}；中证指数请保留 .CSI，不要改写成 SH/SZ/BJ')
    return norm


def _infer_scope(symbol: str | None, symbols: list[str] | None, scope: Scope | None) -> Scope:
    sample = symbol or (symbols[0] if symbols else None)
    if sample:
        inferred = _explore_symbol_kind(sample)
        if symbols:
            kinds = {_explore_symbol_kind(s) for s in symbols}
            if len(kinds) > 1:
                raise ValueError('同一请求不能混用指数、股票、转债或 ETF 代码；请拆开查询')
        if scope and scope != inferred:
            raise ValueError(f'证券代码 {sample} 与 scope={scope} 不一致')
        return inferred
    return scope or 'stock'


CHOICE_OUTPUT_ROW_BUDGET = 240
CHOICE_MAX_CHUNK_SYMBOLS = 40
CHOICE_MAX_WIDE_SYMBOL_COLUMNS = 11
CHOICE_MAX_CONCURRENCY = 5
CHOICE_MAX_ISOLATION_CALLS = 40
TUSHARE_PROBE_ROW_CAP = 6000
TUSHARE_UPSTREAM_ROW_CAPS = (2000, 3000, 5000, 6000, 10000)
SDK_ROW_DATE_KEYS = (
    'trade_date', 'date', '日期', '交易日期', '数据日期',
    'start_date', 'ann_date', 'end_date',
)
TUSHARE_NATIVE_UNITS = {
    'cb_daily': {'amount': '万元'},
    'daily_basic': {'total_mv': '万元', 'circ_mv': '万元'},
}


class ExploreFieldRequest(BaseModel):
    request: str = Field(
        min_length=1,
        max_length=300,
        description='自然语言需求描述，最多 300 字符。批量代码必须放 symbols 数组，不要写进 request。',
    )
    symbol: str | None = None
    symbols: list[str] | None = None
    scope: Scope | None = None
    date: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    period: str | None = None
    providers: list[str] | None = None
    tool_overrides: dict[str, str] | None = None
    stop_on_first: bool = False
    per_provider_timeout: int = Field(default=25, ge=5, le=90)

    @model_validator(mode='after')
    def valid(self):
        self.request = self.request.strip()
        if not self.request:
            raise ValueError('请描述要探索的指标或数据需求')
        if self.symbol and self.symbols:
            raise ValueError('symbol 与 symbols 请二选一')
        if self.symbol:
            self.symbol = _normalize_explore_symbol(self.symbol)
        if self.symbols is not None:
            if not self.symbols:
                raise ValueError('symbols 不能为空数组；省略 symbol/symbols 表示全市场探索')
            cleaned = []
            for s in self.symbols:
                norm = _normalize_explore_symbol(s)
                if norm not in cleaned:
                    cleaned.append(norm)
            self.symbols = cleaned
        self.scope = _infer_scope(self.symbol, self.symbols, self.scope)
        for v in (self.date, self.start_date, self.end_date, self.period):
            _iso(v)
        if bool(self.start_date) != bool(self.end_date):
            raise ValueError('start_date 与 end_date 须成对提供')
        if self.start_date and self.start_date > self.end_date:
            raise ValueError('开始日期不能晚于结束日期')
        if self.providers is not None:
            bad = [p for p in self.providers if p not in config.PROVIDERS]
            if bad:
                raise ValueError(f'未知数据源：{", ".join(bad)}')
            self.providers = list(dict.fromkeys(self.providers))
        return self


class ExploredSourceBinding(BaseModel):
    provider: Literal['tushare', 'akshare', 'wind', 'ifind', 'tdx', 'choice']
    tool: str = Field(min_length=1, max_length=80)
    columns: list[str] = Field(min_length=1)
    source_unit: str = ''
    multiplier: float = 1.0
    prompt: str | None = None
    note: str = ''


class SaveExploredFieldRequest(BaseModel):
    exploration_id: str = Field(pattern=r'^exp_[a-f0-9]{16}$')
    kind: Literal['metric', 'records'] = 'metric'
    dataset: Literal['daily_prices', 'valuations', 'financials', 'basic_info', 'cb_basic', 'cb_daily', 'cb_clauses', 'etf_basic', 'etf_daily'] | None = None
    field_id: str | None = None
    label: str = Field(min_length=1, max_length=100)
    unit: str = Field(default='未注明', max_length=40)
    description: str = Field(default='', max_length=400)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    sources: list[ExploredSourceBinding] = Field(min_length=1)

    @model_validator(mode='after')
    def valid(self):
        if self.kind == 'metric':
            if not self.dataset:
                raise ValueError('保存数值指标 (kind=metric) 必须指定 dataset')
            if not self.field_id or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', self.field_id):
                raise ValueError('field_id 须为小写英文字母开头，仅含小写字母、数字和下划线')
            if self.field_id in {'symbol', 'date'}:
                raise ValueError('field_id 不能为保留字 symbol 或 date')
        if not self.description:
            self.description = f'{self.label}（通过 explore_field 探索入库）'
        return self


def _query_mode(req: ExploreFieldRequest) -> Literal['single', 'batch', 'market']:
    """Routing mode: omitted symbol/symbols is still all-market (do not infer from request text)."""
    if req.symbol:
        return 'single'
    if req.symbols:
        return 'batch'
    return 'market'


def _truncation_query_mode(
    req: ExploreFieldRequest,
    desc: dict | None = None,
    queried_symbols: list[str] | None = None,
) -> Literal['single', 'batch', 'market']:
    """Mode for silent all-market truncation detection only.

    Routing still uses `_query_mode`. If the caller omitted symbol/symbols but the
    request text names explicit securities and the gateway actually queried them,
    treat one name as single and several as a batch.
    """
    if req.symbol:
        return 'single'
    if req.symbols:
        return 'batch'
    named = _explicit_codes_in_text(req.request)
    if not named:
        return 'market'
    queried = [s for s in (queried_symbols or []) if s]
    if queried:
        hit = [s for s in named if s in set(queried)]
        if not hit:
            return 'market'
        return 'single' if len(hit) == 1 else 'batch'
    uniq = (desc or {}).get('unique_symbols') or 0
    if uniq <= 0 or uniq > len(named):
        return 'market'
    return 'single' if len(named) == 1 else 'batch'


def _resolve_route(c: dict, req: ExploreFieldRequest) -> list[str]:
    if req.providers:
        return list(req.providers)
    mode = _query_mode(req)
    if mode == 'single':
        base = list(c.get('global_route') or config.PROVIDERS)
    else:
        base = list((c.get('market') or {}).get('panel_route') or PANEL_DEFAULT_ROUTE)
    for p in config.PROVIDERS:
        if p not in base:
            base.append(p)
    return base


def _build_mcp_prompt(req: ExploreFieldRequest, provider: str = '') -> str:
    market = {'stock': 'A股', 'convertible_bond': '可转债', 'etf': 'ETF基金', 'index': '指数'}[req.scope]
    mode = _query_mode(req)
    def fmt_sym(s: str) -> str:
        # TDX NLP tools expect 6-digit codes without .SH/.SZ/.BJ suffix.
        # Never strip .CSI: that suffix is what distinguishes 000922.CSI from 000922.SZ.
        if provider == 'tdx' and not is_index_symbol(s):
            return s.split('.')[0]
        return s
    if mode == 'single':
        entity = f'{market} {fmt_sym(req.symbol)}'
    elif mode == 'batch':
        shown = req.symbols
        entity = f'{market} {"、".join(fmt_sym(s) for s in shown)}' + (f' 共{len(shown)}只' if len(shown) > 1 else '')
    else:
        entity = f'全部{market}'
    if req.period:
        when = f'报告期 {req.period}'
    elif req.start_date and req.end_date:
        when = f'{req.start_date}至{req.end_date}'
    elif req.date:
        when = f'{req.date}'
    else:
        when = '最新可用日期或最新报告期'
    suffix_note = (
        '证券代码必须保留原始后缀（如 000922.CSI、000688.SH、399006.SZ、700050.TI、801813.SI），'
        '不要改写成 SH/SZ/CSI，也不要把 000xxx.SZ 普通股票当成指数。'
        if req.scope == 'index' else ''
    )
    return (
        f'查询{entity}，{when}的{req.request}。'
        '返回结构化数据表，每行包含证券代码、实际日期/报告期及指标数值与单位，保留原始口径说明；'
        f'{suffix_note}'
        '无法提供请留空，不要编造。'
    )


def _pick_mcp_tool(provider: str, req: ExploreFieldRequest, tools: list[dict]) -> dict | None:
    market_hint = {'convertible_bond': 'convertible_bond', 'etf': 'etf', 'stock': 'equity', 'index': 'index'}[req.scope]
    mode = _query_mode(req)
    scored = []
    price_req = provider == 'wind' and is_daily_price_kline_request(req.request)
    for t in tools:
        if not runnable(t):
            continue
        name = t.get('name', '')
        # Never pick futures/option/summary-only tools for A-share, CB or ETF indicator queries
        if re.search(r'futures|option|summary|macro|edb', name, re.I):
            continue
        if price_req and name in WIND_PRICE_MISMATCH_TOOLS:
            continue
        score = relevance(req.request, t)
        if score <= 0:
            corpus = (name + ' ' + t.get('description', '')).lower()
            if market_hint == 'convertible_bond' and any(w in corpus for w in ('bond', '债券', '转债')):
                score = 5.0
            elif market_hint == 'etf' and any(w in corpus for w in ('fund', '基金', 'etf', 'indicator', 'basicinfo')):
                score = 5.0
            elif any(w in corpus for w in ('fundamental', 'indicator', 'ashare_finance', 'screener', '基本面', '指标')):
                score = 2.0
            else:
                score = 0.5
        if mode != 'single':
            score = market_tool_score(score, t, market_hint, 'daily')
            if market_hint == 'etf':
                if re.search(r'mx_(?:ashare|bond|hk|us|macro)_', name, re.I):
                    score = 0
                elif re.search(r'mx_fund_finance_data|tdx_indicator_select|get_security_indicators', name, re.I):
                    score += 50
        elif market_hint == 'convertible_bond':
            if re.search(r'mx_(?:ashare|hk|us|fund|macro)_|tdx_indicator_select|tdx_screener', name, re.I):
                score = 0
            elif re.search(r'bond|债券|转债', name + ' ' + t.get('description', ''), re.I):
                score += 50
        elif market_hint == 'etf':
            if re.search(r'mx_(?:ashare|bond|hk|us|macro)_', name, re.I):
                score = 0
            elif re.search(r'mx_fund_finance_data|fund|基金|etf|tdx_indicator_select|get_security_indicators', name + ' ' + t.get('description', ''), re.I):
                score += 50
        elif market_hint == 'index':
            if re.search(r'mx_(?:bond|hk|us|fund|macro)_', name, re.I):
                score = 0
            elif re.search(r'index|指数|kline|行情|get_stock_fundamentals|get_security_indicators|mx_ashare_finance_data', name + ' ' + t.get('description', ''), re.I):
                score += 50
        elif market_hint == 'equity':
            if re.search(r'mx_(?:bond|hk|us|fund|macro)_', name, re.I):
                score = 0
            elif re.search(r'ashare|a股|股票|tdx_indicator_select|get_security_indicators', name + ' ' + t.get('description', ''), re.I):
                score += 20
        if score > 0:
            scored.append((score, t))
    scored.sort(key=lambda x: (-x[0], x[1]['name']))
    return scored[0][1] if scored else None


def _wind_kline_window(req: ExploreFieldRequest) -> tuple[str, str] | None:
    if req.start_date and req.end_date:
        return req.start_date, req.end_date
    if req.date:
        return req.date, req.date
    return None


def _wind_kline_symbol_trusted(sym: str, req: ExploreFieldRequest, text_codes: list[str]) -> bool:
    """False when an exchange suffix is likely the wrong security and text has no code."""
    if sym in text_codes:
        return True
    if _is_wind_index_symbol(sym) or is_vendor_index_symbol(sym) or is_index_symbol(sym):
        return True
    index_ask = bool(_INDEX_HINT_RE.search(req.request or '')) or req.scope == 'index'
    if index_ask and re.fullmatch(STOCK_SYMBOL_RE, str(sym).upper()):
        return False
    return True


def _wind_kline_symbols(req: ExploreFieldRequest) -> list[str]:
    """Kline windcodes: explicit text suffixes win over a disagreeing symbol field."""
    text_codes = _explicit_codes_in_text(req.request)
    if req.symbol:
        stated = [req.symbol]
    elif req.symbols:
        stated = list(req.symbols)
    else:
        return text_codes
    text_by_body: dict[str, list[str]] = {}
    for code in text_codes:
        text_by_body.setdefault(symbol_body(code), []).append(code)
    out: list[str] = []
    seen: set[str] = set()

    def add(code: str) -> None:
        if code and code not in seen:
            seen.add(code)
            out.append(code)

    for sym in stated:
        same_body = text_by_body.get(symbol_body(sym)) or []
        alt = [code for code in same_body if code != sym]
        if alt:
            for code in same_body:
                add(code)
        elif _wind_kline_symbol_trusted(sym, req, text_codes):
            add(sym)
    for code in text_codes:
        add(code)
    return out


def _wind_kline_unsupported_message(override: str | None = None) -> str:
    if override in WIND_PRICE_MISMATCH_TOOLS:
        return (
            f'tool_overrides.wind={override} 不能用于日线/OHLC/成交量；'
            '请改用 get_stock_kline 或 query_market_daily / query_daily_prices，未调用该工具。'
        )
    return (
        'Wind 历史行情请使用结构化 get_stock_kline（windcode、begin_date、end_date），'
        '或 query_market_daily / query_daily_prices；'
        '不能用 get_risk_metrics / get_stock_fundamentals 取价格。'
    )


_WIND_KLINE_ALIASES = (
    ('date', ('TIME', 'time', '日期', '交易日期')),
    ('open', ('OPEN', 'Open', '开盘价', '开盘')),
    ('high', ('HIGH', 'High', '最高价', '最高')),
    ('low', ('LOW', 'Low', '最低价', '最低')),
    ('close', ('MATCH', 'CLOSE', 'Close', '收盘价', '收盘')),
    ('volume', ('VOLUME', 'Volume', '成交量')),
    ('amount', ('TURNOVER', 'AMOUNT', 'Amount', '成交额', '成交金额')),
    ('turnover_rate', ('CHANGEHANDRATE', 'TURNOVER_RATE', '换手率')),
)


def _alias_wind_kline_row(row: dict, symbol: str) -> dict:
    """Add panel-style aliases; keep original Wind headers including TIME."""
    out = dict(row)
    if not _symbol_of_row(out):
        out['证券代码'] = symbol
    for dest, sources in _WIND_KLINE_ALIASES:
        if out.get(dest) not in (None, ''):
            continue
        for src in sources:
            if out.get(src) not in (None, ''):
                val = out[src]
                if dest == 'date':
                    val = norm_date(val) or val
                out[dest] = val
                break
    return out


def _build_wind_kline_args(tool: dict, symbol: str, begin: str, end: str) -> dict:
    props = (tool.get('inputSchema') or {}).get('properties') or {}
    args = {'windcode': symbol, 'begin_date': begin, 'end_date': end}
    if not props or 'period' in props:
        args['period'] = '10'
    required = set((tool.get('inputSchema') or {}).get('required') or [])
    missing = required - set(args)
    if missing:
        raise ValueError(f'工具 {tool.get("name") or WIND_KLINE_TOOL} 存在未适配必填参数：{", ".join(sorted(missing))}')
    extra = set(args) - set(props) if props else set()
    if extra:
        for key in extra:
            args.pop(key, None)
    return args


def _build_mcp_args(tool: dict, req: ExploreFieldRequest, provider: str = '') -> dict:
    if provider == 'wind' and tool.get('name') == WIND_KLINE_TOOL:
        symbols = _wind_kline_symbols(req)
        window = _wind_kline_window(req)
        if len(symbols) != 1 or not window:
            raise ValueError(_wind_kline_unsupported_message())
        return _build_wind_kline_args(tool, symbols[0], window[0], window[1])
    props = tool.get('inputSchema', {}).get('properties', {})
    required = set(tool.get('inputSchema', {}).get('required', []))
    nl_key = next((k for k in ('question', 'query', 'message') if k in props), 'query')
    args = {nl_key: _build_mcp_prompt(req, provider=provider)}
    if 'rang' in props:
        args['rang'] = 'JJ' if req.scope == 'etf' else 'AG'
    market_val = {'convertible_bond': '债券', 'etf': '基金', 'stock': 'A股', 'index': '指数'}[req.scope]
    if 'market' in props:
        enum_vals = props['market'].get('enum') or []
        if enum_vals:
            if req.scope == 'convertible_bond':
                args['market'] = '债券' if '债券' in enum_vals else enum_vals[0]
            elif req.scope == 'etf':
                args['market'] = '基金' if '基金' in enum_vals else enum_vals[0]
            elif req.scope == 'index':
                args['market'] = '指数' if '指数' in enum_vals else ('A股' if 'A股' in enum_vals else enum_vals[0])
            else:
                args['market'] = 'A股' if 'A股' in enum_vals else ('股票' if '股票' in enum_vals else enum_vals[0])
        else:
            args['market'] = market_val
    if 'symbol' in props and req.symbol:
        args['symbol'] = req.symbol
    if 'bdate' in props and (req.start_date or req.date or req.period):
        args['bdate'] = req.start_date or req.date or req.period
    if 'edate' in props and (req.end_date or req.date or req.period):
        args['edate'] = req.end_date or req.date or req.period
    missing = required - set(args)
    if missing:
        raise ValueError(f'工具 {tool["name"]} 存在未适配必填参数：{", ".join(sorted(missing))}')
    return args


def _summarize_rows(rows: list[dict], units_map: dict | None = None, preview_limit: int = 10) -> dict:
    columns = []
    for r in rows[:200]:
        for k in r.keys():
            if k not in columns:
                columns.append(k)
    return {
        'row_count': len(rows),
        'columns': columns,
        'units': units_map or {},
        'preview': rows[:preview_limit],
    }


def _coverage_query(req: ExploreFieldRequest, provider: str) -> dict:
    fields = ['close'] if looks_like_price_request(req.request) else []
    for name in requested_explore_fields(req.request):
        if name not in fields:
            fields.append(name)
    return {
        'start_date': req.start_date,
        'end_date': req.end_date,
        'provider': provider,
        'frequency': 'daily',
        'fields': fields,
        'dataset': 'daily_prices' if req.scope in {'stock', 'index'} else None,
    }


def _apply_index_row_guards(req: ExploreFieldRequest, rows: list[dict], raw):
    hints = {}
    requested = req.symbol or (req.symbols[0] if req.symbols and len(req.symbols) == 1 else None)
    if requested and (is_index_symbol(requested) or _is_wind_index_symbol(requested)):
        rows, conflict = align_index_identities(rows, requested)
        if conflict:
            hints['identity_conflict'] = conflict
            if not rows:
                hints['identity_unresolved'] = True
        rows, clone_meta = drop_cloned_index_base_row(rows)
        if clone_meta:
            hints.update(clone_meta)
    identity = queried_identity(requested, rows) if requested else None
    if hints:
        if isinstance(raw, dict):
            merged = dict(raw.get('_coverage_hints') or {})
            merged.update(hints)
            raw = {**raw, '_coverage_hints': merged}
        elif isinstance(raw, list):
            raw = list(raw) + [{'_coverage_hints': hints}]
        else:
            raw = [{'_coverage_hints': hints}]
    return rows, raw, hints, identity


def _detect_market_truncation(
    req: ExploreFieldRequest,
    desc: dict,
    cov_status: str,
    queried_symbols: list[str] | None = None,
) -> tuple[bool, str | None]:
    # Explicit symbol batches are never "all-market truncated"; Choice "部分数据" banners
    # on a 5-name request used to false-alarm here. Text-named codes that the gateway
    # actually queried are single/batch for this check, even when symbol/symbols were omitted.
    if _truncation_query_mode(req, desc, queried_symbols) != 'market' or desc['row_count'] == 0:
        return False, None
    if cov_status == 'partial':
        return True, '【警告】上游明确提示数据已截断，切勿当作完整样本。'
    uniq = desc.get('unique_symbols') or 0
    row_count = desc.get('row_count') or 0
    if row_count == 100 or (req.scope == 'stock' and 0 < uniq < 200) or (req.scope in {'convertible_bond', 'etf'} and 0 < uniq < 150):
        return True, f'【警告】全市场请求仅返回 {uniq} 只证券（{row_count} 行），疑似被上游静默截断，切勿当作全市场完整样本！'
    return False, None


def _choice_chunk_size(req: ExploreFieldRequest) -> int:
    if req.start_date and req.end_date:
        try:
            span = (date.fromisoformat(req.end_date) - date.fromisoformat(req.start_date)).days + 1
        except ValueError:
            span = 5
        # Estimate trading days conservatively (~5/7 of calendar span for multi-week spans)
        trading_est = span if span <= 7 else max(5, int(span * 5 / 7) + 1)
        trading_est = max(1, min(trading_est, 20))
        return max(1, min(CHOICE_MAX_CHUNK_SYMBOLS, CHOICE_MAX_WIDE_SYMBOL_COLUMNS,
                          CHOICE_OUTPUT_ROW_BUDGET // (trading_est + 1)))
    return min(CHOICE_MAX_CHUNK_SYMBOLS, CHOICE_MAX_WIDE_SYMBOL_COLUMNS)


def _cn_today_iso() -> str:
    return cn_today_iso()


def _choice_cache_eligible(req: ExploreFieldRequest) -> bool:
    """Only cache closed historical trading windows (strictly before Beijing today)."""
    today = _cn_today_iso()
    if req.end_date and req.end_date < today:
        return True
    if req.date and req.date < today:
        return True
    return False


def _choice_cache_path(tool_name: str, req: ExploreFieldRequest):
    sig = json.dumps(
        {
            'tool': tool_name,
            'request': req.request.strip(),
            'scope': req.scope,
            'date': req.date,
            'start_date': req.start_date,
            'end_date': req.end_date,
            'period': req.period,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    digest = hashlib.sha256(sig.encode('utf-8')).hexdigest()[:16]
    return config.ROOT / 'local/cache/explore_choice' / f'{digest}.json'


def _load_choice_cache(tool_name: str, req: ExploreFieldRequest) -> dict:
    if not _choice_cache_eligible(req):
        return {}
    path = _choice_cache_path(tool_name, req)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and isinstance(data.get('by_symbol'), dict):
            return data
    except (ValueError, OSError):
        pass
    return {}


def _save_choice_cache(tool_name: str, req: ExploreFieldRequest, new_rows: list[dict], units: dict | None) -> None:
    if not new_rows or not _choice_cache_eligible(req):
        return
    grouped: dict[str, list[dict]] = {}
    for row in explode_wide_symbol_columns(new_rows):
        for code in _symbols_in_row(row):
            projected = _project_row_to_symbol(row, code)
            if not projected:
                continue
            grouped.setdefault(code, []).append(projected)
    if not grouped:
        return
    path = _choice_cache_path(tool_name, req)
    with config.LOCK:
        existing = _load_choice_cache(tool_name, req)
        by_sym = dict(existing.get('by_symbol') or {})
        merged_units = dict(existing.get('units') or {})
        if units:
            merged_units.update(units)
        for code, sym_rows in grouped.items():
            by_sym[code] = sym_rows
        try:
            config.write_json(path, {'units': merged_units, 'by_symbol': by_sym})
        except OSError:
            pass


def _explore_identity(raw) -> str | None:
    """Keep Wind .WI codes that normalize_symbol rejects as unknown suffixes."""
    if raw in (None, ''):
        return None
    ident = choice_identity(raw)
    if ident:
        return normalize_symbol(ident) or str(ident).upper()
    text = str(raw).strip().upper()
    if _is_wind_index_symbol(text):
        return text
    return normalize_symbol(raw)


def _symbol_of_row(row: dict) -> str | None:
    for key in IDENTITY_COLUMNS:
        val = row.get(key)
        if val:
            ident = _explore_identity(val)
            if ident:
                return ident
            text = str(val).strip().upper()
            return normalize_symbol(text) or text
    return None


def _symbols_in_row(row: dict) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(raw) -> None:
        code = _explore_identity(raw)
        if not code:
            return
        if code in seen:
            return
        seen.add(code)
        found.append(code)

    add(_symbol_of_row(row))
    for key in row:
        add(key)
        add(choice_identity(key))
    return found


def _project_row_to_symbol(row: dict, symbol: str) -> dict | None:
    want = normalize_symbol(symbol) or str(symbol).upper()
    keep = {}
    for key, val in row.items():
        ident = choice_identity(key)
        if ident:
            code = normalize_symbol(ident) or ident
            if code != want:
                vendor = is_vendor_index_symbol(want) or is_vendor_index_symbol(code)
                if vendor or _code6(code) != _code6(want):
                    continue
        keep[key] = val
    codes = _symbols_in_row(keep) or _symbols_in_row(row)
    if want in codes:
        pass
    elif is_vendor_index_symbol(want) or any(is_vendor_index_symbol(c) for c in codes):
        return None
    elif _code6(want) not in {_code6(c) for c in codes}:
        return None
    if '证券代码' in keep or _symbol_of_row(keep):
        keep['证券代码'] = want
    return keep


def _chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _code6(value) -> str | None:
    m = re.search(r'(\d{6})', str(value or ''))
    return m.group(1) if m else None


LIMIT_ERROR_CODES = ('rate_limited', 'quota_exceeded', 'abnormal_call_limited')


def classify_upstream_limit_error(text: str) -> str | None:
    blob = text or ''
    if re.search(r'短时间内异常调用次数过多|当前请求暂时受限', blob):
        return 'abnormal_call_limited'
    if re.search(r'每秒请求频率|QPS.{0,24}超过限制|请求过于频繁', blob, re.I):
        return 'rate_limited'
    if re.search(
        r'账户积分余额不足|积分余额不足|积分已用完|用量已耗尽|'
        r'单元格限制|量化类型数据超出|已不返回该类型数据',
        blob,
    ):
        return 'quota_exceeded'
    return None


def _quota_error_text(text: str) -> bool:
    if classify_upstream_limit_error(text):
        return True
    return bool(re.search(r'HTTP\s*error\s*:\s*[45]\d\d|请求过于频繁|用量已耗尽|积分已用完', text or '', re.I))


def _upstream_quota_message(text: str) -> str:
    """Prefer a vendor message field over a raw JSON dump."""
    blob = text or ''
    for obj in json_objects(blob):
        if not isinstance(obj, dict):
            continue
        for key in ('message', 'msg', 'error', 'errmsg'):
            val = obj.get(key)
            if isinstance(val, str) and _quota_error_text(val):
                return val.strip()
    for line in blob.splitlines():
        if _quota_error_text(line):
            return line.strip()[:240]
    return blob[:240]


def _limit_error_fields(text: str) -> dict:
    code = classify_upstream_limit_error(text)
    return {'error_code': code} if code else {}


def _annotate_explore_coverage(cov: dict, rows: list) -> dict:
    """Mark explore_field coverage partial when named metrics are missing.

    Shared coverage() only promotes status for empty close (non-cb_daily).
    explore_field still has to surface dropped 成交金额/换手率 without changing
    query_data's coverage.status / complete.
    """
    empty = list(cov.get('empty_requested_fields') or [])
    extras = [field for field in empty if field not in {'close', 'conversion_value', 'conversion_price', 'outstanding'}]
    if not rows or not extras:
        return cov
    annotated = dict(cov)
    annotated['status'] = 'partial'
    note = annotated.get('note') or ''
    marker = '未返回，不能视为完整取数'
    if marker not in note:
        annotated['note'] = (note + ' 请求的 ' + ', '.join(extras) + ' 未返回，不能视为完整取数。').strip()
    return annotated


def _probe_status_for_rows(rows: list, cov: dict, identity_unresolved: bool = False) -> str:
    if identity_unresolved:
        return 'identity_conflict'
    if not rows:
        return 'empty'
    if cov.get('empty_requested_fields'):
        return 'partial'
    return 'ok'


def _explore_aggregate_status(results: list[dict]) -> tuple[str, list[str], list[str], str | None]:
    ok_providers = [r['provider'] for r in results if r.get('status') == 'ok']
    partial_providers = [
        r['provider'] for r in results
        if r.get('status') in {'partial', 'truncated', 'identity_conflict'}
    ]
    limit_codes = [r.get('error_code') for r in results if r.get('error_code') in LIMIT_ERROR_CODES]
    if ok_providers:
        return 'success', ok_providers, partial_providers, None
    if partial_providers:
        return 'partial', ok_providers, partial_providers, None
    if limit_codes:
        unique = list(dict.fromkeys(limit_codes))
        return 'error', ok_providers, partial_providers, unique[0]
    return 'no_data', ok_providers, partial_providers, None


def _mcp_text_preview(raw) -> str:
    if not isinstance(raw, dict):
        return ''
    parts = [c.get('text', '') for c in (raw.get('content') or []) if isinstance(c, dict) and c.get('type') == 'text']
    return '\n'.join(parts)[:600]


def _rows_from_raw(raw) -> tuple[list[dict], dict]:
    extracted = tables(raw)
    rows = explode_wide_symbol_columns([r for r, _ in extracted])
    units = extracted[0][1] if extracted else {}
    return rows, units


def _missing_symbols(requested: list[str], rows: list[dict]) -> list[str]:
    got = set()
    for row in rows:
        for code in _symbols_in_row(row):
            got.add(code)
            got.add(_code6(code))
    got.discard(None)
    missing = []
    for s in requested:
        ns = _explore_identity(s) or s
        if ns in got:
            continue
        if is_vendor_index_symbol(ns) or _is_wind_index_symbol(str(ns)):
            missing.append(s)
            continue
        code = _code6(s)
        if code and code in got:
            continue
        missing.append(s)
    return missing


def _finalize_explore_rows(rows: list[dict], units: dict | None = None) -> tuple[list[dict], dict, list[str]]:
    normalized, amount_units, missing_mv = normalize_exploration_rows(explode_wide_symbol_columns(rows))
    merged = dict(units or {})
    merged.update(amount_units)
    return normalized, merged, missing_mv


async def _invoke_wind_kline(provider: str, tool: dict, req: ExploreFieldRequest, timeout: int):
    """One structured get_stock_kline call per symbol over the full date window."""
    symbols = _wind_kline_symbols(req)
    window = _wind_kline_window(req)
    if not symbols or not window:
        raise ValueError(_wind_kline_unsupported_message())
    begin, end = window
    rows: list[dict] = []
    units: dict = {}
    raws: list = []
    errors: list[tuple[str, Exception]] = []
    args_last = None
    previews: list[str] = []
    for sym in symbols:
        args = _build_wind_kline_args(tool, sym, begin, end)
        args_last = args
        try:
            raw = await core.invoke(provider, {'generic_call': {'tool': tool['name'], 'arguments': args}}, timeout)
        except Exception as exc:
            errors.append((sym, exc))
            continue
        raws.append(raw)
        part, part_units = _rows_from_raw(raw)
        if part_units:
            units.update(part_units)
        if part:
            rows.extend(_alias_wind_kline_row(row, sym) for row in part)
        else:
            preview = _mcp_text_preview(raw)
            if preview:
                previews.append(preview)
    if not raws and errors:
        raise errors[0][1]
    raw: list | dict
    if len(raws) == 1:
        raw = raws[0]
    elif raws:
        raw = {'chunks': raws}
    else:
        raw = {}
    return args_last, raw, rows, units, '\n'.join(previews)[:600]


async def _invoke_mcp_tool(provider: str, tool: dict, req: ExploreFieldRequest, timeout: int):
    if provider == 'wind' and tool.get('name') == WIND_KLINE_TOOL:
        return await _invoke_wind_kline(provider, tool, req, timeout)
    args = _build_mcp_args(tool, req, provider=provider)
    raw = await core.invoke(provider, {'generic_call': {'tool': tool['name'], 'arguments': args}}, timeout)
    rows, units = _rows_from_raw(raw)
    return args, raw, rows, units, _mcp_text_preview(raw)


async def _choice_collect(provider: str, tool: dict, req: ExploreFieldRequest, timeout: int):
    """Chunk Choice batches concurrently, reuse historical disk cache, and isolate invalid symbols."""
    symbols = list(req.symbols or [])
    chunk_size = _choice_chunk_size(req)
    missing: list[str] = []
    rows: list[dict] = []
    units: dict = {}
    raws: list = []
    args_last = None
    preview = ''
    calls = 0
    quota_err: str | None = None
    cache_hits = 0

    # 1. Check per-symbol disk cache for closed historical windows
    cached = _load_choice_cache(tool['name'], req)
    cached_by_sym = cached.get('by_symbol') or {}
    if cached.get('units'):
        units.update(cached['units'])
    uncached_symbols: list[str] = []
    for sym in symbols:
        c6 = normalize_symbol(sym) or str(sym).upper()
        hit = cached_by_sym.get(c6)
        if hit:
            for raw_row in hit:
                projected = _project_row_to_symbol(dict(raw_row), c6)
                if projected:
                    rows.append(projected)
            cache_hits += 1
        else:
            uncached_symbols.append(sym)

    if not uncached_symbols:
        return 'ok', rows, units, '', [], [{'cache_hits': cache_hits}], None, cache_hits

    sem = asyncio.Semaphore(CHOICE_MAX_CONCURRENCY)
    fresh_rows: list[dict] = []

    async def one(chunk: list[str]):
        nonlocal calls, args_last, preview, units, quota_err
        if quota_err is not None:
            return 'quota', [], quota_err
        async with sem:
            if quota_err is not None:
                return 'quota', [], quota_err
            calls += 1
            sub = req.model_copy(update={'symbols': chunk, 'symbol': None})
            try:
                args, raw, chunk_rows, chunk_units, text = await _invoke_mcp_tool(provider, tool, sub, timeout)
            except Exception as exc:
                msg = config.redact(str(exc).strip() or f'{type(exc).__name__}: 请求失败')
                preview = msg or preview
                raws.append({'symbols': chunk, 'error': msg, 'row_count': 0})
                if _quota_error_text(msg):
                    quota_err = msg
                    return 'quota', [], msg
                return 'empty', [], msg
            args_last = args
            preview = text or preview
            if chunk_units:
                units.update(chunk_units)
            raws.append({'symbols': chunk, 'raw': raw, 'row_count': len(chunk_rows)})
            if _quota_error_text(text):
                quota_err = text
                return 'quota', chunk_rows, text
            return ('ok' if chunk_rows else 'empty'), chunk_rows, text

    async def isolate(chunk: list[str]) -> str | None:
        if quota_err is not None:
            return quota_err
        if calls >= CHOICE_MAX_ISOLATION_CALLS:
            for s in chunk:
                if s not in missing:
                    missing.append(s)
            return None
        status, chunk_rows, text = await one(chunk)
        if status == 'quota':
            return text
        if chunk_rows:
            fresh_rows.extend(chunk_rows)
            return None
        if len(chunk) == 1:
            if chunk[0] not in missing:
                missing.append(chunk[0])
            return None
        mid = max(1, len(chunk) // 2)
        err = await isolate(chunk[:mid])
        if err:
            return err
        return await isolate(chunk[mid:])

    async def process_chunk(chunk: list[str]) -> None:
        status, chunk_rows, _ = await one(chunk)
        if status == 'quota':
            return
        if chunk_rows:
            fresh_rows.extend(chunk_rows)
            leftover = _missing_symbols(chunk, chunk_rows)
            if leftover:
                err = await isolate(leftover)
                if err:
                    return
            return
        if len(chunk) == 1:
            if chunk[0] not in missing:
                missing.append(chunk[0])
            return
        mid = max(1, len(chunk) // 2)
        err = await isolate(chunk[:mid])
        if err:
            return
        await isolate(chunk[mid:])

    chunks = _chunked(uncached_symbols, chunk_size)
    await asyncio.gather(*(process_chunk(ch) for ch in chunks))

    if fresh_rows:
        _save_choice_cache(tool['name'], req, fresh_rows, units)
        rows.extend(fresh_rows)

    if quota_err is not None and not rows:
        return 'quota', rows, units, quota_err, missing, raws, args_last, cache_hits

    extra_missing = _missing_symbols(symbols, rows)
    for s in extra_missing:
        if s not in missing:
            missing.append(s)
    return ('quota' if quota_err else 'ok'), rows, units, (quota_err or preview), missing, raws, args_last, cache_hits


async def _probe_mcp_provider(provider: str, req: ExploreFieldRequest, p: dict, timeout: int, exp_id: str) -> tuple[dict, dict]:
    tick = time.monotonic()
    tools, err = await ensure_tools(provider)
    if not tools:
        return ({
            'provider': provider, 'kind': 'mcp', 'status': 'error',
            'error': err or '未获取到上游工具目录', 'elapsed_seconds': round(time.monotonic() - tick, 2),
        }, {'provider': provider, 'error': err})
    available_tools = [t['name'] for t in tools if runnable(t)]
    if provider == 'wind' and any(t.get('name') == WIND_KLINE_TOOL for t in tools) and WIND_KLINE_TOOL not in available_tools:
        available_tools.append(WIND_KLINE_TOOL)
    override = (req.tool_overrides or {}).get(provider)
    blocked_override = None
    tool = None
    if provider == 'wind' and is_daily_price_kline_request(req.request):
        if override in WIND_PRICE_MISMATCH_TOOLS:
            blocked_override = override
            override = None
        kline_tool = next((t for t in tools if t.get('name') == WIND_KLINE_TOOL), None)
        want_kline = not override or override == WIND_KLINE_TOOL
        if want_kline and kline_tool and _wind_kline_symbols(req) and _wind_kline_window(req):
            tool = kline_tool
        elif want_kline:
            return ({
                'provider': provider, 'kind': 'mcp', 'status': 'unsupported',
                'available_tools': available_tools[:10],
                'error': _wind_kline_unsupported_message(blocked_override),
                'elapsed_seconds': round(time.monotonic() - tick, 2),
            }, {'provider': provider, 'status': 'unsupported'})
    if tool is None:
        if override:
            tool = next((
                t for t in tools
                if t['name'] == override and (
                    runnable(t) or (provider == 'wind' and t['name'] == WIND_KLINE_TOOL)
                )
            ), None)
        else:
            tool = _pick_mcp_tool(provider, req, tools)
    if not tool:
        return ({
            'provider': provider, 'kind': 'mcp', 'status': 'unsupported',
            'available_tools': available_tools[:10],
            'error': (
                _wind_kline_unsupported_message(blocked_override)
                if blocked_override else
                (f'未找到匹配的只读自然语言工具（override={override}）' if override else '未找到匹配的只读自然语言工具')
            ),
            'elapsed_seconds': round(time.monotonic() - tick, 2),
        }, {'provider': provider, 'status': 'unsupported'})
    try:
        missing_symbols: list[str] = []
        raws: list | dict | None = None
        cache_hits = 0
        if provider == 'choice' and req.symbols and len(req.symbols) > 1:
            status, rows, units, text_preview, missing_symbols, raws, args, cache_hits = await _choice_collect(
                provider, tool, req, timeout)
            raw = {'chunks': raws}
            if status == 'quota' and not rows:
                quota_msg = _upstream_quota_message(text_preview) or 'Choice 额度/频控'
                core.record(provider, False, quota_msg[:160])
                return ({
                    'provider': provider, 'kind': 'mcp', 'status': 'error',
                    'tool': tool['name'], 'available_tools': available_tools[:10],
                    'error': quota_msg[:240],
                    **_limit_error_fields(text_preview or quota_msg),
                    'elapsed_seconds': round(time.monotonic() - tick, 2),
                }, {'provider': provider, 'tool': tool['name'], 'arguments': args, 'raw': raw})
        else:
            single_sym = req.symbol or (req.symbols[0] if req.symbols and len(req.symbols) == 1 else None)
            hit_rows = None
            if provider == 'choice' and single_sym:
                cached = _load_choice_cache(tool['name'], req)
                c6 = normalize_symbol(single_sym) or str(single_sym).upper()
                if (cached.get('by_symbol') or {}).get(c6):
                    hit_rows = [dict(r) for r in cached['by_symbol'][c6]]
                    units = dict(cached.get('units') or {})
                    cache_hits = 1
            if hit_rows is not None:
                projected = []
                for raw_row in hit_rows:
                    keep = _project_row_to_symbol(dict(raw_row), c6) if single_sym else dict(raw_row)
                    if keep:
                        projected.append(keep)
                args, raw, rows, text_preview = None, {'cache_hit': True}, projected, ''
            else:
                args, raw, rows, units, text_preview = await _invoke_mcp_tool(provider, tool, req, timeout)
                limit_blob = text_preview or json.dumps(raw, ensure_ascii=False)
                if not rows and _quota_error_text(limit_blob):
                    quota_msg = _upstream_quota_message(limit_blob)
                    core.record(provider, False, quota_msg[:160])
                    return ({
                        'provider': provider, 'kind': 'mcp', 'status': 'error',
                        'tool': tool['name'], 'available_tools': available_tools[:10],
                        'error': quota_msg[:240],
                        **_limit_error_fields(limit_blob),
                        'elapsed_seconds': round(time.monotonic() - tick, 2),
                    }, {'provider': provider, 'tool': tool['name'], 'arguments': args, 'raw': raw})
                if provider == 'choice' and single_sym and rows:
                    _save_choice_cache(tool['name'], req, rows, units)
            if req.symbols:
                missing_symbols = _missing_symbols(req.symbols, rows)
        rows, units, missing_mv = _finalize_explore_rows(rows, units)
        rows, raw, index_hints, identity = _apply_index_row_guards(req, rows, raw)
        wanted_kline: list[str] = []
        if provider == 'wind' and tool.get('name') == WIND_KLINE_TOOL:
            wanted_kline = _wind_kline_symbols(req)
            if wanted_kline:
                missing_symbols = _missing_symbols(wanted_kline, rows)
        from .coverage import coverage
        cov = coverage(raw, rows, query=_coverage_query(req, provider))
        if index_hints.get('identity_conflict'):
            cov['identity_conflict'] = index_hints['identity_conflict']
        core.record(provider, bool(rows))
        summary = _summarize_rows(rows, units, preview_limit=10)
        csv_path = None
        desc = describe_rows(rows, summary['columns'])
        if rows:
            csv_path, desc = write_csv_and_describe(rows, config.ROOT / 'local/explorations' / f'{exp_id}_{provider}.csv', summary['columns'])
        truncated, trunc_warn = _detect_market_truncation(
            req, desc, cov.get('status', ''), queried_symbols=wanted_kline or None)
        if cov.get('truncated'):
            truncated = True
            trunc_warn = trunc_warn or cov.get('note')
        requested_n = len(req.symbols) if req.symbols else None
        returned_n = desc.get('unique_symbols') or 0
        coverage_info = {
            **_annotate_explore_coverage(cov, rows),
            'requested_symbols': requested_n,
            'returned_symbols': returned_n,
            'missing_symbols': missing_symbols,
            'symbols_missing_market_cap': missing_mv,
            'row_budget': CHOICE_OUTPUT_ROW_BUDGET if provider == 'choice' else None,
            'symbol_chunk_size': _choice_chunk_size(req) if provider == 'choice' and req.symbols else None,
            **({'cache_hits': cache_hits} if cache_hits else {}),
        }
        if truncated and not trunc_warn:
            trunc_warn = (
                f'【警告】上游单次约 {CHOICE_OUTPUT_ROW_BUDGET} 行上限，本次返回 {returned_n} 只/'
                f'{desc.get("row_count", 0)} 行，结果可能被截断。'
            )
        if provider == 'choice' and _query_mode(req) == 'market':
            coverage_info['choice_market_note'] = (
                f'东方财富妙想单次约 {CHOICE_OUTPUT_ROW_BUDGET} 行。全市场请用 symbols 分批'
                f'（建议每批 {_choice_chunk_size(req)} 只），网关不对未给代码的全市场请求自动拆成上千次调用。'
            )
        status = _probe_status_for_rows(rows, coverage_info, index_hints.get('identity_unresolved'))
        if rows and missing_symbols and len(wanted_kline) > 1:
            status = 'partial'
        entry = {
            'provider': provider,
            'kind': 'mcp',
            'status': status,
            'tool': tool['name'],
            'available_tools': available_tools[:10],
            'elapsed_seconds': round(time.monotonic() - tick, 2),
            **summary,
            'describe': desc,
            'csv_path': csv_path,
            'truncated': truncated,
            'coverage': coverage_info,
            'amount_unit': '元' if any(v == '元' for v in (units or {}).values()) else None,
        }
        if identity:
            entry.update({k: v for k, v in identity.items() if v})
        if index_hints.get('identity_conflict'):
            entry['identity_conflict'] = index_hints['identity_conflict']
        if trunc_warn:
            entry['truncation_warning'] = trunc_warn
        if missing_symbols:
            entry['missing_symbols'] = missing_symbols
        if missing_mv:
            entry['symbols_missing_market_cap'] = missing_mv
        if len(rows) > len(summary['preview']):
            entry['preview_notice'] = preview_notice(len(summary['preview']), len(rows), csv_path)
            entry['rows_in_response'] = len(summary['preview'])
            entry['rows_in_csv'] = len(rows)
        if not rows and text_preview:
            entry['text_preview'] = text_preview
        return entry, {'provider': provider, 'tool': tool['name'], 'arguments': args, 'raw': raw}
    except Exception as exc:
        msg = config.redact(str(exc).strip() or f'{type(exc).__name__}: 请求失败')
        core.record(provider, False, msg)
        return ({
            'provider': provider, 'kind': 'mcp', 'status': 'error',
            'tool': tool['name'], 'available_tools': available_tools[:10],
            'error': msg, **_limit_error_fields(msg),
            'elapsed_seconds': round(time.monotonic() - tick, 2),
        }, {'provider': provider, 'tool': tool['name'], 'error': msg})


def _sdk_row_code(row: dict) -> str | None:
    for key in ('ts_code', 'symbol', 'index_code', '证券代码'):
        val = row.get(key)
        if val:
            return normalize_symbol(val) or str(val).upper()
    return None


def _tushare_market_row_cap(rows: list[dict], kwargs: dict) -> int | None:
    """Exact/page-cap size on a market-wide Tushare call (no ts_code / index_code)."""
    if kwargs.get('ts_code') or kwargs.get('index_code'):
        return None
    n = len(rows)
    if n in TUSHARE_UPSTREAM_ROW_CAPS:
        return n
    if n >= TUSHARE_PROBE_ROW_CAP:
        return TUSHARE_PROBE_ROW_CAP
    return None


def _tushare_explore_units(api_name: str, rows: list[dict]) -> dict:
    spec = TUSHARE_NATIVE_UNITS.get(api_name) or {}
    if not spec:
        return {}
    if not rows:
        return dict(spec)
    present = set()
    for row in rows[:80]:
        present.update(row)
    return {key: unit for key, unit in spec.items() if key in present}


def _sdk_row_dates(rows: list[dict]) -> list[str]:
    from .parsing import norm_date
    dates = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in SDK_ROW_DATE_KEYS:
            parsed = norm_date(row.get(key))
            if parsed:
                dates.add(parsed)
    return sorted(dates)


def _sdk_looks_unfiltered(req: ExploreFieldRequest, rows: list[dict], kwargs: dict) -> bool:
    wanted = [normalize_symbol(s) or s for s in (req.symbols or ([req.symbol] if req.symbol else []))]
    if not wanted or not rows:
        return False
    got = {code for row in rows if (code := _sdk_row_code(row))}
    wanted_set = set(wanted)
    identity = bool(kwargs.get('ts_code') or kwargs.get('index_code'))
    # Do not treat row_count >= 6000 as unfiltered when the requested codes are present.
    if wanted_set <= got:
        if identity:
            return False
        if len(got) <= max(len(wanted) * 5, 30):
            return False
        return True
    if not identity and len(got) > max(len(wanted) * 5, 30):
        return True
    if len(got) > max(len(wanted) * 5, 30) and not wanted_set <= got:
        return True
    return False


def _sdk_date_incomplete(req: ExploreFieldRequest, rows: list[dict]) -> bool:
    if not req.start_date or not req.end_date or not rows:
        return False
    days = _sdk_row_dates(rows)
    if not days:
        return False
    start_gap = (date.fromisoformat(days[0]) - date.fromisoformat(req.start_date)).days
    end_gap = (date.fromisoformat(req.end_date) - date.fromisoformat(days[-1])).days
    return start_gap > 5 or end_gap > 5


def _filter_sdk_rows_to_symbols(req: ExploreFieldRequest, rows: list[dict]) -> list[dict]:
    wanted = {normalize_symbol(s) or s for s in (req.symbols or ([req.symbol] if req.symbol else []))}
    if not wanted:
        return rows
    kept = [row for row in rows if (code := _sdk_row_code(row)) in wanted]
    return kept or rows


async def _sdk_fetch_rows(provider: str, top: dict, req: ExploreFieldRequest, kwargs: dict, timeout: int):
    """Call an SDK probe, fetching per-symbol when a symbols filter was requested."""
    meta = {}

    async def call(kw):
        res = await core.invoke(provider, {'sdk_probe': {'api_name': top['api_name'], 'kwargs': kw}}, timeout)
        return res.get('rows') or []

    rows = await call(kwargs)
    wanted = list(req.symbols or [])
    needs_identity = 'ts_code' in set(top.get('params') or []) or 'index_code' in set(top.get('params') or [])
    unfiltered = provider == 'tushare' and bool(wanted) and _sdk_looks_unfiltered(req, rows, kwargs)
    incomplete = provider == 'tushare' and bool(wanted) and needs_identity and (
        unfiltered or _sdk_date_incomplete(req, rows) or _missing_symbols(wanted, rows)
    )
    if incomplete and wanted and needs_identity:
        identity_key = 'index_code' if 'index_code' in kwargs or (
            'index_code' in set(top.get('params') or []) and 'ts_code' not in set(top.get('params') or [])
        ) else 'ts_code'
        base = {k: v for k, v in kwargs.items() if k not in {'ts_code', 'index_code'}}
        merged = []
        for symbol in wanted:
            part = await call({**base, identity_key: symbol})
            merged.extend(part)
        if merged:
            rows = merged
            kwargs = {**base, identity_key: ','.join(wanted)}
            meta['per_symbol_fetch'] = True
        unfiltered = _sdk_looks_unfiltered(req, rows, kwargs)
        if unfiltered:
            rows = _filter_sdk_rows_to_symbols(req, rows)
            still = _sdk_looks_unfiltered(req, rows, kwargs) or _sdk_date_incomplete(req, rows)
            if still:
                meta.update({
                    'truncated': True,
                    'unfiltered_market_dump': True,
                    'upstream_row_limit': TUSHARE_PROBE_ROW_CAP,
                    'note': (
                        f'上游 {top["api_name"]} 单次约 {TUSHARE_PROBE_ROW_CAP} 行上限，'
                        '未按请求的 symbols/日期返回完整结果；不能把截断后的全市场近几日当作本次成功结果。'
                    ),
                })
        elif _sdk_date_incomplete(req, rows) or _missing_symbols(wanted, rows):
            meta.update({
                'truncated': True,
                'note': '按代码取数后仍未覆盖请求的证券或日期区间，结果不完整。',
            })
    elif unfiltered:
        meta.update({
            'truncated': True,
            'unfiltered_market_dump': True,
            'upstream_row_limit': TUSHARE_PROBE_ROW_CAP if len(rows) >= TUSHARE_PROBE_ROW_CAP else None,
            'note': (
                f'上游 {top["api_name"]} 未按 symbols 过滤，返回疑似全市场截断结果，不能当作本次请求的成功结果。'
            ),
        })
    elif _sdk_date_incomplete(req, rows) and wanted:
        meta.update({'truncated': True, 'note': '返回日期未覆盖请求区间，结果不完整。'})
    if provider == 'tushare' and not wanted:
        cap = _tushare_market_row_cap(rows, kwargs)
        days = _sdk_row_dates(rows)
        first, last = (days[0], days[-1]) if days else (None, None)
        lost_start = bool(req.start_date and first and first > req.start_date)
        lost_end = bool(req.end_date and last and last < req.end_date)
        if cap and (lost_start or lost_end or not req.start_date):
            actual = f'实际 {first} 至 {last}' if first else f'返回 {len(rows)} 行'
            requested = f'请求 {req.start_date} 至 {req.end_date}' if req.start_date else ''
            window = f'（{requested}，{actual}）' if requested and first else f'（{actual}）'
            meta.update({
                'truncated': True,
                'upstream_row_limit': cap,
                'note': (
                    f'上游 {top["api_name"]} 单次约 {cap} 行上限，'
                    f'全市场区间查询结果不完整{window}，不能当作完整样本。'
                ),
            })
    if wanted and rows and not meta.get('unfiltered_market_dump'):
        filtered = _filter_sdk_rows_to_symbols(req, rows)
        if filtered:
            rows = filtered
    return rows, kwargs, meta


def _force_tushare_candidate(api_name: str, candidates: list[dict]) -> list[dict]:
    forced = tushare_override_entry(api_name)
    catalog_hit = next((c for c in load_tushare_catalog() if c['api_name'] == api_name), None)
    if catalog_hit:
        if catalog_hit.get('fields') and not forced.get('fields'):
            forced = {**forced, 'fields': catalog_hit['fields']}
        if catalog_hit.get('title'):
            forced['title'] = catalog_hit['title']
    return [forced, *[c for c in candidates if c['api_name'] != api_name]]


async def _probe_sdk_provider(provider: str, req: ExploreFieldRequest, p: dict, timeout: int, exp_id: str) -> tuple[dict, dict]:
    tick = time.monotonic()
    override = (req.tool_overrides or {}).get(provider)
    candidates = search_sdk_candidates(provider, req.request, scope=req.scope or 'stock', limit=5)
    if override:
        if provider == 'tushare':
            candidates = _force_tushare_candidate(override, candidates)
        else:
            catalog_all = load_akshare_catalog()
            forced = next((c for c in catalog_all if c['api_name'] == override), None)
            if forced:
                candidates = [{**forced, 'score': 999.0}, *[c for c in candidates if c['api_name'] != override]]
            else:
                candidates = [{'api_name': override, 'title': override, 'params': ['symbol', 'start_date', 'end_date'], 'fields': [], 'score': 999.0}, *candidates]
    elif provider == 'tushare':
        preferred = tushare_api_for_index_symbols(
            [req.symbol] if req.symbol else list(req.symbols or [])
        )
        if preferred:
            candidates = _force_tushare_candidate(preferred, candidates)
    compact_candidates = [
        {
            'api_name': c['api_name'],
            'title': c.get('title', ''),
            'params': c.get('params', []),
            'fields': (c.get('fields') or [])[:16],
            'signature': c.get('signature'),
            'score': c.get('score'),
            'fallback_hint': bool(c.get('fallback_hint')),
        }
        for c in candidates[:5]
    ]
    if not candidates:
        return ({
            'provider': provider, 'kind': 'sdk', 'status': 'no_catalog_match',
            'candidate_apis': [], 'elapsed_seconds': round(time.monotonic() - tick, 2),
            'note': f'{provider} 本地接口目录为空。',
        }, {'provider': provider, 'candidates': []})

    top = candidates[0]
    if top.get('fallback_hint') and not override:
        return ({
            'provider': provider, 'kind': 'sdk', 'status': 'catalog_hint_only',
            'tool': None, 'candidate_apis': compact_candidates,
            'elapsed_seconds': round(time.monotonic() - tick, 2),
            'note': f'未直接命中关键词，已返回 {provider} 同市场常用候选接口；可使用 tool_overrides={{"{provider}": "<api_name>"}} 指定调用。',
        }, {'provider': provider, 'candidates': compact_candidates})

    req_dict = req.model_dump()
    kwargs = build_tushare_params(top, req_dict) if provider == 'tushare' else build_akshare_params(top, req_dict)
    if kwargs is None:
        return ({
            'provider': provider, 'kind': 'sdk', 'status': 'catalog_hint_only',
            'tool': top['api_name'], 'candidate_apis': compact_candidates,
            'elapsed_seconds': round(time.monotonic() - tick, 2),
            'note': f'已匹配候选接口 {top["api_name"]}，但参数无法自动映射，未发起实时调用；Agent 可参考 candidate_apis。',
        }, {'provider': provider, 'candidates': compact_candidates})

    try:
        rows, kwargs, fetch_meta = await _sdk_fetch_rows(provider, top, req, kwargs, timeout)
        raw = {'rows': rows, 'api_name': top['api_name'], 'kwargs': kwargs, **fetch_meta}
        rows, raw, index_hints, identity = _apply_index_row_guards(req, rows, raw)
        from .coverage import coverage
        cov = coverage(raw, rows, query=_coverage_query(req, provider))
        if index_hints.get('identity_conflict'):
            cov['identity_conflict'] = index_hints['identity_conflict']
        if fetch_meta.get('truncated'):
            cov['truncated'] = True
            cov['status'] = 'partial'
            cov['note'] = fetch_meta.get('note') or cov.get('note')
            if fetch_meta.get('upstream_row_limit'):
                cov['upstream_row_limit'] = fetch_meta['upstream_row_limit']
        cov = _annotate_explore_coverage(cov, rows)
        core.record(provider, True)
        units_map = _tushare_explore_units(top['api_name'], rows) if provider == 'tushare' else {}
        summary = _summarize_rows(rows, units_map, preview_limit=10)
        csv_path = None
        desc = describe_rows(rows, summary['columns'])
        if rows:
            csv_path, desc = write_csv_and_describe(rows, config.ROOT / 'local/explorations' / f'{exp_id}_{provider}.csv', summary['columns'])
        unfiltered = bool(fetch_meta.get('unfiltered_market_dump'))
        row_cap = bool(fetch_meta.get('upstream_row_limit'))
        if unfiltered or row_cap:
            status = 'truncated'
        else:
            status = _probe_status_for_rows(rows, cov, index_hints.get('identity_unresolved'))
        entry = {
            'provider': provider,
            'kind': 'sdk',
            'status': status,
            'tool': top['api_name'],
            'sdk_kwargs': kwargs,
            'candidate_apis': compact_candidates,
            'elapsed_seconds': round(time.monotonic() - tick, 2),
            **summary,
            'describe': desc,
            'csv_path': csv_path,
            'truncated': bool(cov.get('truncated') or unfiltered),
            'coverage': cov,
        }
        if identity:
            entry.update({k: v for k, v in identity.items() if v})
        if index_hints.get('identity_conflict'):
            entry['identity_conflict'] = index_hints['identity_conflict']
        if (cov.get('truncated') or unfiltered) and (cov.get('note') or fetch_meta.get('note')):
            entry['truncation_warning'] = fetch_meta.get('note') or cov.get('note')
        if len(rows) > len(summary['preview']):
            entry['preview_notice'] = preview_notice(len(summary['preview']), len(rows), csv_path)
        if not rows:
            # Genuine HTTP 200 / code=0 empty table. Do not blame Token/积分
            # unless the upstream actually said so (those land in except).
            entry['note'] = (
                f'{provider} {top["api_name"]} 返回 0 行（status=empty），不视为成功取数。'
            )
        elif unfiltered or row_cap:
            entry['note'] = fetch_meta.get('note') or (
                f'{provider} {top["api_name"]} 未按请求的 symbols 过滤且疑似触达单次行数上限，不能当作本次请求的成功结果。'
            )
        return entry, {'provider': provider, 'api_name': top['api_name'], 'kwargs': kwargs, 'row_count': len(rows), 'csv_path': csv_path, 'raw': raw}
    except Exception as exc:
        msg = config.redact(str(exc).strip() or f'{type(exc).__name__}: SDK 调用失败')
        core.record(provider, False, msg)
        return ({
            'provider': provider, 'kind': 'sdk', 'status': 'error',
            'tool': top['api_name'], 'sdk_kwargs': kwargs, 'candidate_apis': compact_candidates,
            'error': msg, **_limit_error_fields(msg),
            'elapsed_seconds': round(time.monotonic() - tick, 2),
        }, {'provider': provider, 'api_name': top['api_name'], 'kwargs': kwargs, 'error': msg})


async def explore_field(request: ExploreFieldRequest) -> dict:
    """Direct, non-blocking multi-provider probe. Never re-checks or short-circuits on dictionary."""
    request = ExploreFieldRequest.model_validate(request.model_dump())
    c = config.load()
    start = time.monotonic()
    exp_id = 'exp_' + uuid.uuid4().hex[:16]
    mode = _query_mode(request)
    route = _resolve_route(c, request)

    sem = asyncio.Semaphore(4)

    async def probe_one(name: str):
        p = c['providers'][name]
        if not core.available(name, p):
            return ({'provider': name, 'kind': 'mcp' if name in config.MCP_PROVIDERS else 'sdk',
                     'status': 'skipped', 'error': '来源未启用或未配置'},
                    {'provider': name, 'status': 'skipped'})
        timeout = min(request.per_provider_timeout, int(p.get('timeout_seconds', 60)))
        async with sem:
            if name in config.MCP_PROVIDERS:
                return await _probe_mcp_provider(name, request, p, timeout, exp_id)
            return await _probe_sdk_provider(name, request, p, timeout, exp_id)

    results = []
    raws = []
    if request.stop_on_first:
        for name in route:
            entry, raw = await probe_one(name)
            results.append(entry)
            raws.append(raw)
            if entry.get('status') == 'ok':
                break
    else:
        pairs = await asyncio.gather(*(probe_one(name) for name in route))
        for entry, raw in pairs:
            results.append(entry)
            raws.append(raw)

    top_status, ok_providers, partial_providers, error_code = _explore_aggregate_status(results)
    folder = config.ROOT / 'local/explorations'
    folder.mkdir(parents=True, exist_ok=True)
    raw_path = folder / f'{exp_id}.raw.json'
    data_path = folder / f'{exp_id}.json'
    answer = {
        'exploration_id': exp_id,
        'status': top_status,
        'mode': mode,
        'scope': request.scope,
        'request': request.model_dump(),
        'route': route,
        'ok_providers': ok_providers,
        'results': results,
        'elapsed_seconds': round(time.monotonic() - start, 2),
        'fetched_at': core.now(),
        'data_path': str(data_path),
        'raw_path': str(raw_path),
        'next_step': '请横向比对各来源的列名、单位、口径与数值；确认采纳后调用 save_explored_field 一次将一家或多家来源入库。',
    }
    if partial_providers:
        answer['partial_providers'] = partial_providers
    if error_code:
        answer['error_code'] = error_code
    config.write_json(raw_path, config.redact(raws))
    config.write_json(data_path, config.redact(answer))
    return answer


def _verify_evidence(exploration_id: str, sources: list[ExploredSourceBinding]) -> dict:
    path = config.ROOT / 'local/explorations' / f'{exploration_id}.json'
    if not path.exists():
        raise ValueError(f'找不到探索证据 {exploration_id}，请先调用 explore_field')
    evidence = json.loads(path.read_text())
    by_provider = {r['provider']: r for r in evidence.get('results') or []}
    for src in sources:
        rec = by_provider.get(src.provider)
        if not rec:
            raise ValueError(f'探索证据 {exploration_id} 中不包含来源 {src.provider}')
        valid_tools = {rec.get('tool')} | {c.get('api_name') for c in (rec.get('candidate_apis') or [])}
        if src.tool not in valid_tools:
            raise ValueError(f'来源 {src.provider} 在探索证据中未使用工具/接口 {src.tool}')
        if rec.get('status') not in {'ok', 'catalog_hint_only'}:
            raise ValueError(f'来源 {src.provider} 在本次探索状态为 {rec.get("status")}，不能入库')
    return evidence


def save_explored_field(request: SaveExploredFieldRequest) -> dict:
    """Persist one or multiple verified provider bindings from an explore_field run."""
    request = SaveExploredFieldRequest.model_validate(request.model_dump())
    evidence = _verify_evidence(request.exploration_id, request.sources)
    base = dictionary.validate(json.loads(dictionary.PATH.read_text()))

    with config.LOCK:
        user = dictionary._read_user()
        if request.kind == 'metric':
            ds = request.dataset
            field_id = request.field_id
            if field_id in base['datasets'][ds]['fields']:
                raise ValueError(f'字段 {ds}.{field_id} 已存在于内置字典，不允许覆盖')
            recipes = user.setdefault('recipes', {})
            sources_map = {p: [] for p in config.PROVIDERS}
            for src in request.sources:
                rid = f'exp_{src.provider}_{hashlib.sha256(f"{ds}|{field_id}|{src.tool}".encode()).hexdigest()[:12]}'
                if src.provider in config.MCP_PROVIDERS:
                    recipes[rid] = {
                        'provider': src.provider,
                        'dataset': ds,
                        'kind': 'mcp_nl',
                        'method': src.tool,
                        'template': dictionary.EXPLORATION_TEMPLATE,
                        'qualifier': dictionary.EXPLORATION_QUALIFIER,
                        'explored': True,
                    }
                else:
                    recipes[rid] = {
                        'provider': src.provider,
                        'dataset': ds,
                        'kind': 'sdk',
                        'method': src.tool,
                        'params': {},
                        'explored': True,
                    }
                sources_map[src.provider].append({
                    'recipe': rid,
                    'columns': list(src.columns),
                    'multiplier': src.multiplier,
                    'source_unit': src.source_unit or request.unit,
                    'prompt': src.prompt or request.label,
                    'note': src.note or f'{src.provider} ({src.tool}) 探索入库',
                })
            field_def = {
                'label': request.label,
                'unit': request.unit,
                'aliases': list(dict.fromkeys([request.label, *request.aliases])),
                'description': request.description,
                'sources': sources_map,
                'unavailable': {},
                'default_selected': False,
                'evidence_id': request.exploration_id,
            }
            user.setdefault('datasets', {}).setdefault(ds, {}).setdefault('fields', {})[field_id] = field_def
            dictionary._merge(base, user)
            config.write_json(dictionary.user_dictionary_path(), user)
            dictionary.reload_dictionary()
            return {
                'saved': True,
                'kind': 'metric',
                'dataset': ds,
                'field_id': field_id,
                'providers': [s.provider for s in request.sources],
                'evidence_id': request.exploration_id,
            }

        # kind == 'records'
        identity = '|'.join([request.label, evidence.get('scope', 'stock'), *(f'{s.provider}:{s.tool}' for s in request.sources)])
        query_id = 'data_' + hashlib.sha256(identity.encode()).hexdigest()[:16]
        primary = request.sources[0]
        market_hint = 'convertible_bond' if evidence.get('scope') == 'convertible_bond' else 'equity'
        mode = evidence.get('mode', 'single')
        definition = {
            'id': query_id,
            'label': request.label,
            'request': request.label,
            'provider': primary.provider,
            'tool': primary.tool,
            'providers': [{'provider': s.provider, 'tool': s.tool, 'columns': s.columns, 'note': s.note} for s in request.sources],
            'kind': 'mcp_records',
            'columns': {col: {'label': col, 'unit': request.unit} for col in primary.columns},
            'created_at': core.now(),
            'evidence_id': request.exploration_id,
            'schema_version': 2 if mode == 'market' else 1,
            'market_hint': market_hint,
            'query_scope': 'market' if mode == 'market' else 'security',
            'market_kind': 'daily' if mode == 'market' else None,
        }
        user.setdefault('data_queries', {})[query_id] = definition
        dictionary._merge(base, user)
        config.write_json(dictionary.user_dictionary_path(), user)
        dictionary.reload_dictionary()
        return {
            'saved': True,
            'kind': 'records',
            'query_id': query_id,
            'providers': [s.provider for s in request.sources],
            'evidence_id': request.exploration_id,
        }
