"""Provider-native market operations and scalar fallbacks.

All functions run inside the existing worker process.  Market orchestration,
concurrency and cross-provider coverage live in market.py.
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import date

from . import config
from .acquisition import acquire, records
from .basic_info import pick
from .catalog import FIELDS
from .parsing import cn_today_iso, map_rows, norm_date, number, tables


CAPABILITIES = {
    'tushare': {'universe': True, 'calendar': True, 'calendar_mode': 'native', 'native_full': True, 'scalar': True, 'adjusted': True},
    'choice': {'universe': True, 'calendar': True, 'calendar_mode': 'index_derived', 'native_full': True, 'native_batch': True, 'batch_limit': 500, 'scalar': True, 'adjusted': True},
    'akshare': {'universe': True, 'calendar': True, 'calendar_mode': 'native', 'scalar': True, 'adjusted': True},
    'wind': {'universe': False, 'calendar': True, 'calendar_mode': 'index_derived', 'scalar': True, 'adjusted': True},
    'ifind': {'universe': True, 'calendar': True, 'calendar_mode': 'index_derived', 'scalar': True, 'adjusted': True},
    'tdx': {'universe': True, 'calendar': True, 'calendar_mode': 'index_derived', 'scalar': True, 'adjusted': True},
}

# Explicit-symbol history: one ts_code + date-range call per name is cheaper than
# one full-market trade_date dump per day. Cross-section (few days) stays per-day.
TUSHARE_SYMBOL_RANGE_LIMIT = 80
TUSHARE_SYMBOL_RANGE_MIN_DAYS = 8


def tushare_prefers_symbol_range(symbols, trade_dates):
    """True when a bounded symbol list over a long calendar should use ts_code ranges."""
    n_symbols = len(symbols or [])
    n_days = len(trade_dates or [])
    return 0 < n_symbols <= TUSHARE_SYMBOL_RANGE_LIMIT and n_days >= TUSHARE_SYMBOL_RANGE_MIN_DAYS

MARKET_FIELDS = ('open', 'high', 'low', 'close', 'volume', 'amount', 'turnover_rate', 'pre_close', 'pct_change')
# Tushare cb_daily has these four; ytm / conversion_price / outstanding / turnover_rate
# are empty on that daily endpoint and must not be advertised as supported.
CB_VALUATION_FIELDS = ('conversion_value', 'conversion_premium', 'bond_floor', 'bond_floor_premium')
CB_PLACEHOLDER_PRICE_FIELDS = ('open', 'high', 'low', 'close', 'pre_close', 'pct_change')
CB_PLACEHOLDER_FLAG = 'suspend_or_placeholder'
OPTIONAL_UNRETURNED_FIELDS = frozenset({'turnover_rate'})
IDENTITY_COLUMNS = ('symbol', 'ts_code', 'code', 'security_code', '证券代码', '股票代码', '债券代码', '基金代码', '指数代码', '代码', 'Wind代码')
DATE_COLUMNS = ('date', 'trade_date', '日期', '交易日期', '数据日期')
SOURCE_COLUMNS = {
    'open': ('open',), 'high': ('high',), 'low': ('low',), 'close': ('close',),
    'pre_close': ('pre_close',), 'pct_change': ('pct_chg',), 'volume': ('vol',), 'amount': ('amount',),
    'conversion_value': ('cb_value',), 'conversion_premium': ('cb_over_rate',),
    'bond_floor': ('bond_value',), 'bond_floor_premium': ('bond_over_rate',),
}
_EXCHANGE_ALIASES = {'XSHG': 'SH', 'XSHE': 'SZ', 'XBSE': 'BJ'}
_EQUITY_MARKETS = {'SH', 'SZ', 'BJ'}
_INDEX_MARKETS = {'CSI'}
_KNOWN_MARKETS = _EQUITY_MARKETS | _INDEX_MARKETS | set(_EXCHANGE_ALIASES)
STOCK_SYMBOL_RE = r'\d{6}\.(?:SH|SZ|BJ)'
# Longer vendor suffixes first so .SWI is not parsed as .SI.
VENDOR_INDEX_SUFFIXES = frozenset({'TI', 'SI', 'SWI', 'EI', 'CNI'})
VENDOR_INDEX_SUFFIX_ALT = 'SWI|CNI|TI|SI|EI'
VENDOR_INDEX_BODY_RE = r'\d{6}[A-Z]?'
VENDOR_INDEX_SYMBOL_RE = rf'(?:{VENDOR_INDEX_BODY_RE})\.(?:{VENDOR_INDEX_SUFFIX_ALT})'
# CSI suffix, SSE 000xxx.SH indexes (not 000xxx.SZ stocks), SZSE 399xxx.SZ indexes,
# plus vendor indexes: Tonghuashun .TI, Shenwan .SI/.SWI, East Money .EI, CNI .CNI.
# 688xxx.SH are STAR stocks; 000xxx.SZ are Shenzhen main-board stocks.
INDEX_SYMBOL_RE = rf'(?:\d{{6}}\.CSI|000\d{{3}}\.SH|399\d{{3}}\.SZ|{VENDOR_INDEX_SYMBOL_RE})'
SECURITY_SYMBOL_RE = r'\d{6}\.(?:SH|SZ|BJ|CSI)'
_EXPLICIT_SUFFIX_ALT = rf'CSI|SH|SZ|BJ|XSHG|XSHE|XBSE|{VENDOR_INDEX_SUFFIX_ALT}'
_EXPLICIT_SYMBOL_RE = rf'({VENDOR_INDEX_BODY_RE})\.({_EXPLICIT_SUFFIX_ALT})\b'


class MarketUnsupported(RuntimeError):
    pass


MISSING_DATES_PREVIEW = 8


def pack_missing_dates(dates):
    """Keep a short preview of missing dates so large windows do not explode the payload.

    complete/partial still use the original set size via missing_dates_count.
    """
    ordered = sorted({d for d in (dates or []) if d})
    n = len(ordered)
    packed = {'missing_dates': ordered[:MISSING_DATES_PREVIEW], 'missing_dates_count': n}
    if n > MISSING_DATES_PREVIEW:
        packed['missing_dates_range'] = [ordered[0], ordered[-1]]
        packed['missing_dates_omitted'] = n - MISSING_DATES_PREVIEW
        packed['missing_dates_note'] = f'另有 {n - MISSING_DATES_PREVIEW} 个缺失日期未展开'
    return packed


def market_fields_for(scope):
    if scope == 'convertible_bond':
        return MARKET_FIELDS + CB_VALUATION_FIELDS
    return MARKET_FIELDS


def is_cb_halt_placeholder(item):
    """Tushare cb_daily halt/pre-list placeholders: close<=0 and volume==0."""
    close = number(item.get('close'))
    vol = number(item.get('volume') if 'volume' in item else item.get('vol'))
    return close is not None and close <= 0 and vol is not None and vol == 0


def apply_cb_halt_placeholder(row, *, source=None):
    """Null placeholder prices on CB daily rows; keep the row and flag it.

    Zero volume with a non-zero price is left unchanged. Stock/ETF units are
    not touched here.
    """
    src = source if source is not None else row
    if not is_cb_halt_placeholder(src):
        return row
    for field in CB_PLACEHOLDER_PRICE_FIELDS:
        if field in row:
            row[field] = None
    row[CB_PLACEHOLDER_FLAG] = True
    return row


def is_index_symbol(symbol):
    return bool(re.fullmatch(INDEX_SYMBOL_RE, str(symbol or '').upper()))


def is_vendor_index_symbol(symbol):
    return bool(re.fullmatch(VENDOR_INDEX_SYMBOL_RE, str(symbol or '').strip().upper()))


def symbol_body(symbol):
    """Code body including an optional letter (700050B.TI → 700050B)."""
    text = str(symbol or '').strip().upper()
    if '.' in text:
        return text.split('.', 1)[0]
    return text or None


def coerce_symbol_to_requested(value, requested_symbols=None):
    """Honor an explicit suffix; only fill a suffix from the request when the body is unique.

    A CSI request may arrive from vendors as SH000922 / 000922.SH; that is rewritten
    back to the requested .CSI code. 000922.SZ is never treated as the CSI index.
    Vendor suffixes (.TI/.SI/.SWI/.EI/.CNI) are never rewritten to SH/SZ/CSI, and
    801813.SI is never treated as 801813.SWI.
    """
    from .index_series import index_vendor_aliases
    text = str(value or '').strip().upper()
    explicit = re.search(_EXPLICIT_SYMBOL_RE, text)
    requested = list(requested_symbols or [])
    if explicit:
        body = explicit.group(1)
        matches = [s for s in requested if symbol_body(s) == body]
        sym = normalize_symbol(explicit.group(0))
        if len(matches) == 1 and is_index_symbol(matches[0]) and sym in index_vendor_aliases(matches[0]):
            return matches[0]
        return sym
    if re.fullmatch(VENDOR_INDEX_BODY_RE, text) and re.search(r'[A-Z]$', text):
        matches = [s for s in requested if symbol_body(s) == text]
        if len(matches) == 1:
            return normalize_symbol(matches[0]) or matches[0]
        return None
    code_match = re.search(r'(\d{6})', text)
    if not code_match:
        return normalize_symbol(value)
    code = code_match.group(1)
    matches = [s for s in requested if symbol_body(s) == code]
    if len(matches) == 1:
        return normalize_symbol(matches[0]) or matches[0]
    return normalize_symbol(value)


def infer_equity_market(code):
    """Heuristic SH/SZ/BJ for suffix-less 6-digit stock/CB/ETF codes. Never used for .CSI."""
    if code.startswith('11'):
        return 'SH'
    if code.startswith('12'):
        return 'SZ'
    if code.startswith(('4', '8', '92')):
        return 'BJ'
    if code.startswith(('5', '6', '9')):
        return 'SH'
    return 'SZ'


def normalize_symbol(value):
    """Keep an explicit market suffix, including .CSI and vendor index suffixes.

    `.CSI` is never rewritten to SH/SZ/BJ. Vendor suffixes (.TI/.SI/.SWI/.EI/.CNI)
    are preserved, including lettered bodies such as 700050B.TI. Unknown suffixes
    are not invented into an exchange. Suffix-less 6-digit codes still use the
    stock/CB/ETF heuristic.
    """
    if value is None:
        return None
    text = str(value).strip().upper()
    if re.fullmatch(r'[A-Z]\d{6}\.(?:SH|SZ|BJ)', text):
        return text
    vendor = re.search(rf'({VENDOR_INDEX_BODY_RE})\.({VENDOR_INDEX_SUFFIX_ALT})\b', text)
    if vendor:
        return f'{vendor[1]}.{vendor[2]}'
    unknown = re.search(r'(\d{6})\.([A-Z]{1,5})\b', text)
    if unknown and unknown[2] not in _KNOWN_MARKETS:
        return None
    if re.search(r'(\d{6}[A-Z])\.([A-Z]{1,5})\b', text):
        return None
    match = re.search(r'(\d{6})\.(CSI|SH|SZ|BJ|XSHG|XSHE|XBSE)\b', text)
    if match:
        code, market = match[1], match[2]
        market = _EXCHANGE_ALIASES.get(market, market)
        return f'{code}.{market}'
    match = re.search(r'(SH|SZ|BJ)(\d{6})', text)
    if match:
        return f'{match[2]}.{match[1]}'
    match = re.search(r'(\d{6})', text)
    if not match:
        return None
    code = match[1]
    return f'{code}.{infer_equity_market(code)}'


def symbol_for_row(row):
    symbols = {symbol for column in IDENTITY_COLUMNS if (symbol := normalize_symbol(row.get(column)))}
    return next(iter(symbols)) if len(symbols) == 1 else None


def resolve_row_symbol(row, requested_symbols=None):
    """Honor an explicit suffix on the row; fill from the request only when the 6-digit code is unique."""
    requested = list(requested_symbols or [])
    for column in IDENTITY_COLUMNS:
        if row.get(column) in (None, ''):
            continue
        coerced = coerce_symbol_to_requested(row.get(column), requested)
        if coerced:
            return coerced
    return symbol_for_row(row)


def is_cb_symbol(symbol):
    return bool(re.fullmatch(r'(?:11\d{4}\.SH|12\d{4}\.SZ)', str(symbol or '').upper()))


def is_etf_symbol(symbol):
    return bool(re.fullmatch(r'(?:5[1-8]\d{4}\.SH|15\d{4}\.SZ)', str(symbol or '').upper()))


def symbol_matches_scope(symbol, scope):
    if scope == 'convertible_bond':
        return is_cb_symbol(symbol)
    if scope == 'etf':
        return is_etf_symbol(symbol)
    if scope == 'index':
        return is_index_symbol(symbol)
    return not is_cb_symbol(symbol) and not is_etf_symbol(symbol) and not is_index_symbol(symbol)


def _result(data, raw, strategy, complete=True, **extra):
    return {
        'data': data, 'raw': raw, 'strategy': strategy, 'complete': complete,
        'source_reported_rows': len(data), 'notes': [], **extra,
    }


def _paged(method, args, limit):
    rows = []
    raw = []
    truncated = False
    for offset in range(0, limit * 100, limit):
        frame = method(**args, limit=limit, offset=offset)
        batch = records(frame)
        raw.extend(batch)
        rows.extend(batch)
        if len(batch) < limit:
            break
    else:
        truncated = True
    return rows, raw, truncated


def _tushare_universe(sdk, scope, call):
    rows = []
    raw = {}
    truncated = False
    if scope == 'stock':
        for status in ('L', 'D', 'P'):
            frame = sdk.stock_basic(exchange='', list_status=status, fields='ts_code,name,list_date,delist_date')
            part = records(frame)
            raw[status] = part
            rows.extend(part)
            truncated |= len(part) >= 6000
    elif scope == 'etf':
        delist_map = {}
        try:
            df_del = sdk.fund_basic(market='E', status='D', fields='ts_code,delist_date')
            for item in records(df_del):
                sym = normalize_symbol(item.get('ts_code'))
                dd = norm_date(item.get('delist_date'))
                if sym and dd:
                    delist_map[sym] = dd
        except Exception:
            pass
        for status in ('L', 'D'):
            frame = sdk.etf_basic(list_status=status, fields='ts_code,csname,list_date,list_status')
            part = records(frame)
            raw[status] = part
            for item in part:
                sym = normalize_symbol(item.get('ts_code'))
                rows.append({
                    'ts_code': item.get('ts_code'),
                    'name': item.get('csname'),
                    'list_date': item.get('list_date'),
                    'delist_date': delist_map.get(sym) if status == 'D' else None,
                })
            truncated |= len(part) >= 5000
    else:
        frame = sdk.cb_basic(fields='ts_code,bond_short_name,list_date,delist_date')
        rows = records(frame)
        raw['all'] = rows
        truncated = len(rows) >= 2000
    merged = {}
    conflicts = []
    for item in rows:
        symbol = normalize_symbol(item.get('ts_code'))
        if not symbol or not symbol_matches_scope(symbol, scope):
            continue
        entry = merged.setdefault(symbol, {'symbol': symbol, 'name': None, 'list_date': None, 'delist_date': None})
        values = {
            'name': item.get('name') or item.get('bond_short_name'),
            'list_date': norm_date(item.get('list_date')),
            'delist_date': norm_date(item.get('delist_date')),
        }
        for field, value in values.items():
            if value is None:
                continue
            if entry[field] is not None and entry[field] != value:
                conflicts.append({'symbol': symbol, 'field': field, 'values': [entry[field], value]})
            else:
                entry[field] = value
    data = sorted(merged.values(), key=lambda row: row['symbol'])
    complete = bool(data) and not truncated
    return _result(data, raw, 'native_full', complete, truncated=truncated,
                   universe_complete=complete, conflicts=conflicts, upstream='Tushare security directory')


def _tushare_calendar(sdk, call):
    exchange = call.get('exchange') or 'SSE'
    frame = sdk.trade_cal(exchange=exchange, start_date=call['start_date'].replace('-', ''),
                          end_date=call['end_date'].replace('-', ''),
                          fields='exchange,cal_date,is_open,pretrade_date')
    rows = records(frame)
    open_rows = []
    for row in rows:
        if str(row.get('is_open')) in {'1', '1.0'}:
            day = norm_date(row.get('cal_date'))
            if day:
                open_rows.append({
                    'date': day,
                    'exchange': row.get('exchange') or exchange,
                    'is_open': True,
                    'pretrade_date': norm_date(row.get('pretrade_date')),
                })
    open_rows.sort(key=lambda item: item['date'])
    dates = [item['date'] for item in open_rows]
    notes = []
    complete = bool(dates)
    if not dates:
        notes.append(f'Tushare trade_cal({exchange}) 返回 0 个交易日，不视为成功。')
    return {'dates': dates, 'data': open_rows, 'raw': rows, 'complete': complete,
            'calendar_mode': 'native', 'strategy': 'native_full',
            'upstream': f'Tushare trade_cal ({exchange})', 'notes': notes}


def _calendar_rows_from_dates(dates, exchange):
    return [{'date': day, 'exchange': exchange, 'is_open': True, 'pretrade_date': None} for day in dates]


def _akshare_trade_calendar_frame(sdk):
    tried = []
    for name in ('tool_trade_date_hist_sina', 'calendar_trade_date_hist_sina', 'tool_trade_date_hist'):
        fn = getattr(sdk, name, None)
        tried.append(name)
        if callable(fn):
            return fn(), name
    raise RuntimeError('AKShare 无可用交易日历函数（已尝试 ' + '/'.join(tried) + '）')


def _akshare_calendar(sdk, call):
    exchange = call.get('exchange') or 'SSE'
    try:
        frame, fn_name = _akshare_trade_calendar_frame(sdk)
    except Exception as exc:
        raise RuntimeError(f'AKShare 交易日历失败：{type(exc).__name__}: {str(exc).strip() or "空错误"}') from exc
    raw = records(frame)
    all_dates = sorted({d for row in raw if (d := norm_date(row.get('trade_date')))})
    start_date, end_date = call['start_date'], call['end_date']
    dates = [d for d in all_dates if start_date <= d <= end_date]
    notes = []
    complete = bool(dates)
    if not dates:
        notes.append(f'AKShare {fn_name} 在 {start_date}～{end_date} 返回 0 个交易日。')
    if all_dates and end_date > all_dates[-1]:
        complete = False
        notes.append(f'AKShare 新浪交易日历当前覆盖至 {all_dates[-1]}，请求结束日期 {end_date} 超出已发布范围。')
    return {'dates': dates, 'data': _calendar_rows_from_dates(dates, exchange), 'raw': raw[-30:] if len(raw) > 500 else raw,
            'complete': complete, 'calendar_mode': 'native', 'strategy': 'native_full',
            'upstream': f'AKShare {fn_name}', 'notes': notes}


def _index_calendar_notes(provider_label, end_date):
    notes = [f'{provider_label}无独立交易日历接口，本次通过上证指数(000001.SH)历史日线日期推导交易日。']
    if end_date > date.today().isoformat():
        notes.append('指数推导日历仅包含已发生的历史交易日，不包含未来节假日安排。')
    return notes


def _wind_calendar(remote, call):
    exchange = call.get('exchange') or 'SSE'
    start_date, end_date = call['start_date'], call['end_date']
    raw = remote.call('get_stock_kline', {'windcode': '000001.SH', 'begin_date': start_date, 'end_date': end_date, 'period': '10'})
    dates = sorted({
        d for row, _ in tables(raw)
        if (d := norm_date(row.get('TIME') or row.get('date') or row.get('日期')))
        and start_date <= d <= end_date
    })
    complete = bool(dates) and end_date <= date.today().isoformat()
    return {'dates': dates, 'data': _calendar_rows_from_dates(dates, exchange), 'raw': raw,
            'complete': complete, 'calendar_mode': 'index_derived', 'strategy': 'index_derived',
            'upstream': 'Wind MCP get_stock_kline (000001.SH)',
            'notes': _index_calendar_notes('Wind MCP ', end_date)}


def _tdx_calendar(remote, call):
    exchange = call.get('exchange') or 'SSE'
    start_date, end_date = call['start_date'], call['end_date']
    raw_pages = []
    dates_set = set()
    page_size = 1000
    for page in range(20):
        raw = remote.call('tdx_kline', {
            'code': '000001', 'setcode': '1', 'period': '4',
            'wantNum': str(page_size), 'startxh': str(page * page_size),
        })
        raw_pages.append(raw)
        page_dates = [
            d for row, _ in tables(raw)
            if (d := norm_date(row.get('Data') or row.get('date') or row.get('日期')))
        ]
        if not page_dates:
            break
        for d in page_dates:
            if start_date <= d <= end_date:
                dates_set.add(d)
        if min(page_dates) <= start_date or len(page_dates) < page_size:
            break
    dates = sorted(dates_set)
    complete = bool(dates) and end_date <= date.today().isoformat()
    return {'dates': dates, 'data': _calendar_rows_from_dates(dates, exchange), 'raw': raw_pages,
            'complete': complete, 'calendar_mode': 'index_derived', 'strategy': 'index_derived',
            'upstream': '通达信 MCP tdx_kline (000001.SH)',
            'notes': _index_calendar_notes('通达信 MCP ', end_date)}


def _choice_calendar(remote, call):
    exchange = call.get('exchange') or 'SSE'
    start_date, end_date = call['start_date'], call['end_date']
    raw = remote.call('mx_index_block_finance_data', {
        'query': f'上证指数 000001.SH {start_date}至{end_date} 每日收盘价'
    })
    dates = sorted({
        d for row, _ in tables(raw)
        if (d := norm_date(row.get('date') or row.get('日期') or row.get('交易日期')))
        and start_date <= d <= end_date
    })
    complete = bool(dates) and end_date <= date.today().isoformat()
    return {'dates': dates, 'data': _calendar_rows_from_dates(dates, exchange), 'raw': raw,
            'complete': complete, 'calendar_mode': 'index_derived', 'strategy': 'index_derived',
            'upstream': '东方财富妙想 MCP mx_index_block_finance_data (000001.SH)',
            'notes': _index_calendar_notes('东方财富妙想 MCP ', end_date)}


def _ifind_calendar(remote, call):
    exchange = call.get('exchange') or 'SSE'
    start_date, end_date = call['start_date'], call['end_date']
    # Requesting volume (not close) is critical: iFinD forward-fills close on weekends,
    # whereas volume is blank on non-trading days.
    raw = remote.call('get_security_indicators', {
        'market': '指数',
        'query': f'上证指数 000001.SH {start_date}至{end_date} 每日成交量',
    })
    dates_set = set()
    for row, units in tables(raw):
        d = norm_date(row.get('日期') or row.get('date') or row.get('交易日期'))
        if not d or not (start_date <= d <= end_date):
            continue
        vol_val = next((v for k, v in row.items() if '成交量' in str(k) or 'volume' in str(k).lower()), None)
        vol = number(vol_val)
        if vol is not None and vol > 0:
            dates_set.add(d)
    dates = sorted(dates_set)
    complete = bool(dates) and end_date <= date.today().isoformat()
    return {'dates': dates, 'data': _calendar_rows_from_dates(dates, exchange), 'raw': raw,
            'complete': complete, 'calendar_mode': 'index_derived', 'strategy': 'index_derived',
            'upstream': 'iFinD MCP get_security_indicators (000001.SH 成交量)',
            'notes': _index_calendar_notes('iFinD MCP ', end_date)}


def _tushare_daily_cache_enabled(sdk):
    if os.environ.get('MCP_TRAVELER_DISABLE_DAILY_CACHE') == '1':
        return False
    return bool(getattr(sdk, '_enable_daily_cache', False)) or type(sdk).__module__.startswith('tushare')


def _cached_day_missing_required_columns(cache_kind, cached, required_columns):
    """True when a convertible-bond day cache lacks a column this request needs.

    Stock/ETF caches are never treated as incomplete here. A close-only CB
    request still hits an old file that already has close.
    """
    if cache_kind != 'convertible_bond_daily' or not required_columns:
        return False
    present = set(cached[0] if cached and isinstance(cached[0], dict) else {})
    return any(column not in present for column in required_columns)


def _tushare_cached_day(sdk, cache_kind, day, method, args, limit, required_columns=None):
    """Fetch a single Tushare trade_date with immutable disk cache for past dates."""
    use_cache = _tushare_daily_cache_enabled(sdk) and day < cn_today_iso()
    cache_path = config.ROOT / 'local/cache/tushare_daily' / f'{cache_kind}_{day}.json'
    if use_cache and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            if isinstance(cached, list) and cached and not _cached_day_missing_required_columns(
                    cache_kind, cached, required_columns):
                return cached, {'cached': True, 'row_count': len(cached), 'trade_date': day}, False
        except Exception:
            pass
    part, evidence, hit_limit = _paged(method, args, limit)
    if use_cache and part and not hit_limit:
        try:
            config.write_json(cache_path, part)
        except Exception:
            pass
    return part, evidence, hit_limit


def _tushare_price_row(item, fields, scope):
    symbol = normalize_symbol(item.get('ts_code'))
    actual = norm_date(item.get('trade_date'))
    if not symbol or not actual:
        return None
    row = {'symbol': symbol, 'date': actual}
    for field in fields:
        column = SOURCE_COLUMNS.get(field, (field,))[0]
        value = number(item.get(column))
        if value is not None and field == 'volume' and scope == 'stock':
            value *= 100
        if value is not None and field == 'amount':
            value *= 1000 if scope in {'stock', 'etf'} else 10000
        row[field] = value
    if scope == 'convertible_bond':
        apply_cb_halt_placeholder(row, source=item)
    return row


def _tushare_daily_by_symbol(sdk, scope, call, method, adj_method, fields, req_fields_str, limit):
    """Fetch a bounded symbol list by ts_code + date range instead of full-market trade_date dumps."""
    from concurrent.futures import ThreadPoolExecutor

    symbols = list(dict.fromkeys(call.get('symbols') or []))
    trade_dates = list(call.get('trade_dates') or [call['start_date']])
    allowed_dates = set(trade_dates)
    start = min(trade_dates)
    end = max(trade_dates)
    adjust = call.get('adjust', 'none')
    supports_adj = scope in {'stock', 'etf'} and adj_method is not None and adjust != 'none'
    selected = set(fields)
    anchor_date = call.get('adjustment_anchor_date')
    if adjust == 'qfq' and supports_adj and not anchor_date:
        raise RuntimeError('前复权缺少截至当前的锚点交易日')

    def _fetch_one(symbol):
        try:
            args = {
                'ts_code': symbol,
                'start_date': start.replace('-', ''),
                'end_date': end.replace('-', ''),
                'fields': req_fields_str,
            }
            part, evidence, hit = _paged(method, args, limit)
            factors, factor_ev, factor_hit = [], None, False
            if supports_adj:
                factors, factor_ev, factor_hit = _paged(
                    adj_method, {'ts_code': symbol, 'fields': 'ts_code,trade_date,adj_factor'}, 6000)
            return symbol, part, evidence, hit, factors, factor_ev, factor_hit, None
        except Exception as exc:
            return symbol, [], {'error': str(exc)[:240]}, False, [], None, False, str(exc)[:240]

    rows = []
    raw = []
    truncated = False
    symbol_errors = {}
    workers = min(6, len(symbols))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fetched = list(pool.map(_fetch_one, symbols))
    else:
        fetched = [_fetch_one(symbol) for symbol in symbols]

    for symbol, part, evidence, hit, factor_rows, factor_ev, factor_hit, fetch_error in fetched:
        truncated |= hit or factor_hit
        raw.append({'symbol': symbol, 'start_date': start, 'end_date': end, 'rows': evidence, 'mode': 'symbol_range'})
        if fetch_error:
            symbol_errors[symbol] = fetch_error
            continue
        try:
            factor_by_date = {}
            if supports_adj:
                raw[-1]['factors'] = factor_ev
                for item in factor_rows:
                    day = norm_date(item.get('trade_date'))
                    factor = number(item.get('adj_factor'))
                    if day and factor is not None:
                        factor_by_date[day] = factor
                if adjust == 'qfq':
                    eligible = [(day, factor) for day, factor in factor_by_date.items() if day <= anchor_date]
                    anchor = sorted(eligible)[-1][1] if eligible else None
                else:
                    ordered = sorted(factor_by_date.items())
                    anchor = ordered[0][1] if ordered else None
                if not anchor:
                    raise RuntimeError(f'{symbol}复权因子无效或完整历史为空')
            for item in part:
                row = _tushare_price_row(item, fields, scope)
                if not row or row['symbol'] != symbol or row['date'] not in allowed_dates:
                    continue
                if not symbol_matches_scope(row['symbol'], scope):
                    continue
                if supports_adj:
                    factor = factor_by_date.get(row['date'])
                    if factor is None:
                        raise RuntimeError(f'{symbol}在{row["date"]}缺少复权因子')
                    ratio = factor / anchor
                    for field in ('open', 'high', 'low', 'close', 'pre_close'):
                        if field in selected and row.get(field) is not None:
                            row[field] *= ratio
                rows.append(row)
        except Exception as exc:
            symbol_errors[symbol] = str(exc)[:240]
            rows[:] = [row for row in rows if row['symbol'] != symbol]

    for row in rows:
        if row.get('pct_change') is None and 'pct_change' in selected and row.get('close') and row.get('pre_close'):
            row['pct_change'] = 100 * (row['close'] / row['pre_close'] - 1)
    rows.sort(key=lambda row: (row['date'], row['symbol']))
    seen = {row['symbol'] for row in rows}
    missing_symbols = [symbol for symbol in symbols if symbol not in seen]
    complete = not truncated and not missing_symbols and not symbol_errors
    return _result(
        rows, raw, 'native_range', complete, truncated=truncated,
        missing_symbols=missing_symbols, symbol_errors=symbol_errors or None,
        upstream='Tushare Pro symbol-range daily',
        actual_trade_dates=sorted({row['date'] for row in rows}),
        notes=[] if complete else ['按证券区间取数未取全，不能当作完整成功'],
    )


def _tushare_daily(sdk, scope, call):
    from concurrent.futures import ThreadPoolExecutor

    dataset = {'stock': 'daily_prices', 'convertible_bond': 'cb_daily', 'etf': 'etf_daily'}[scope]
    method = getattr(sdk, {'stock': 'daily', 'convertible_bond': 'cb_daily', 'etf': 'fund_daily'}[scope])
    adj_method = getattr(sdk, 'adj_factor', None) if scope == 'stock' else (getattr(sdk, 'fund_adj', None) if scope == 'etf' else None)
    limit = 6000 if scope == 'stock' else 2000
    fields = list(call['fields'])
    source_fields = ['ts_code', 'trade_date'] + list(dict.fromkeys(
        SOURCE_COLUMNS[field][0] for field in fields if field in SOURCE_COLUMNS))
    # Cache with full standard columns when caching is enabled so any field subset hits the same cache.
    all_std_cols = ['ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'pre_close', 'pct_chg', 'vol', 'amount']
    if scope == 'convertible_bond':
        all_std_cols += ['bond_value', 'bond_over_rate', 'cb_value', 'cb_over_rate']
    req_fields_str = ','.join(all_std_cols) if _tushare_daily_cache_enabled(sdk) and set(source_fields) <= set(all_std_cols) else ','.join(source_fields)
    symbols = set(call.get('symbols') or [])
    selected = set(fields)
    rows = []
    raw = []
    truncated = False
    adjust = call.get('adjust', 'none')
    supports_adj = scope in {'stock', 'etf'}
    factor_rows_by_date = {}
    trade_dates = list(call.get('trade_dates') or [call['start_date']])
    if tushare_prefers_symbol_range(symbols, trade_dates):
        return _tushare_daily_by_symbol(
            sdk, scope, call, method, adj_method, fields, req_fields_str, limit)

    def _fetch_one_day(day):
        args = {'trade_date': day.replace('-', ''), 'fields': req_fields_str}
        part, evidence, hit_l1 = _tushare_cached_day(
            sdk, f'{scope}_daily', day, method, args, limit,
            required_columns=source_fields if scope == 'convertible_bond' else None,
        )
        f_rows, f_ev, hit_l2 = [], None, False
        if adjust != 'none' and supports_adj and adj_method is not None:
            f_rows, f_ev, hit_l2 = _tushare_cached_day(
                sdk,
                f'{scope}_adj',
                day,
                adj_method,
                {'trade_date': day.replace('-', ''), 'fields': 'ts_code,trade_date,adj_factor'},
                6000,
            )
        return day, part, evidence, hit_l1, f_rows, f_ev, hit_l2

    if len(trade_dates) > 1 and _tushare_daily_cache_enabled(sdk):
        with ThreadPoolExecutor(max_workers=min(6, len(trade_dates))) as pool:
            day_results = list(pool.map(_fetch_one_day, trade_dates))
    else:
        day_results = [_fetch_one_day(day) for day in trade_dates]

    for day, part, evidence, hit_l1, factor_rows, factor_evidence, hit_l2 in day_results:
        truncated |= hit_l1 or hit_l2
        entry = {'trade_date': day, 'rows': evidence}
        factors = {}
        if adjust != 'none' and supports_adj and adj_method is not None:
            entry['factors'] = factor_evidence
            factor_rows_by_date[day] = factor_rows
            factors = {normalize_symbol(row.get('ts_code')): (number(row.get('adj_factor')), norm_date(row.get('trade_date'))) for row in factor_rows}
        for item in part:
            row = _tushare_price_row(item, fields, scope)
            if not row or not symbol_matches_scope(row['symbol'], scope) or (symbols and row['symbol'] not in symbols):
                continue
            if adjust != 'none' and supports_adj:
                factor, _ = factors.get(row['symbol'], (None, None))
                if factor is None:
                    if 0 < len(symbols) <= 20:
                        raise RuntimeError(f'{row["symbol"]}在{row["date"]}缺少复权因子')
                    continue
                row['_adj_factor'] = factor
            rows.append(row)
        raw.append(entry)
    if adjust != 'none' and supports_adj and adj_method is not None:
        grouped = defaultdict(list)
        for row in rows:
            grouped[row['symbol']].append(row)
        anchor_date = call.get('adjustment_anchor_date')
        if adjust == 'qfq' and not anchor_date:
            raise RuntimeError('前复权缺少截至当前的锚点交易日')
        anchor_factors = {}
        if adjust == 'qfq':
            anchor_rows = factor_rows_by_date.get(anchor_date)
            if anchor_rows is None:
                anchor_rows, evidence, hit_limit = _paged(
                    adj_method,
                    {'trade_date': anchor_date.replace('-', ''), 'fields': 'ts_code,trade_date,adj_factor'},
                    6000)
                raw.append({'adjustment_anchor_date': anchor_date, 'factors': evidence})
                truncated |= hit_limit
            anchor_factors = {
                symbol: factor for item in anchor_rows
                if (symbol := normalize_symbol(item.get('ts_code'))) and symbol_matches_scope(symbol, scope)
                and (factor := number(item.get('adj_factor'))) is not None
            }
        for symbol, group in grouped.items():
            if adjust == 'qfq':
                anchor = anchor_factors.get(symbol)
            elif len(grouped) > 20:
                # Tushare adj_factor / fund_adj is already cumulative from listing day (1.0);
                # avoid N=1700~5000 serial per-symbol factor history requests on full-market hfq.
                anchor = 1.0
            else:
                anchor = None
            if not anchor:
                # Delisted securities may be absent from the latest all-market factor table.
                # Full per-symbol history also gives hfq its true first-factor anchor.
                history, evidence, hit_limit = _paged(
                    adj_method, {'ts_code': symbol, 'fields': 'ts_code,trade_date,adj_factor'}, 6000)
                raw.append({'symbol': symbol, 'adjustment_anchor_date': anchor_date, 'factor_history': evidence})
                truncated |= hit_limit
                factors = sorted(
                    (day, factor) for item in history
                    if (day := norm_date(item.get('trade_date')))
                    and (adjust != 'qfq' or day <= anchor_date)
                    and (factor := number(item.get('adj_factor'))) is not None
                )
                if factors:
                    anchor = factors[-1 if adjust == 'qfq' else 0][1]
            if not anchor:
                raise RuntimeError(f'{symbol}复权因子无效或完整历史为空')
            for row in group:
                ratio = row['_adj_factor'] / anchor
                for field in ('open', 'high', 'low', 'close', 'pre_close'):
                    if field in selected and row.get(field) is not None:
                        row[field] *= ratio
                row.pop('_adj_factor', None)
    for row in rows:
        row.pop('_adj_factor', None)
        if row.get('pct_change') is None and 'pct_change' in selected and row.get('close') and row.get('pre_close'):
            row['pct_change'] = 100 * (row['close'] / row['pre_close'] - 1)
    rows.sort(key=lambda row: (row['date'], row['symbol']))
    return _result(rows, raw, 'native_full', not truncated, truncated=truncated,
                   upstream='Tushare Pro market daily', actual_trade_dates=sorted({row['date'] for row in rows}))


def _compact_column(value):
    return re.sub(r'[\s_（）()：:，,.\-]', '', str(value)).lower()


def _custom_field(row, units, names):
    targets = {_compact_column(name) for name in names}
    for key, value in row.items():
        clean = re.sub(r'^20\d{2}年(?:(?:\d{1,2})月)?(?:\d{1,2}日)?', '', str(key))
        clean = re.sub(r'[（(]?(?:交易日|日期)[:：]?\d{8}[）)]?', '', clean)
        if _compact_column(clean) in targets:
            parsed = number(value, units.get(key, ''))
            if parsed is not None:
                return parsed
    return None


def _choice_factor_label(scope, adjust):
    if adjust == 'qfq':
        return '前复权因子(定点复权)' if scope == 'stock' else '复权因子(前)'
    if adjust == 'hfq':
        return '复权因子(后)'
    return None


def _is_choice_factor_key(key, adjust):
    k = _compact_column(key)
    if adjust == 'qfq':
        return '前复权因子' in k or ('复权因子' in k and '前' in k)
    if adjust == 'hfq':
        return '后复权因子' in k or ('复权因子' in k and '后' in k)
    return False


def _choice_question(scope, call):
    market = {'stock': 'A股', 'convertible_bond': '可转债', 'etf': 'ETF基金', 'index': '中证指数'}[scope]
    symbols = call.get('symbols')
    entity = '全部' + market if not symbols else market + '证券' + '、'.join(symbols)
    labels = {'open': '开盘价', 'high': '最高价', 'low': '最低价', 'close': '收盘价', 'volume': '成交量',
              'amount': '成交金额', 'turnover_rate': '换手率', 'pre_close': '前收盘价', 'pct_change': '涨跌幅'}
    field_list = [labels[field] for field in call['fields']]
    adjust = call.get('adjust', 'none')
    factor_label = _choice_factor_label(scope, adjust) if scope in {'stock', 'etf'} else None
    if factor_label:
        field_list.append(factor_label)
    fields = '、'.join(field_list)
    return (f'查询{entity}在{call["start_date"]}至{call["end_date"]}的{fields}。'
            '返回逐证券逐交易日完整记录表，每行必须有证券代码和实际交易日（YYYY-MM-DD），数值保留单位。'
            '不要用摘要、统计数或前若干条样例代替完整结果；如只能返回部分数据，必须明确总数量和截断原因。')


def _choice_daily(remote, scope, call):
    tool = {'stock': 'mx_ashare_finance_data', 'convertible_bond': 'mx_bond_finance_data', 'etf': 'mx_fund_finance_data', 'index': 'mx_ashare_finance_data'}[scope]
    raw = remote.call(tool, {'query': _choice_question(scope, call)})
    skipped = 0
    dataset = {'stock': 'daily_prices', 'convertible_bond': 'cb_daily', 'etf': 'etf_daily', 'index': 'daily_prices'}[scope]
    expected_dates = sorted(call.get('trade_dates') or ([call['start_date']] if call.get('start_date') == call.get('end_date') else []))
    default_date = expected_dates[0] if len(expected_dates) == 1 else None
    requested_fields = list(call['fields'])
    adjust = call.get('adjust', 'none')
    need_adj = adjust in {'qfq', 'hfq'} and scope in {'stock', 'etf'}
    adj_price_fields = [f for f in ('open', 'high', 'low', 'close', 'pre_close') if f in requested_fields]

    # Merge all sheets by (symbol, date) so OHLC and adjustment factor sheets combine cleanly.
    merged_rows = {}
    factors_by_key = {}

    def _put_row(sym, d, field_vals, factor_val=None):
        entry = merged_rows.setdefault((sym, d), {'symbol': sym, 'date': d})
        for f, v in field_vals.items():
            if v is not None and entry.get(f) is None:
                entry[f] = v
        if factor_val is not None:
            factors_by_key[(sym, d)] = factor_val

    text_blocks = [c.get('text', '') for c in (raw.get('content') or []) if isinstance(c, dict) and c.get('type') == 'text']
    matrix_parsed = False
    for text in text_blocks:
        try:
            obj = json.loads(text)
        except Exception:
            continue
        sheets = obj.get('data') if isinstance(obj, dict) and isinstance(obj.get('data'), list) else []
        for sheet in sheets:
            cols = sheet.get('columns') if isinstance(sheet, dict) else None
            items = sheet.get('items') if isinstance(sheet, dict) else None
            if not (isinstance(cols, list) and isinstance(items, list) and cols and items):
                continue
            header0 = str(cols[0]).strip()
            requested_syms = call.get('symbols') or []
            header0_sym = coerce_symbol_to_requested(header0, requested_syms)
            header0_date = norm_date(re.sub(r'[（(]日[）)]$', '', header0))
            col_syms = [coerce_symbol_to_requested(h, requested_syms) for h in cols[1:]]
            item_syms = [coerce_symbol_to_requested(it[0], requested_syms) if isinstance(it, list) and it else None for it in items]
            col_dates = [norm_date(re.sub(r'[（(]日[）)]$', '', str(h).strip())) for h in cols[1:]]

            if header0_sym and any(col_dates):
                # Per-symbol multi-date sheet: columns = [sym_header, date1, date2, ...], items = [[field, v1, v2, ...], ...]
                matrix_parsed = True
                if not symbol_matches_scope(header0_sym, scope):
                    skipped += 1
                    continue
                for col_idx, d in enumerate(col_dates, 1):
                    if not d:
                        continue
                    row_map = {str(it[0]): it[col_idx] for it in items if isinstance(it, list) and col_idx < len(it)}
                    fvals = {field: _extract_named_field(row_map, {}, field) for field in requested_fields}
                    fac = next((number(v) for k, v in row_map.items() if need_adj and _is_choice_factor_key(k, adjust) and number(v) is not None), None)
                    _put_row(header0_sym, d, fvals, fac)
            elif any(col_syms) and not any(col_dates):
                # Cross-section sheet: columns = [date_or_label, sym1, sym2, ...], items = [[field, v1, v2, ...], ...]
                matrix_parsed = True
                sheet_date = header0_date or default_date
                for col_idx, sym in enumerate(col_syms, 1):
                    if not sym or not symbol_matches_scope(sym, scope) or not sheet_date:
                        skipped += 1
                        continue
                    row_map = {str(it[0]): it[col_idx] for it in items if isinstance(it, list) and col_idx < len(it)}
                    fvals = {field: _extract_named_field(row_map, {}, field) for field in requested_fields}
                    fac = next((number(v) for k, v in row_map.items() if need_adj and _is_choice_factor_key(k, adjust) and number(v) is not None), None)
                    _put_row(sym, sheet_date, fvals, fac)
            elif any(col_dates) and any(item_syms):
                # Single-metric time-series sheet: columns = [metric_label, date1, date2, ...], items = [[sym1, v1, v2, ...], ...]
                matrix_parsed = True
                is_fac_sheet = need_adj and _is_choice_factor_key(header0, adjust)
                matched_field = None
                if not is_fac_sheet:
                    matched_field = next((f for f in requested_fields if _extract_named_field({header0: '1'}, {}, f) is not None), None)
                    if matched_field is None and len(requested_fields) == 1:
                        matched_field = requested_fields[0]
                for it in items:
                    if not isinstance(it, list) or not it:
                        continue
                    sym = coerce_symbol_to_requested(it[0], requested_syms)
                    if not sym or not symbol_matches_scope(sym, scope):
                        skipped += 1
                        continue
                    for col_idx, d in enumerate(col_dates, 1):
                        if not d or col_idx >= len(it):
                            continue
                        val = number(it[col_idx])
                        if val is None:
                            continue
                        if is_fac_sheet:
                            _put_row(sym, d, {}, val)
                        elif matched_field:
                            _put_row(sym, d, {matched_field: val})

    if not matrix_parsed:
        table = tables(raw)
        requested_syms = call.get('symbols') or []
        for source, units in table:
            symbol = resolve_row_symbol(source, requested_syms)
            actual = next((d for key in DATE_COLUMNS if (d := norm_date(source.get(key)))), None) or default_date
            if not symbol or not symbol_matches_scope(symbol, scope) or not actual:
                skipped += 1
                continue
            standard = [field for field in requested_fields if field in FIELDS[dataset]]
            mapped, _ = map_rows([(source, units)], standard, symbol, dataset, bindings=None)
            fvals = {field: mapped[0].get(field) if mapped else None for field in standard}
            for field in requested_fields:
                if fvals.get(field) is None:
                    fvals[field] = _extract_named_field(source, units, field)
            fac = next((number(v, units.get(k, '')) for k, v in source.items() if need_adj and _is_choice_factor_key(k, adjust) and number(v, units.get(k, '')) is not None), None)
            _put_row(symbol, actual, fvals, fac)

    data = []
    for (sym, d), row in sorted(merged_rows.items()):
        if not any(row.get(f) is not None for f in requested_fields):
            continue
        if need_adj and adj_price_fields:
            fac = factors_by_key.get((sym, d))
            if fac is None:
                raise RuntimeError(f'妙想 MCP 未返回 {sym} 在 {d} 的{adjust}复权因子，无法完成复权计算')
            for pf in adj_price_fields:
                if row.get(pf) is not None:
                    row[pf] = round(row[pf] * fac, 6)
        data.append(row)
    from .coverage import coverage
    cov = coverage(raw, data)
    expected_symbols = set(call.get('symbols') or [])
    actual_symbols = {row['symbol'] for row in data}
    missing_symbols = sorted(expected_symbols - actual_symbols)
    missing_fields = sorted({field for field in requested_fields if any(row.get(field) is None for row in data)})
    expected_date_set = set(call.get('trade_dates') or [])
    actual_dates = {row['date'] for row in data}
    missing_dates = sorted(expected_date_set - actual_dates)
    reported = cov['source_reported_rows']
    count_mismatch = reported is not None and reported != len(data)
    complete = not skipped and not missing_symbols and not missing_fields and not missing_dates and not count_mismatch and cov['status'] != 'partial'
    strategy = 'native_full' if not call.get('symbols') else 'native_batch'
    dates_pack = pack_missing_dates(missing_dates)
    return _result(data, raw, strategy, complete, truncated=cov['status'] == 'partial' or count_mismatch, skipped_rows=skipped,
                   missing_symbols=missing_symbols, missing_fields=missing_fields, **dates_pack,
                   source_reported_rows=reported, upstream='东方财富妙想 MCP', actual_trade_dates=sorted(actual_dates))


FIELD_CN_ALIASES = {
    'open': ('open', '开盘价', '今开'),
    'high': ('high', '最高价'),
    'low': ('low', '最低价'),
    'close': ('close', '收盘价', '最新价'),
    'volume': ('volume', 'vol', '成交量'),
    'amount': ('amount', '成交额', '成交金额'),
    'turnover_rate': ('turnover_rate', '换手率'),
    'pre_close': ('pre_close', '前收盘价', '昨收', '昨收盘价'),
    'pct_change': ('pct_change', 'pct_chg', '涨跌幅', '日涨跌幅'),
    'conversion_value': ('conversion_value', 'cb_value', '转股价值', '转换价值'),
    'conversion_premium': ('conversion_premium', 'cb_over_rate', '转股溢价率'),
    'bond_floor': ('bond_floor', 'bond_value', '纯债价值', '债底'),
    'bond_floor_premium': ('bond_floor_premium', 'bond_over_rate', '纯债溢价率'),
}


def _extract_named_field(row, units, field):
    names = FIELD_CN_ALIASES.get(field, (field,))
    val = _custom_field(row, units, names)
    if val is not None:
        return val
    targets = {_compact_column(n) for n in names}
    for key, raw_val in row.items():
        clean = re.sub(r'[（(][^）)]*[）)]', '', str(key))
        clean = re.sub(r'^20\d{2}年?(?:\d{1,2}月)?(?:\d{1,2}日)?', '', clean)
        if _compact_column(clean) in targets:
            unit = units.get(key, '')
            if not unit and isinstance(units.get('__indicator_params__'), dict):
                for k2, meta in units['__indicator_params__'].items():
                    if _compact_column(k2) in targets and isinstance(meta, dict):
                        unit = meta.get('单位', '')
                        break
            parsed = number(raw_val, unit if unit not in {'元', '股', '%'} else '')
            if parsed is not None:
                return parsed
    return None


def _ifind_batch_daily(remote, scope, call):
    symbols = list(call.get('symbols') or [])
    if not symbols:
        raise MarketUnsupported('iFinD 批量行情需要显式证券列表')
    fields = list(call['fields'])
    adjust = call.get('adjust', 'none')
    adj_price_fields = [f for f in ('open', 'high', 'low', 'close', 'pre_close') if f in fields]
    labels = {'open': '开盘价', 'high': '最高价', 'low': '最低价', 'close': '收盘价', 'volume': '成交量',
              'amount': '成交额', 'turnover_rate': '换手率', 'pre_close': '前收盘价', 'pct_change': '涨跌幅'}
    field_list = [labels.get(f, f) for f in fields]
    etf_need_factor = scope == 'etf' and adjust in {'qfq', 'hfq'} and bool(adj_price_fields)
    if etf_need_factor:
        field_list.append('基金净值复权因子')
    field_text = '、'.join(field_list)
    sym_text = '、'.join(symbols)
    start_date, end_date = call['start_date'], call['end_date']
    adj_suffix = ''
    if scope == 'stock' and adjust in {'qfq', 'hfq'}:
        adj_suffix = '（前复权）' if adjust == 'qfq' else '（后复权）'
    if start_date == end_date:
        query = f'{sym_text} 在{start_date}的{field_text}{adj_suffix}'
    else:
        query = f'{sym_text} {start_date}至{end_date} 每日{field_text}{adj_suffix}'
    market = {'stock': 'A股', 'convertible_bond': '债券', 'etf': '基金'}[scope]
    raw = remote.call('get_security_indicators', {'market': market, 'query': query})
    _extract_ifind_payload(raw)
    raw_out = raw

    anchor_factors = {}
    if etf_need_factor and adjust == 'qfq':
        anchor_raw = remote.call('get_security_indicators', {'market': '基金', 'query': f'{sym_text} 最新基金净值复权因子'})
        _extract_ifind_payload(anchor_raw)
        raw_out = {'daily': raw, 'anchor': anchor_raw}
        for source, units in tables(anchor_raw):
            sym = symbol_for_row(source)
            if not sym:
                continue
            fac = next((number(v, units.get(k, '')) for k, v in source.items() if '复权因子' in str(k) and number(v, units.get(k, '')) is not None), None)
            if fac is not None and fac > 0:
                anchor_factors[sym] = fac

    data = []
    default_date = start_date if start_date == end_date else None
    for source, units in tables(raw):
        symbol = symbol_for_row(source)
        actual = next((d for key in DATE_COLUMNS if (d := norm_date(source.get(key)))), None) or default_date
        if not symbol or not symbol_matches_scope(symbol, scope) or not actual:
            continue
        if not (start_date <= actual <= end_date):
            continue
        row = {'symbol': symbol, 'date': actual}
        for field in fields:
            row[field] = _extract_named_field(source, units, field)
        if etf_need_factor:
            fac = next((number(v, units.get(k, '')) for k, v in source.items() if '复权因子' in str(k) and number(v, units.get(k, '')) is not None), None)
            if fac is None:
                raise RuntimeError(f'iFinD 未返回 {symbol} 在 {actual} 的基金净值复权因子，无法完成复权计算')
            if adjust == 'qfq':
                anchor = anchor_factors.get(symbol)
                if not anchor:
                    raise RuntimeError(f'iFinD 未返回 {symbol} 最新基金净值复权因子，无法完成前复权计算')
                ratio = fac / anchor
            else:
                ratio = fac
            for pf in adj_price_fields:
                if row.get(pf) is not None:
                    row[pf] = round(row[pf] * ratio, 6)
        data.append(row)
    return _result(data, raw_out, 'native_batch', True, upstream='iFinD MCP get_security_indicators (批量)',
                   actual_trade_dates=sorted({r['date'] for r in data}))


def _tdx_batch_cross_section(remote, scope, call):
    symbols = list(call.get('symbols') or [])
    start_date, end_date = call['start_date'], call['end_date']
    if scope not in {'stock', 'etf'} or start_date != end_date or not symbols:
        raise MarketUnsupported('通达信批量截面仅支持单日 A 股或 ETF 查询')
    fields = list(call['fields'])
    labels = {'open': '开盘价', 'high': '最高价', 'low': '最低价', 'close': '收盘价', 'volume': '成交量',
              'amount': '成交额', 'turnover_rate': '换手率', 'pre_close': '前收盘价', 'pct_change': '涨跌幅'}
    codes = [s.split('.')[0] for s in symbols]
    query = f'{"、".join(codes)}在{start_date}的{"、".join(labels.get(f, f) for f in fields)}'
    rang = 'AG' if scope == 'stock' else 'JJ'
    raw = remote.call('tdx_indicator_select', {'message': query, 'rang': rang})
    market_map = {'1': 'SH', '0': 'SZ', '2': 'BJ'}
    data = []
    for source, units in tables(raw):
        code = str(source.get('code') or source.get('sec_code') or '').strip()
        mkt = market_map.get(str(source.get('market') or '').strip())
        symbol = normalize_symbol(f'{code}.{mkt}' if mkt and code else code) or symbol_for_row(source)
        if not symbol or not symbol_matches_scope(symbol, scope):
            continue
        row = {'symbol': symbol, 'date': start_date}
        for field in fields:
            row[field] = _extract_named_field(source, units, field)
        data.append(row)
    return _result(data, raw, 'native_batch', True, upstream='通达信 MCP tdx_indicator_select (批量截面)',
                   actual_trade_dates=[start_date] if data else [])


def _choice_universe(remote, scope, call):
    market = {
        'stock': 'A股（包括当前上市、暂停上市和已退市股票）',
        'convertible_bond': '可转债（包括当前上市和历史已摘牌转债）',
        'etf': 'ETF基金（包括当前上市和历史已退市ETF）',
    }[scope]
    question = (f'查询全部{market}名单。返回逐证券完整表，每行包含证券代码、证券简称、上市日期、退市或摘牌日期；'
                '不要只给当前上市证券，不要只返回前若干条。若无法提供历史证券或日期，请明确说明。')
    raw = remote.call('mx_stocks_screener', {'query': question})
    data = []
    skipped = 0
    for row, units in tables(raw):
        symbol = symbol_for_row(row)
        if not symbol or not symbol_matches_scope(symbol, scope):
            skipped += 1
            continue
        data.append({'symbol': symbol,
                     'name': pick(row, ('name', '证券简称', '股票简称', '债券简称', '简称')),
                     'list_date': next((d for key in ('list_date', '上市日期') if (d := norm_date(row.get(key)))), None),
                     'delist_date': next((d for key in ('delist_date', '退市日期', '摘牌日期') if (d := norm_date(row.get(key)))), None)})
    from .coverage import coverage
    cov = coverage(raw, data)
    historical_dates = all(row['list_date'] for row in data)
    reported = cov['source_reported_rows']
    complete = bool(data) and not skipped and historical_dates and reported is not None and reported == len(data) and cov['status'] != 'partial'
    return _result(data, raw, 'native_full', complete, truncated=cov['status'] == 'partial' or (reported is not None and reported != len(data)), skipped_rows=skipped,
                   source_reported_rows=reported, universe_complete=complete, conflicts=[], upstream='东方财富妙想证券筛选')


_AKSHARE_CB_LIST_APIS = (
    ('bond_zh_cov', ('债券代码', '转债代码', '代码', 'bond_code'),
     ('债券简称', '转债简称', '简称', '名称', 'bond_name'),
     ('上市时间', '上市日期', 'list_date')),
    ('bond_zh_cov_info_ths', ('债券代码', '转债代码', '代码', 'bond_code'),
     ('债券简称', '转债简称', '简称', '名称', 'bond_name'),
     ('上市日期', '上市时间', 'list_date')),
    ('bond_cb_list_em', ('债券代码', '转债代码', '代码', 'bond_code'),
     ('债券简称', '转债简称', '简称', '名称', 'bond_name'),
     ('上市时间', '上市日期', 'list_date')),
    ('bond_cb_list_ths', ('债券代码', '转债代码', '代码', 'bond_code'),
     ('债券简称', '转债简称', '简称', '名称', 'bond_name'),
     ('上市日期', '上市时间', 'list_date')),
)


def _akshare_cb_list(sdk):
    """Return (rows, function_name, code_col, name_col, date_col, notes).

    Probe current and legacy AKShare convertible-bond list APIs. Raise a
    controlled MarketUnsupported when none exist, never AttributeError.
    """
    tried = []
    notes = []
    last_exc = None
    for name, code_cols, name_cols, date_cols in _AKSHARE_CB_LIST_APIS:
        fn = getattr(sdk, name, None)
        if not callable(fn):
            tried.append(f'{name}(missing)')
            continue
        try:
            part = records(fn())
        except Exception as exc:
            last_exc = exc
            tried.append(f'{name}({type(exc).__name__}: {exc})')
            notes.append(f'AKShare {name} 拉取失败（{exc}），已尝试下一接口。')
            continue
        if not part:
            tried.append(f'{name}(empty)')
            continue
        sample = next((row for row in part if isinstance(row, dict)), {})
        code_col = next((col for col in code_cols if col in sample), None)
        if not code_col:
            tried.append(f'{name}(no code column)')
            continue
        name_col = next((col for col in name_cols if col in sample), None)
        date_col = next((col for col in date_cols if col in sample), None)
        return part, name, code_col, name_col, date_col, notes
    detail = '；'.join(tried) or '无候选接口'
    extra = f'；最后错误：{last_exc}' if last_exc else ''
    raise MarketUnsupported(f'AKShare 当前版本无可用可转债列表接口（已探测 {detail}{extra}）')


def _akshare_universe(sdk, scope, call):
    include_delisted = call.get('include_delisted', True)
    merged = {}
    raw = {}
    notes = []

    def add_row(code_val, name_val=None, list_val=None, delist_val=None, market_hint=None):
        raw_code = str(code_val or '').strip()
        if market_hint and re.fullmatch(r'\d{6}', raw_code):
            raw_code = f'{raw_code}.{market_hint}'
        symbol = normalize_symbol(raw_code)
        if not symbol or not symbol_matches_scope(symbol, scope):
            return
        entry = merged.setdefault(symbol, {'symbol': symbol, 'name': None, 'list_date': None, 'delist_date': None})
        if name_val is not None and str(name_val).strip() and str(name_val).strip() not in {'nan', 'None', 'NaT'}:
            entry['name'] = entry['name'] or str(name_val).strip()
        ld = norm_date(list_val)
        if ld:
            entry['list_date'] = entry['list_date'] or ld
        dd = norm_date(delist_val)
        if dd:
            entry['delist_date'] = entry['delist_date'] or dd

    if scope == 'stock':
        exchange_ok = 0
        sources = [
            ('sh_main', lambda: sdk.stock_info_sh_name_code(symbol='主板A股'), '证券代码', '证券简称', '上市日期', None, 'SH'),
            ('sh_kcb', lambda: sdk.stock_info_sh_name_code(symbol='科创板'), '证券代码', '证券简称', '上市日期', None, 'SH'),
            ('sz_a', lambda: sdk.stock_info_sz_name_code(symbol='A股列表'), 'A股代码', 'A股简称', 'A股上市日期', None, 'SZ'),
            ('bj_a', lambda: sdk.stock_info_bj_name_code(), '证券代码', '证券简称', '上市日期', None, 'BJ'),
        ]
        if include_delisted:
            sources.extend([
                ('sh_delist', lambda: sdk.stock_info_sh_delist(), '公司代码', '公司简称', '上市日期', '暂停上市日期', 'SH'),
                ('sz_delist', lambda: sdk.stock_info_sz_delist(), '证券代码', '证券简称', '上市日期', '终止上市日期', 'SZ'),
            ])
        errors = []
        for label, loader, col_code, col_name, col_list, col_delist, mkt in sources:
            try:
                part = records(loader())
                raw[label] = {'count': len(part), 'sample': part[:3]}
                for item in part:
                    add_row(item.get(col_code), item.get(col_name), item.get(col_list),
                            item.get(col_delist) if col_delist else None, mkt)
                if label in {'sh_main', 'sh_kcb', 'sz_a', 'bj_a'}:
                    exchange_ok += 1
            except Exception as exc:
                errors.append(f'{label}: {exc}')
        if exchange_ok < 4:
            try:
                fallback = records(sdk.stock_info_a_code_name())
                raw['fallback_a_code_name'] = {'count': len(fallback), 'sample': fallback[:3]}
                for item in fallback:
                    add_row(item.get('code'), item.get('name'))
                notes.append('部分交易所分表拉取失败，已用 stock_info_a_code_name 补齐当前在市代码（无上市日期）。')
            except Exception as exc:
                errors.append(f'stock_info_a_code_name: {exc}')
        if errors:
            notes.append('AKShare 部分分表异常：' + '；'.join(errors[:3]))
        if include_delisted:
            notes.append('AKShare 包含上交所与深交所退市名单，不含北交所历史退市分表。')
        data = sorted(merged.values(), key=lambda row: row['symbol'])
        complete = bool(data) and exchange_ok == 4 and not errors
        return _result(data, raw, 'native_full', complete, truncated=not complete,
                       universe_complete=complete, current_complete=bool(data) and exchange_ok == 4,
                       conflicts=[], notes=notes, upstream='AKShare 交易所证券名单')

    if scope == 'etf':
        part = records(sdk.fund_etf_category_sina(symbol='ETF基金'))
        raw['fund_etf_category_sina'] = {'count': len(part), 'sample': part[:3]}
        for item in part:
            add_row(item.get('代码'), item.get('名称'))
        notes.append('AKShare 新浪 ETF 列表覆盖全部当前在市 ETF，不含上市/退市日期与已退市 ETF。')
        data = sorted(merged.values(), key=lambda row: row['symbol'])
        return _result(data, raw, 'native_full', bool(data), truncated=False,
                       universe_complete=False, current_complete=bool(data),
                       conflicts=[], notes=notes, upstream='AKShare fund_etf_category_sina')

    # Convertible bonds — probe current and legacy AKShare list APIs.
    part, fn_name, code_col, name_col, date_col, probe_notes = _akshare_cb_list(sdk)
    notes.extend(probe_notes)
    raw[fn_name] = {'count': len(part), 'sample': part[:3]}
    for item in part:
        add_row(item.get(code_col), item.get(name_col), item.get(date_col) if date_col else None)
    notes.append('AKShare 可转债列表包含发行与在市转债，但未提供摘牌日期，不适用于精确历史时点过滤。')
    data = sorted(merged.values(), key=lambda row: row['symbol'])
    return _result(data, raw, 'native_full', bool(data), truncated=False,
                   universe_complete=False, current_complete=bool(data),
                   conflicts=[], notes=notes, upstream=f'AKShare {fn_name}')


def _tdx_universe(remote, scope, call):
    if scope not in {'stock', 'etf'}:
        raise MarketUnsupported('通达信 MCP tdx_screener 不支持可转债全市场名单')
    from .parsing import markdown_rows
    market_map = {'1': 'SH', '0': 'SZ', '2': 'BJ'}
    merged = {}
    raw_pages = []
    total_reported = None
    page_size = 500
    msg = '全部A股' if scope == 'stock' else '全部ETF'
    rang = 'AG' if scope == 'stock' else 'JJ'
    for page in range(1, 21):
        raw = remote.call('tdx_screener', {'message': msg, 'rang': rang, 'pageNo': page, 'pageSize': page_size})
        text = '\n'.join(c.get('text', '') for c in (raw.get('content') or []) if isinstance(c, dict))
        raw_pages.append({'page': page, 'length': len(text), 'head': text[:200]})
        if total_reported is None:
            match = re.search(r'共找到\s*(\d+)\s*条记录', text)
            if match:
                total_reported = int(match.group(1))
        page_rows = markdown_rows(text)
        if not page_rows:
            break
        for row in page_rows:
            code = str(row.get('sec_code') or '').strip()
            mkt = market_map.get(str(row.get('market') or '').strip())
            symbol = normalize_symbol(f'{code}.{mkt}' if mkt and code else code)
            if not symbol or not symbol_matches_scope(symbol, scope):
                continue
            merged[symbol] = {
                'symbol': symbol,
                'name': (row.get('sec_name') or '').strip() or None,
                'list_date': None,
                'delist_date': None,
            }
        if total_reported is not None and len(merged) >= total_reported:
            break
        if len(page_rows) < page_size:
            break
    data = sorted(merged.values(), key=lambda row: row['symbol'])
    current_complete = bool(data) and (total_reported is None or len(data) >= total_reported)
    kind_label = 'A 股' if scope == 'stock' else 'ETF'
    notes = [f'通达信 MCP tdx_screener 返回当前在市 {kind_label} 名单，不含上市日期、退市日期及已退市证券。']
    return _result(data, raw_pages, 'native_paged', current_complete,
                   truncated=not current_complete, source_reported_rows=total_reported or len(data),
                   universe_complete=False, current_complete=current_complete,
                   conflicts=[], notes=notes, upstream='通达信 MCP tdx_screener')


IFIND_STOCK_SLICES = (
    ('sh_main_early', '上证主板上市A股，上市日期早于2016-01-01，返回股票代码、简称、上市日期'),
    ('sh_main_recent', '上证主板上市A股，上市日期晚于2015-12-31，返回股票代码、简称、上市日期'),
    ('sh_kcb', '科创板上市A股，返回股票代码、简称、上市日期'),
    ('sz_main_early', '深证主板上市A股，上市日期早于2010-01-01，返回股票代码、简称、上市日期'),
    ('sz_main_recent', '深证主板上市A股，上市日期晚于2009-12-31，返回股票代码、简称、上市日期'),
    ('sz_cyb_early', '创业板上市A股，上市日期早于2021-01-01，返回股票代码、简称、上市日期'),
    ('sz_cyb_recent', '创业板上市A股，上市日期晚于2020-12-31，返回股票代码、简称、上市日期'),
    ('bj', '北交所上市A股，返回股票代码、简称、上市日期'),
)


def _fetch_ifind_csv(url, timeout=20):
    import csv
    import io
    from urllib.parse import urlsplit
    import requests
    parsed = urlsplit(url)
    if parsed.scheme not in {'http', 'https'} or parsed.hostname != 'o.thsi.cn':
        raise RuntimeError(f'拒绝非官方 iFinD 导出链接：{url}')
    resp = requests.get(url, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f'下载 iFinD CSV 失败：HTTP {resp.status_code}')
    return list(csv.DictReader(io.StringIO(resp.content.decode('utf-8-sig', errors='replace'))))


def _extract_ifind_payload(raw):
    text = '\n'.join(c.get('text', '') for c in (raw.get('content') or []) if isinstance(c, dict))
    reported = None
    search_text = text
    try:
        parsed_json = json.loads(text)
        data_node = parsed_json.get('data', {})
        reported = data_node.get('selectedSecuritiesCount')
        answer_node = data_node.get('answer')
        if isinstance(answer_node, str):
            search_text = answer_node
        elif isinstance(answer_node, dict):
            search_text = '\n'.join(str(v) for v in answer_node.values())
    except Exception:
        pass
    if '请求用量已耗尽' in search_text or '请求过于频繁' in search_text:
        raise RuntimeError(f'iFinD MCP 限流或额度耗尽：{search_text[:160]}')
    if reported is None:
        m = re.search(r'为您找到\s*(\d+)\s*条', search_text) or re.search(r'前\s*(\d+)\s*行', search_text)
        if m:
            reported = int(m.group(1))
    csv_match = re.search(r'https?://o\.thsi\.cn/\S+\.csv', search_text)
    csv_url = csv_match.group(0).rstrip('.,;)') if csv_match else None
    return reported, csv_url, search_text


def _add_ifind_rows(merged, rows, scope):
    for row in rows:
        symbol = symbol_for_row(row)
        if not symbol or not symbol_matches_scope(symbol, scope):
            continue
        merged[symbol] = {
            'symbol': symbol,
            'name': pick(row, ('股票简称', '债券简称', '基金简称', '代码简称', '证券简称', '简称', 'name')),
            'list_date': next((d for k in ('新股上市日期', '基金@上市日期', '上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
            'delist_date': next((d for k in ('退市日期', '摘牌日期', 'delist_date') if (d := norm_date(row.get(k)))), None),
        }


def _ifind_universe(remote, scope, call):
    import time
    merged = {}
    notes = []
    if scope == 'etf':
        raw = remote.call('search_securities', {'market': '基金', 'query': '全部上市ETF基金代码、简称、上市日期'})
        reported, csv_url, _ = _extract_ifind_payload(raw)
        csv_rows = None
        if csv_url:
            csv_rows = _fetch_ifind_csv(csv_url)
            _add_ifind_rows(merged, csv_rows, scope)
            notes.append(f'已通过 iFinD 官方导出 CSV 获取全量 ETF 记录（原始 {len(csv_rows)} 行，标准 ETF 代码 {len(merged)} 只）。')
        else:
            _add_ifind_rows(merged, [row for row, _ in tables(raw)], scope)
        data = sorted(merged.values(), key=lambda row: row['symbol'])
        full_fetched = bool(csv_rows is not None and data)
        return _result(data, {'csv_url': csv_url, 'csv_row_count': len(csv_rows) if csv_rows is not None else 0, 'raw': raw},
                       'csv_export' if csv_rows is not None else 'partial_mcp', full_fetched,
                       truncated=not full_fetched, source_reported_rows=reported or len(data),
                       universe_complete=False, current_complete=full_fetched,
                       conflicts=[], notes=notes, upstream='iFinD MCP search_securities (基金 CSV 导出)')

    if scope == 'convertible_bond':
        # Live bond_basic_info / former market_statistics cannot be trusted as a
        # full-market list: the host may omit CSV ('数据被截断，目前无生成csv权限'),
        # return a 100-row export against 「为您找到 330 条」, or later emit 330 rows.
        # Returning any of those as universe data would hand agents a silent short list.
        raise MarketUnsupported(
            'iFinD 债券 MCP 不能提供全市场可转债名单（上游截断且 CSV 导出不稳定或无权限，不能把部分名单当作可用目录）'
        )

    # A-shares: slice across 8 board+listing-date buckets (each < 1000 rows) and download each CSV.
    raw_slices = []
    total_reported = 0
    all_slices_ok = True
    any_truncated = False
    for index, (label, query) in enumerate(IFIND_STOCK_SLICES):
        if index > 0 and call.get('slice_delay', 1.2) > 0:
            time.sleep(call.get('slice_delay', 1.2))
        try:
            raw = remote.call('search_securities', {'market': '股票', 'query': query})
            reported, csv_url, _ = _extract_ifind_payload(raw)
            if csv_url:
                slice_rows = _fetch_ifind_csv(csv_url)
                _add_ifind_rows(merged, slice_rows, scope)
                fetched_count = len(slice_rows)
            else:
                inline_rows = [row for row, _ in tables(raw)]
                _add_ifind_rows(merged, inline_rows, scope)
                fetched_count = len(inline_rows)
            if reported is not None:
                total_reported += reported
                if fetched_count < reported:
                    any_truncated = True
            raw_slices.append({'slice': label, 'reported': reported, 'fetched': fetched_count, 'csv_url': csv_url})
        except Exception as exc:
            all_slices_ok = False
            raw_slices.append({'slice': label, 'error': str(exc)})
            notes.append(f'iFinD 分片 {label} 失败：{exc}')
    data = sorted(merged.values(), key=lambda row: row['symbol'])
    if not data and not all_slices_ok:
        raise RuntimeError('；'.join(notes) or 'iFinD A 股分片拉取全部失败')
    current_complete = bool(data) and all_slices_ok and not any_truncated
    notes.append('iFinD A 股通过沪深京 8 个板块/上市日期分片并下载官方 CSV 合并获取当前在市名单，不含历史已退市股票。')
    return _result(data, raw_slices, 'sliced_csv_export', current_complete,
                   truncated=not current_complete, source_reported_rows=total_reported or len(data),
                   universe_complete=False, current_complete=current_complete,
                   conflicts=[], notes=notes, upstream='iFinD MCP search_securities (分片 CSV 导出)')


def _wind_universe(remote, scope, call):
    raise MarketUnsupported('Wind MCP search_stocks 单次硬上限 100 条且无正式分页，不支持全市场证券名单')


def _normalize_search_text(text):
    if text is None:
        return ''
    s = str(text).strip().upper()
    s = s.replace('Ａ', 'A').replace('Ｂ', 'B').replace('＊', '*')
    return re.sub(r'\s+', '', s)


def _is_code_query(query):
    clean = _normalize_search_text(query)
    return bool(re.fullmatch(r'(?:[A-Z])?\d{3,6}(?:\.(?:SH|SZ|BJ|CSI))?', clean))


def _filter_search_candidates(rows, query, scope, limit):
    q_norm = _normalize_search_text(query)
    q_digits = re.sub(r'\.(?:SH|SZ|BJ|CSI)$', '', q_norm)
    dedup = {}
    for row in rows:
        symbol = normalize_symbol(row.get('symbol'))
        if not symbol:
            continue
        row_scope = (
            'convertible_bond' if is_cb_symbol(symbol) else
            'etf' if is_etf_symbol(symbol) else
            'index' if is_index_symbol(symbol) else 'stock'
        )
        if scope != 'all' and row_scope != scope:
            continue
        name = (row.get('name') or '').strip() or None
        aliases = row.get('aliases') or []
        sym_norm = _normalize_search_text(symbol)
        code_only = sym_norm.split('.')[0]
        name_norm = _normalize_search_text(name)
        alias_norms = [_normalize_search_text(a) for a in aliases if a]

        rank = None
        match_type = None
        if q_norm in {sym_norm, code_only} or (name_norm and q_norm == name_norm) or (q_digits and q_digits == code_only):
            rank, match_type = 0, 'exact'
        elif sym_norm.startswith(q_norm) or code_only.startswith(q_digits) or (name_norm and name_norm.startswith(q_norm)):
            rank, match_type = 1, 'prefix'
        elif q_norm in sym_norm or (q_digits and q_digits in code_only) or (name_norm and q_norm in name_norm):
            rank, match_type = 2, 'contains'
        elif any(q_norm in a for a in alias_norms):
            rank, match_type = 3, 'alias'
        else:
            continue

        existing = dedup.get(symbol)
        if existing and existing['_rank'] <= rank:
            continue
        exchange = symbol.rsplit('.', 1)[1] if '.' in symbol else ''
        status = 'delisted' if row.get('delist_date') else 'listed'
        dedup[symbol] = {
            '_rank': rank,
            'symbol': symbol,
            'name': name,
            'scope': row_scope,
            'exchange': exchange,
            'list_date': row.get('list_date'),
            'delist_date': row.get('delist_date'),
            'status': status,
            'match_type': match_type,
        }
    ranked = sorted(dedup.values(), key=lambda r: (r['_rank'], 0 if r['status'] == 'listed' else 1, r['symbol']))
    total = len(ranked)
    cleaned = [{k: v for k, v in item.items() if k != '_rank'} for item in ranked[:limit]]
    return cleaned, total


def _tushare_search_securities(sdk, scope, call):
    query = call['query']
    limit = int(call.get('limit') or 20)
    include_delisted = bool(call.get('include_delisted'))
    scopes = ['stock', 'convertible_bond', 'etf'] if scope == 'all' else [scope]
    candidates = []
    raw = {}
    for sc in scopes:
        if sc == 'stock':
            statuses = ('L', 'D', 'P') if include_delisted else ('L',)
            for st in statuses:
                part = records(sdk.stock_basic(exchange='', list_status=st, fields='ts_code,name,list_date,delist_date'))
                raw[f'stock_{st}'] = len(part)
                for item in part:
                    candidates.append({
                        'symbol': item.get('ts_code'), 'name': item.get('name'),
                        'list_date': norm_date(item.get('list_date')),
                        'delist_date': norm_date(item.get('delist_date')),
                    })
        elif sc == 'etf':
            statuses = ('L', 'D') if include_delisted else ('L',)
            for st in statuses:
                part = records(sdk.etf_basic(list_status=st, fields='ts_code,csname,extname,list_date'))
                raw[f'etf_{st}'] = len(part)
                for item in part:
                    aliases = [item['extname']] if item.get('extname') and item.get('extname') != item.get('csname') else []
                    candidates.append({
                        'symbol': item.get('ts_code'), 'name': item.get('csname'),
                        'list_date': norm_date(item.get('list_date')),
                        'delist_date': 'delisted' if st == 'D' else None,
                        'aliases': aliases,
                    })
        else:
            part = records(sdk.cb_basic(fields='ts_code,bond_short_name,list_date,delist_date'))
            raw['cb_basic'] = len(part)
            for item in part:
                if not include_delisted and norm_date(item.get('delist_date')):
                    continue
                candidates.append({
                    'symbol': item.get('ts_code'), 'name': item.get('bond_short_name'),
                    'list_date': norm_date(item.get('list_date')),
                    'delist_date': norm_date(item.get('delist_date')),
                })
    matched, total = _filter_search_candidates(candidates, query, scope, limit)
    return _result(matched, raw, 'directory_search', True, total_matches=total, upstream='Tushare stock_basic / cb_basic / etf_basic')


def _akshare_search_securities(sdk, scope, call):
    query = call['query']
    limit = int(call.get('limit') or 20)
    include_delisted = bool(call.get('include_delisted'))
    scopes = ['stock', 'convertible_bond', 'etf'] if scope == 'all' else [scope]
    candidates = []
    raw = {}
    notes = []
    for sc in scopes:
        if sc == 'stock':
            if include_delisted:
                uni = _akshare_universe(sdk, 'stock', {'include_delisted': True})
                candidates.extend(uni['data'])
                raw['stock_universe'] = len(uni['data'])
                notes.extend(uni.get('notes') or [])
            else:
                part = records(sdk.stock_info_a_code_name())
                raw['stock_info_a_code_name'] = len(part)
                for item in part:
                    candidates.append({'symbol': item.get('code'), 'name': item.get('name'),
                                       'list_date': None, 'delist_date': None})
        elif sc == 'etf':
            uni = _akshare_universe(sdk, 'etf', {'include_delisted': include_delisted})
            candidates.extend(uni['data'])
            raw['etf_universe'] = len(uni['data'])
            notes.extend(uni.get('notes') or [])
        else:
            uni = _akshare_universe(sdk, 'convertible_bond', {'include_delisted': include_delisted})
            candidates.extend(uni['data'])
            raw['cb_universe'] = len(uni['data'])
            notes.extend(uni.get('notes') or [])
    matched, total = _filter_search_candidates(candidates, query, scope, limit)
    return _result(matched, raw, 'directory_search', True, total_matches=total, notes=notes,
                   upstream='AKShare stock_info_a_code_name / bond_zh_cov|bond_cb_list_* / fund_etf_category_sina')


def _wind_search_securities(remote, scope, call):
    query = call['query'].strip()
    limit = int(call.get('limit') or 20)
    is_code = _is_code_query(query)
    normalized_code = normalize_symbol(query) if is_code else None
    questions = []
    if is_code and normalized_code:
        questions.append(normalized_code)
    else:
        if scope in {'all', 'stock'}:
            questions.append(f'名称包含{query}的上市A股')
        if scope in {'all', 'convertible_bond'}:
            questions.append(f'名称包含{query}的可转债')
        if scope in {'all', 'etf'}:
            questions.append(f'名称包含{query}的ETF基金')
    candidates = []
    raws = []
    for q in questions:
        raw = remote.call('search_stocks', {'question': q})
        raws.append({'question': q, 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if not symbol:
                continue
            candidates.append({
                'symbol': symbol,
                'name': pick(row, ('证券简称', '股票简称', '债券简称', '基金简称', '简称', 'name')),
                'list_date': next((d for k in ('上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                'delist_date': next((d for k in ('退市日期', '摘牌日期', 'delist_date') if (d := norm_date(row.get(k)))), None),
            })
    matched, total = _filter_search_candidates(candidates, query, scope, limit)
    return _result(matched, raws, 'native_search', True, total_matches=total, upstream='Wind MCP search_stocks')


def _tdx_search_securities(remote, scope, call):
    if scope == 'convertible_bond':
        raise MarketUnsupported('通达信 MCP tdx_lookup_stock 不支持可转债检索')
    query = call['query'].strip()
    limit = int(call.get('limit') or 20)
    clean_query = re.sub(r'\.(?:SH|SZ|BJ)$', '', query.upper()) if _is_code_query(query) else query
    ranges = ['AG', 'JJ'] if scope == 'all' else (['JJ'] if scope == 'etf' else ['AG'])
    market_map = {'1': 'SH', '0': 'SZ', '2': 'BJ'}
    candidates = []
    raws = []
    for rng in ranges:
        raw = remote.call('tdx_lookup_stock', {'query': clean_query, 'range': rng})
        raws.append({'range': rng, 'raw': raw})
        text = '\n'.join(c.get('text', '') for c in (raw.get('content') or []) if isinstance(c, dict))
        blocks = re.split(r'(?m)^\s*\d+\.\s*', text)
        for block in blocks[1:]:
            head = re.search(r'【(\d{6})】\s*([^\n]+)', block)
            meta = re.search(r'类型:\s*([^\|\n]+)\|\s*setcode:\s*(\d+)', block)
            if not head or not meta:
                continue
            kind = meta.group(1).strip()
            setcode = meta.group(2).strip()
            if setcode not in market_map:
                continue
            if rng == 'AG' and 'A股' not in kind:
                continue
            if rng == 'JJ' and '基金' not in kind:
                continue
            code, name = head.group(1), head.group(2).strip()
            alias_match = re.search(r'别名:\s*([^\n]+)', block)
            aliases = [a.strip().rstrip('.') for a in alias_match.group(1).split(',') if a.strip()] if alias_match else []
            candidates.append({
                'symbol': f'{code}.{market_map[setcode]}',
                'name': name,
                'list_date': None,
                'delist_date': None,
                'aliases': aliases,
            })
    notes = ['通达信 MCP tdx_lookup_stock 支持 A 股与 ETF 基金检索，不含可转债。'] if scope == 'all' else []
    matched, total = _filter_search_candidates(candidates, query, scope if scope != 'all' else 'all', limit)
    return _result(matched, raws, 'native_search', True, total_matches=total, notes=notes,
                   upstream='通达信 MCP tdx_lookup_stock')


def _ifind_search_securities(remote, scope, call):
    query = call['query'].strip()
    limit = int(call.get('limit') or 20)
    is_code = _is_code_query(query)
    normalized_code = normalize_symbol(query) if is_code else None
    candidates = []
    raws = []
    if scope in {'all', 'stock'}:
        if is_code and normalized_code:
            raw = remote.call('get_security_indicators', {'market': 'A股', 'query': f'{normalized_code} 股票代码、股票简称、上市日期'})
        else:
            raw = remote.call('search_securities', {'market': '股票', 'query': f'股票简称包含{query}的A股，返回股票代码、简称、上市日期'})
        _extract_ifind_payload(raw)
        raws.append({'scope': 'stock', 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if symbol:
                candidates.append({
                    'symbol': symbol,
                    'name': pick(row, ('股票简称', '证券简称', '代码简称', '简称', 'name')),
                    'list_date': next((d for k in ('新股上市日期', '上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                    'delist_date': None,
                })
    if scope in {'all', 'convertible_bond'}:
        raw = remote.call('get_security_indicators', {'market': '债券', 'query': f'{query} 可转债代码、简称、上市日期'})
        _extract_ifind_payload(raw)
        raws.append({'scope': 'convertible_bond', 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if symbol:
                candidates.append({
                    'symbol': symbol,
                    'name': pick(row, ('债券简称', '证券简称', '代码简称', '简称', 'name')),
                    'list_date': next((d for k in ('上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                    'delist_date': next((d for k in ('摘牌日期', '退市日期', 'delist_date') if (d := norm_date(row.get(k)))), None),
                })
    if scope in {'all', 'etf'}:
        raw = remote.call('search_securities', {'market': '基金', 'query': f'简称或代码包含{query}的ETF基金，返回基金代码、简称、上市日期'})
        _extract_ifind_payload(raw)
        raws.append({'scope': 'etf', 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if symbol:
                candidates.append({
                    'symbol': symbol,
                    'name': pick(row, ('基金简称', '证券简称', '代码简称', '简称', 'name')),
                    'list_date': next((d for k in ('基金@上市日期', '上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                    'delist_date': None,
                })
    matched, total = _filter_search_candidates(candidates, query, scope, limit)
    return _result(matched, raws, 'native_search', True, total_matches=total,
                   upstream='iFinD MCP search_securities / get_security_indicators')


def _choice_search_securities(remote, scope, call):
    query = call['query'].strip()
    limit = int(call.get('limit') or 20)
    candidates = []
    raws = []
    if scope in {'all', 'stock'}:
        raw = remote.call('mx_stocks_screener', {'query': f'代码或简称包含{query}的A股，返回证券代码、证券简称、上市日期'})
        raws.append({'scope': 'stock', 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if symbol:
                candidates.append({
                    'symbol': symbol,
                    'name': pick(row, ('名称', '股票简称', '证券简称', '简称', 'name')),
                    'list_date': next((d for k in ('上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                    'delist_date': None,
                })
    if scope in {'all', 'convertible_bond'}:
        raw = remote.call('mx_bond_finance_data', {'query': f'{query} 可转债证券代码、债券简称、上市日期'})
        raws.append({'scope': 'convertible_bond', 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if symbol:
                candidates.append({
                    'symbol': symbol,
                    'name': pick(row, ('债券简称', '证券简称', '名称', '简称', 'name')),
                    'list_date': next((d for k in ('上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                    'delist_date': None,
                })
    if scope in {'all', 'etf'}:
        raw = remote.call('mx_fund_finance_data', {'query': f'{query} ETF基金代码、基金简称、上市日期'})
        raws.append({'scope': 'etf', 'raw': raw})
        for row, _ in tables(raw):
            symbol = symbol_for_row(row)
            if symbol:
                candidates.append({
                    'symbol': symbol,
                    'name': pick(row, ('基金简称', '证券简称', '名称', '简称', 'name')),
                    'list_date': next((d for k in ('上市日期', 'list_date') if (d := norm_date(row.get(k)))), None),
                    'delist_date': None,
                })
    matched, total = _filter_search_candidates(candidates, query, scope, limit)
    return _result(matched, raws, 'native_search', True, total_matches=total,
                   upstream='东方财富妙想 MCP mx_stocks_screener / mx_bond_finance_data / mx_fund_finance_data')


def _scalar_daily(name, scope, call, sdk=None, remote=None):
    symbols = call.get('symbols') or []
    if len(symbols) != 1:
        raise MarketUnsupported(f'{name}仅支持逐券历史降级')
    dataset = {'stock': 'daily_prices', 'convertible_bond': 'cb_daily', 'etf': 'etf_daily', 'index': 'daily_prices'}[scope]
    supported = [field for field in call['fields'] if field in FIELDS[dataset]]
    if not supported:
        supported = ['close']
    from .core import Query
    query = Query(dataset=dataset, symbol=symbols[0], start_date=call['start_date'], end_date=call['end_date'],
                  fields=supported, adjust=call.get('adjust', 'none')).model_dump()
    try:
        result = acquire(name, query, sdk=sdk, remote=remote)
    except (AttributeError, TypeError) as exc:
        raise RuntimeError(
            f'{name} 行情解析失败：上游返回空值或非表格结构（{type(exc).__name__}: {exc}）'
        ) from exc
    data = result.get('data') or []
    return _result(data, result.get('raw'), 'scalar', bool(data), notes=result.get('notes', []),
                   upstream=result.get('upstream', name),
                   actual_trade_dates=sorted({row['date'] for row in data if row.get('date')}))


def fetch(name, p, key, call):
    operation = call['operation']
    scope = call.get('scope', 'stock')
    if name == 'tushare':
        from .tushare_client import pro_api
        sdk = pro_api(key)
        if operation == 'universe':
            return _tushare_universe(sdk, scope, call)
        if operation == 'search_securities':
            return _tushare_search_securities(sdk, scope, call)
        if operation == 'calendar':
            return _tushare_calendar(sdk, call)
        if operation == 'daily':
            if scope == 'index':
                return _scalar_daily(name, scope, call, sdk=sdk)
            return _tushare_daily(sdk, scope, call)
    if name == 'akshare':
        import akshare as ak
        if operation == 'calendar':
            return _akshare_calendar(ak, call)
        if operation == 'universe':
            return _akshare_universe(ak, scope, call)
        if operation == 'search_securities':
            return _akshare_search_securities(ak, scope, call)
        if operation == 'daily':
            return _scalar_daily(name, scope, call, sdk=ak)
    if name in {'choice', 'wind', 'ifind', 'tdx'}:
        from .providers import Remote
        remote = Remote(name, p, key)
        if operation == 'calendar':
            return {'choice': _choice_calendar, 'wind': _wind_calendar,
                    'ifind': _ifind_calendar, 'tdx': _tdx_calendar}[name](remote, call)
        if operation == 'universe':
            return {'choice': _choice_universe, 'wind': _wind_universe,
                    'ifind': _ifind_universe, 'tdx': _tdx_universe}[name](remote, scope, call)
        if operation == 'search_securities':
            return {'choice': _choice_search_securities, 'wind': _wind_search_securities,
                    'ifind': _ifind_search_securities, 'tdx': _tdx_search_securities}[name](remote, scope, call)
        if operation == 'daily':
            if name == 'choice':
                return _choice_daily(remote, scope, call)
            return _scalar_daily(name, scope, call, remote=remote)
        if operation == 'batch_daily':
            if name == 'choice':
                return _choice_daily(remote, scope, call)
            if name == 'ifind':
                return _ifind_batch_daily(remote, scope, call)
            if name == 'tdx':
                return _tdx_batch_cross_section(remote, scope, call)
            return _scalar_daily(name, scope, call, remote=remote)
    raise MarketUnsupported(f'{name}未接入市场操作 {operation}')
