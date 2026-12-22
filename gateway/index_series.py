"""CSI index identity, cloned-base-row cleanup, and series honesty helpers."""
from __future__ import annotations

import re
from datetime import date

from .market_provider import (
    IDENTITY_COLUMNS,
    VENDOR_INDEX_SUFFIXES,
    coerce_symbol_to_requested,
    is_index_symbol,
    is_vendor_index_symbol,
    normalize_symbol,
)
from .parsing import norm_date, number

NAME_COLUMNS = (
    '指数中文全称', '指数全称', '指数名称', '指数简称', '证券简称', 'name', '名称', '简称',
)
OHLCV_KEYS = (
    'open', 'high', 'low', 'close', 'volume', 'amount',
    '开盘', '最高', '最低', '收盘', '成交量', '成交额',
    'OPEN', 'HIGH', 'LOW', 'CLOSE',
)


def row_date(row):
    if not isinstance(row, dict):
        return None
    for key in ('date', 'trade_date', '日期', '交易日期', '数据日期', 'end_date', 'start_date', 'ann_date'):
        parsed = norm_date(row.get(key))
        if parsed:
            return parsed
    return None


def row_identity_symbols(row, requested=None):
    """Prefer an explicit suffix on the row. Do not let a bare 6-digit column invent SZ/SH next to .CSI."""
    if not isinstance(row, dict):
        return []
    wanted = [requested] if requested else None
    explicit, bare = [], []
    for column in IDENTITY_COLUMNS:
        raw = row.get(column)
        if raw in (None, ''):
            continue
        text = str(raw).strip().upper()
        if (re.search(r'\d{6}[A-Z]?\.(CSI|SH|SZ|BJ|XSHG|XSHE|XBSE|SWI|CNI|TI|SI|EI)\b', text)
                or re.search(r'(SH|SZ|BJ)\d{6}', text)):
            symbol = coerce_symbol_to_requested(raw, wanted) if wanted else normalize_symbol(raw)
            if symbol:
                explicit.append(symbol)
        elif re.search(r'\d{6}', text):
            bare.append(raw)
    if explicit:
        return list(dict.fromkeys(explicit))
    inferred = []
    for raw in bare:
        symbol = coerce_symbol_to_requested(raw, wanted) if wanted else normalize_symbol(raw)
        if symbol:
            inferred.append(symbol)
    return list(dict.fromkeys(inferred))


def identities_in_rows(rows, requested=None):
    found = set()
    names = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        row_symbols = row_identity_symbols(row, requested)
        found.update(row_symbols)
        name = next((str(row[k]).strip() for k in NAME_COLUMNS if row.get(k) not in (None, '')), None)
        if name:
            for symbol in row_symbols:
                names.setdefault(symbol, name)
    return found, names


def index_vendor_aliases(symbol):
    """CSI indexes are often listed as SH000922 / 000922.SH; that is not 000922.SZ.

    Tonghuashun/Shenwan/East Money/CNI suffixes are identities, not CSI/SH aliases.
    801813.SI is not 801813.SWI; 700050.TI is not 700050B.TI.
    """
    req = normalize_symbol(symbol) or str(symbol or '').strip().upper()
    if not is_index_symbol(req):
        return {req} if req else set()
    suffix = req.rsplit('.', 1)[-1]
    if suffix in VENDOR_INDEX_SUFFIXES or is_vendor_index_symbol(req):
        return {req}
    code = req.split('.')[0]
    aliases = {req, f'{code}.CSI'}
    if code.startswith('399'):
        aliases.add(f'{code}.SZ')
    else:
        aliases.add(f'{code}.SH')
    return aliases


def identity_conflict(requested, rows):
    """Same 6-digit code, different markets (e.g. 000922.CSI vs 000922.SZ).

    Vendor SH listings of a CSI index are aliases, not a second security.
    """
    req = normalize_symbol(requested) or str(requested or '').strip().upper()
    if not req:
        return None
    found, names = identities_in_rows(rows, req)
    code = req.split('.')[0]
    aliases = index_vendor_aliases(req)
    others = sorted(s for s in found if s.split('.')[0] == code and s not in aliases)
    if not others:
        return None
    return {
        'requested_symbol': req,
        'requested_name': names.get(req),
        'actual_symbols': sorted(found),
        'conflicting_symbols': others,
        'conflicting_names': {s: names.get(s) for s in others},
        'note': (
            f'同一6位代码匹配到多个证券：请求 {req}'
            + (f'（{names[req]}）' if names.get(req) else '')
            + '，同时出现 '
            + '、'.join(f'{s}（{names[s]}）' if names.get(s) else s for s in others)
            + '。已拒绝把两只证券混在同一结果中。'
        ),
    }


def queried_identity(requested, rows):
    req = normalize_symbol(requested) or str(requested or '').strip().upper()
    found, names = identities_in_rows(rows, req)
    aliases = index_vendor_aliases(req)
    actual = req if (req in found or found & aliases) else (next(iter(sorted(found)), req) if found else req)
    name = names.get(actual) or names.get(req) or next((names[s] for s in aliases if names.get(s)), None)
    return {
        'queried_symbol': req,
        'actual_symbol': req if actual in aliases else actual,
        'actual_name': name,
    }


def filter_rows_to_symbol(rows, requested):
    """Keep rows that match the requested full symbol or its vendor index alias; drop the colliding stock."""
    req = normalize_symbol(requested) or str(requested or '').strip().upper()
    code = req.split('.')[0] if req else ''
    aliases = index_vendor_aliases(req)
    kept = []
    dropped = []
    for row in rows or []:
        if not isinstance(row, dict):
            kept.append(row)
            continue
        identities = row_identity_symbols(row, req)
        if not identities:
            kept.append(row)
            continue
        if any(s.split('.')[0] == code and s not in aliases for s in identities):
            dropped.append(row)
            continue
        if req in identities or any(s in aliases for s in identities):
            kept.append(row)
            continue
        kept.append(row)
    return kept, dropped


def align_index_identities(rows, requested):
    """Drop colliding stocks, keep CSI vendor aliases, rewrite identity columns to the requested .CSI code."""
    req = normalize_symbol(requested) or str(requested or '').strip().upper()
    if not is_index_symbol(req):
        return list(rows or []), None
    conflict = identity_conflict(req, rows)
    kept, _dropped = filter_rows_to_symbol(rows, req)
    aliases = index_vendor_aliases(req)
    for row in kept:
        if not isinstance(row, dict):
            continue
        for column in IDENTITY_COLUMNS:
            symbol = normalize_symbol(row.get(column))
            if symbol in aliases:
                row[column] = req
    return kept, conflict


def _ohlcv_tuple(row):
    values = []
    for key in OHLCV_KEYS:
        if key not in row:
            continue
        parsed = number(row.get(key))
        values.append(None if parsed is None else round(parsed, 6))
    return tuple(values)


def drop_cloned_index_base_row(rows):
    """Drop the CSIndex holiday/base-date clone that copies the next real session's OHLCV."""
    if not rows or len(rows) < 2:
        return list(rows or []), None
    dated = []
    for index, row in enumerate(rows):
        day = row_date(row)
        if day:
            dated.append((day, index, row))
    dated.sort(key=lambda item: (item[0], item[1]))
    if len(dated) < 2:
        return list(rows), None
    first_date, first_index, first_row = dated[0]
    second_date, _, second_row = dated[1]
    first_vals = _ohlcv_tuple(first_row)
    second_vals = _ohlcv_tuple(second_row)
    if not first_vals or all(v is None for v in first_vals) or first_vals != second_vals:
        return list(rows), None
    gap = (date.fromisoformat(second_date) - date.fromisoformat(first_date)).days
    weekday = date.fromisoformat(first_date).weekday()
    new_year = date.fromisoformat(first_date).month == 1 and date.fromisoformat(first_date).day == 1
    if not (weekday >= 5 or new_year or gap > 3):
        return list(rows), None
    kept = [row for index, row in enumerate(rows) if index != first_index]
    meta = {
        'cloned_base_row_dropped': True,
        'dropped_date': first_date,
        'kept_date': second_date,
        'note': (
            f'已剔除与下一交易日 OHLCV 完全相同的非交易日首行 {first_date}'
            f'（中证指数接口常见基日/节假日克隆，保留 {second_date}）。'
        ),
    }
    return kept, meta


def infer_series_frequency(rows):
    freqs = {row.get('frequency') for row in rows or [] if isinstance(row, dict) and row.get('frequency')}
    freqs.discard(None)
    if freqs == {'daily'}:
        return 'daily'
    if freqs == {'monthly'}:
        return 'monthly'
    if freqs == {'weekly'}:
        return 'weekly'
    if freqs:
        return 'mixed'
    days = sorted({row_date(row) for row in rows or [] if row_date(row)})
    if len(days) < 3:
        return 'daily'
    gaps = [(date.fromisoformat(b) - date.fromisoformat(a)).days for a, b in zip(days, days[1:])]
    avg = sum(gaps) / len(gaps)
    if avg >= 20:
        return 'monthly'
    if avg >= 6:
        return 'weekly'
    return 'daily'


def index_ts_code_candidates(symbol):
    """Try the requested code first, then exchange/CSI aliases used by Tushare index_daily."""
    req = normalize_symbol(symbol) or str(symbol or '').strip().upper()
    if not req:
        return []
    aliases = [req]
    for alias in sorted(index_vendor_aliases(req)):
        if alias not in aliases:
            aliases.append(alias)
    return aliases


def adapt_index_recipe(recipe, query):
    """Swap stock daily transports for index symbols. Do not invent index data."""
    if not is_index_symbol((query or {}).get('symbol')) or (query or {}).get('dataset') != 'daily_prices':
        return recipe
    method = recipe.get('method')
    if method == 'daily':
        adapted={**recipe, 'method': 'index_daily'}
        adapted.pop('adjustment', None)
        return adapted
    if method == 'stock_zh_a_hist':
        return {**recipe, 'method': 'index_hist_csindex',
                'params': {'symbol': '$code', 'start_date': '$start_compact', 'end_date': '$end_compact'},
                'fallback': None}
    if method in {'stock_zh_a_daily', 'tdx_kline'}:
        raise RuntimeError(f'{method} 不支持指数代码（.CSI / 000xxx.SH / 399xxx.SZ）')
    return recipe


def looks_like_price_request(text):
    return bool(re.search(r'收盘|开盘|最高|最低|日线|行情|OHLC|ohlc|价格', str(text or '')))
