"""Single-security ETF acquisition handlers across all 6 providers.

Reference schema follows Tushare Pro (`etf_basic` + `fund_basic` for `etf_basic`;
`fund_daily` + `fund_adj` + `fund_nav` + `fund_share` for `etf_daily`), with
consistent normalized units across all providers:
- prices / NAV: 元
- volume: 手 (100 份/手)
- amount: 元
- fund_share: 万份
- rates / pct_change / turnover_rate / fees: %
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from .parsing import json_objects, map_rows, norm_date, number, tables


def _records(df) -> list[dict[str, Any]]:
    if df is None or getattr(df, 'empty', True):
        return []
    return json.loads(df.to_json(orient='records', date_format='iso', force_ascii=False, double_precision=15))


def _is_etf(symbol: str) -> bool:
    return bool(re.fullmatch(r'(?:5[1-8]\d{4}\.SH|15\d{4}\.SZ)', (symbol or '').upper()))


def _to_float(val: Any) -> float | None:
    if val is None or val == '':
        return None
    try:
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _share_to_wan(val: Any, unit: str = '') -> float | None:
    """Normalize share counts into 万份."""
    if val is None:
        return None
    text = str(val).strip().replace('份', '').replace('股', '')
    u = str(unit or '').strip().replace('份', '').replace('股', '')
    if '亿' in text or '亿' in u:
        num = number(text, '')
        if num is None:
            return None
        if '亿' in text:
            return num / 1e4
        return num * 1e4
    if '万' in text or '万' in u:
        num = number(text, '')
        if num is None:
            return None
        if '万' in text:
            return num / 1e4
        return num
    num = number(text, '')
    return (num / 1e4) if num is not None else None


def _vol_to_hands(val: Any, unit: str = '') -> float | None:
    """Normalize ETF volume into 手 (1 手 = 100 份/股)."""
    if val is None:
        return None
    text = str(val).strip()
    u = str(unit or '').strip()
    if '手' in text or '手' in u:
        return number(text, u)
    # 股 / 份 / 亿 / 万 -> convert to shares then divide by 100
    raw_shares = number(text, u)
    if raw_shares is None:
        return None
    return raw_shares / 100.0


def fetch(recipe: dict, bindings: dict, q: dict, sdk: Any = None, remote: Any = None) -> dict:
    provider = recipe['provider']
    dataset = q['dataset']
    if provider == 'tushare':
        return _fetch_tushare(dataset, bindings, q, sdk)
    if provider == 'akshare':
        return _fetch_akshare(dataset, bindings, q, sdk)
    if provider == 'wind':
        return _fetch_wind(dataset, bindings, q, remote)
    if provider == 'ifind':
        return _fetch_ifind(dataset, bindings, q, remote)
    if provider == 'tdx':
        return _fetch_tdx(dataset, bindings, q, remote)
    if provider == 'choice':
        return _fetch_choice(dataset, bindings, q, remote)
    raise ValueError(f'暂不支持 {provider} 的 ETF 查询')


# ---------------------------------------------------------------------------
# Tushare
# ---------------------------------------------------------------------------

def _fetch_tushare(dataset: str, bindings: dict, q: dict, sdk: Any) -> dict:
    symbol = q['symbol']
    fields = list(bindings.keys())
    raw: dict[str, Any] = {}
    notes: list[str] = []

    if dataset == 'etf_basic':
        etf_rows = _records(sdk.etf_basic(ts_code=symbol))
        raw['etf_basic'] = etf_rows
        fund_rows = []
        extra_fields = {'delist_date', 'custod_fee', 'fund_type', 'invest_type', 'benchmark', 'issue_amount', 'due_date'}
        if not etf_rows or set(fields) & extra_fields:
            try:
                fund_rows = _records(sdk.fund_basic(ts_code=symbol, market='E'))
                raw['fund_basic'] = fund_rows
            except Exception as exc:
                notes.append(f'Tushare fund_basic 补充字段失败：{exc}')
        if not etf_rows and not fund_rows:
            return {'data': [], 'raw': raw, 'upstream': 'Tushare etf_basic / fund_basic', 'notes': notes}
        e0 = etf_rows[0] if etf_rows else {}
        f0 = fund_rows[0] if fund_rows else {}
        row = {
            'symbol': symbol,
            'date': None,
            'name': e0.get('csname') or f0.get('name'),
            'extname': e0.get('extname'),
            'full_name': e0.get('cname'),
            'index_code': e0.get('index_code'),
            'index_name': e0.get('index_name'),
            'etf_type': e0.get('etf_type'),
            'fund_type': f0.get('fund_type'),
            'invest_type': f0.get('invest_type'),
            'exchange': e0.get('exchange') or symbol.split('.')[1],
            'list_status': e0.get('list_status') or f0.get('status'),
            'setup_date': norm_date(e0.get('setup_date') or f0.get('found_date')),
            'list_date': norm_date(e0.get('list_date') or f0.get('list_date')),
            'delist_date': norm_date(f0.get('delist_date')),
            'mgr_name': e0.get('mgr_name') or f0.get('management'),
            'custod_name': e0.get('custod_name') or f0.get('custodian'),
            'mgt_fee': _to_float(e0.get('mgt_fee') if e0.get('mgt_fee') is not None else f0.get('m_fee')),
            'custod_fee': _to_float(f0.get('c_fee')),
            'benchmark': f0.get('benchmark'),
        }
        return {
            'data': [{'symbol': symbol, 'date': None, **{f: row.get(f) for f in fields}}],
            'raw': raw,
            'upstream': 'Tushare etf_basic + fund_basic',
            'notes': notes,
        }

    # etf_daily
    start = q['start_date'].replace('-', '')
    end = q['end_date'].replace('-', '')
    adjust = q.get('adjust') or 'none'
    need_daily = bool(set(fields) & {'open', 'high', 'low', 'close', 'pre_close', 'change', 'pct_change', 'volume', 'amount'})
    need_adj = adjust != 'none' or 'adj_factor' in fields
    need_nav = bool(set(fields) & {'unit_nav', 'accum_nav', 'adj_nav', 'net_asset'})
    need_share = 'fund_share' in fields

    by_date: dict[str, dict[str, Any]] = {}

    if need_daily:
        daily_rows = _records(sdk.fund_daily(ts_code=symbol, start_date=start, end_date=end))
        raw['fund_daily'] = daily_rows
        for item in daily_rows:
            d = norm_date(item.get('trade_date'))
            if not d:
                continue
            entry = by_date.setdefault(d, {'symbol': symbol, 'date': d})
            entry['open'] = _to_float(item.get('open'))
            entry['high'] = _to_float(item.get('high'))
            entry['low'] = _to_float(item.get('low'))
            entry['close'] = _to_float(item.get('close'))
            entry['pre_close'] = _to_float(item.get('pre_close'))
            entry['change'] = _to_float(item.get('change'))
            entry['pct_change'] = _to_float(item.get('pct_chg'))
            entry['volume'] = _to_float(item.get('vol'))
            amt = _to_float(item.get('amount'))
            entry['amount'] = (amt * 1000.0) if amt is not None else None

    if need_adj:
        adj_end = date.today().strftime('%Y%m%d') if adjust == 'qfq' else end
        adj_rows = _records(sdk.fund_adj(ts_code=symbol, start_date=start, end_date=adj_end))
        raw['fund_adj'] = adj_rows
        factors = {}
        for item in adj_rows:
            d = norm_date(item.get('trade_date'))
            fac = _to_float(item.get('adj_factor'))
            if d and fac is not None:
                factors[d] = fac
        if factors:
            sorted_days = sorted(factors.keys())
            anchor = factors[sorted_days[-1]] if adjust == 'qfq' else factors[sorted_days[0]]
            for d, entry in by_date.items():
                fac = factors.get(d)
                entry['adj_factor'] = fac
                if adjust != 'none' and fac is not None and anchor:
                    ratio = fac / anchor
                    for col in ('open', 'high', 'low', 'close', 'pre_close'):
                        if entry.get(col) is not None:
                            entry[col] = round(entry[col] * ratio, 6)
            if not need_daily:
                for d, fac in factors.items():
                    if q['start_date'] <= d <= q['end_date']:
                        by_date.setdefault(d, {'symbol': symbol, 'date': d})['adj_factor'] = fac
        elif adjust != 'none':
            raise RuntimeError('Tushare fund_adj 未返回该 ETF 复权因子')

    if need_nav:
        try:
            nav_rows = _records(sdk.fund_nav(ts_code=symbol, start_date=start, end_date=end))
            raw['fund_nav'] = nav_rows
            for item in nav_rows:
                d = norm_date(item.get('nav_date'))
                if not d or not (q['start_date'] <= d <= q['end_date']):
                    continue
                entry = by_date.setdefault(d, {'symbol': symbol, 'date': d})
                entry['unit_nav'] = _to_float(item.get('unit_nav'))
                entry['accum_nav'] = _to_float(item.get('accum_nav'))
                entry['adj_nav'] = _to_float(item.get('adj_nav'))
                entry['net_asset'] = _to_float(item.get('net_asset'))
        except Exception as exc:
            notes.append(f'Tushare fund_nav 查询失败：{exc}')

    if need_share:
        try:
            share_rows = _records(sdk.fund_share(ts_code=symbol, start_date=start, end_date=end))
            raw['fund_share'] = share_rows
            for item in share_rows:
                d = norm_date(item.get('trade_date'))
                if not d or not (q['start_date'] <= d <= q['end_date']):
                    continue
                entry = by_date.setdefault(d, {'symbol': symbol, 'date': d})
                entry['fund_share'] = _to_float(item.get('fd_share'))
        except Exception as exc:
            notes.append(f'Tushare fund_share 查询失败：{exc}')

    out = [
        {'symbol': symbol, 'date': d, **{f: by_date[d].get(f) for f in fields}}
        for d in sorted(by_date.keys())
    ]
    return {'data': out, 'raw': raw, 'upstream': 'Tushare fund_daily / fund_adj / fund_nav / fund_share', 'notes': notes}


# ---------------------------------------------------------------------------
# AKShare
# ---------------------------------------------------------------------------

def _fetch_akshare(dataset: str, bindings: dict, q: dict, sdk: Any) -> dict:
    symbol = q['symbol']
    code, market = symbol.split('.')
    sina_code = market.lower() + code
    fields = list(bindings.keys())
    notes: list[str] = []

    if dataset == 'etf_basic':
        df = sdk.fund_etf_category_sina(symbol='ETF基金')
        rows = _records(df)
        matched = next((r for r in rows if str(r.get('代码') or '').lower() == sina_code), None)
        if not matched:
            return {'data': [], 'raw': {'count': len(rows)}, 'upstream': 'AKShare fund_etf_category_sina', 'notes': notes}
        row = {
            'symbol': symbol,
            'date': None,
            'name': matched.get('名称'),
            'exchange': market,
            'list_status': 'L',
        }
        return {
            'data': [{'symbol': symbol, 'date': None, **{f: row.get(f) for f in fields}}],
            'raw': matched,
            'upstream': 'AKShare fund_etf_category_sina',
            'notes': notes,
        }

    # etf_daily
    start = q['start_date'].replace('-', '')
    end = q['end_date'].replace('-', '')
    adjust = q.get('adjust') or 'none'
    ak_adjust = '' if adjust == 'none' else adjust
    rows_out: list[dict[str, Any]] = []
    raw: Any = {}
    upstream = 'AKShare fund_etf_hist_em'

    try:
        df = sdk.fund_etf_hist_em(symbol=code, period='daily', start_date=start, end_date=end, adjust=ak_adjust)
        raw = _records(df)
        for item in raw:
            d = norm_date(item.get('日期'))
            if not d or not (q['start_date'] <= d <= q['end_date']):
                continue
            row = {
                'symbol': symbol,
                'date': d,
                'open': _to_float(item.get('开盘')),
                'high': _to_float(item.get('最高')),
                'low': _to_float(item.get('最低')),
                'close': _to_float(item.get('收盘')),
                'change': _to_float(item.get('涨跌额')),
                'pct_change': _to_float(item.get('涨跌幅')),
                'volume': _to_float(item.get('成交量')),
                'amount': _to_float(item.get('成交额')),
                'turnover_rate': _to_float(item.get('换手率')),
            }
            rows_out.append({'symbol': symbol, 'date': d, **{f: row.get(f) for f in fields}})
    except Exception as exc_em:
        if adjust != 'none':
            raise RuntimeError(f'AKShare 东方财富复权 ETF 日线失败：{exc_em}') from exc_em
        notes.append(f'东方财富 ETF 日线接口异常（{exc_em}），已回退新浪 fund_etf_hist_sina（不复权）。')
        upstream = 'AKShare fund_etf_hist_sina'
        df = sdk.fund_etf_hist_sina(symbol=sina_code)
        all_rows = _records(df)
        raw = [r for r in all_rows if q['start_date'] <= (norm_date(r.get('date')) or '') <= q['end_date']]
        for item in raw:
            d = norm_date(item.get('date'))
            if not d:
                continue
            vol_shares = _to_float(item.get('volume'))
            row = {
                'symbol': symbol,
                'date': d,
                'open': _to_float(item.get('open')),
                'high': _to_float(item.get('high')),
                'low': _to_float(item.get('low')),
                'close': _to_float(item.get('close')),
                'volume': (vol_shares / 100.0) if vol_shares is not None else None,
                'amount': _to_float(item.get('amount')),
            }
            rows_out.append({'symbol': symbol, 'date': d, **{f: row.get(f) for f in fields}})

    rows_out.sort(key=lambda r: r['date'] or '')
    return {'data': rows_out, 'raw': raw, 'upstream': upstream, 'notes': notes}


# ---------------------------------------------------------------------------
# Wind
# ---------------------------------------------------------------------------

def _fetch_wind(dataset: str, bindings: dict, q: dict, remote: Any) -> dict:
    symbol = q['symbol']
    fields = list(bindings.keys())
    if dataset == 'etf_basic':
        question = f'查询{symbol}的基金简称、基金全称、基金管理人、基金托管人、上市日期、成立日期、跟踪指数名称、管理费率、托管费率'
        raw = remote.call('get_stock_basicinfo', {'question': question})
        mapped, _ = map_rows(tables(raw), fields, symbol, dataset, bindings=bindings)
        return {'data': mapped, 'raw': raw, 'upstream': 'Wind get_stock_basicinfo', 'notes': []}

    adjust = q.get('adjust') or 'none'
    aftype = {'none': '0', 'qfq': '1', 'hfq': '2'}[adjust]
    raw = remote.call('get_stock_kline', {
        'windcode': symbol,
        'begin_date': q['start_date'],
        'end_date': q['end_date'],
        'period': '10',
        'aftype': aftype,
    })
    out = []
    for row, units in tables(raw):
        d = norm_date(row.get('TIME') or row.get('date') or row.get('日期'))
        if not d or not (q['start_date'] <= d <= q['end_date']):
            continue
        item = {
            'symbol': symbol,
            'date': d,
            'open': number(row.get('OPEN'), units.get('OPEN', '')),
            'high': number(row.get('HIGH'), units.get('HIGH', '')),
            'low': number(row.get('LOW'), units.get('LOW', '')),
            'close': number(row.get('MATCH') or row.get('CLOSE'), units.get('MATCH', '')),
            'pre_close': number(row.get('PRE_CLOSE'), units.get('PRE_CLOSE', '')),
            'pct_change': number(row.get('PCT_CHG'), units.get('PCT_CHG', '')),
            'volume': _vol_to_hands(row.get('VOLUME'), units.get('VOLUME', '')),
            'amount': number(row.get('TURNOVER') or row.get('AMOUNT'), units.get('TURNOVER', '')),
        }
        out.append({'symbol': symbol, 'date': d, **{f: item.get(f) for f in fields}})
    out.sort(key=lambda r: r['date'] or '')
    return {'data': out, 'raw': raw, 'upstream': 'Wind get_stock_kline', 'notes': []}


# ---------------------------------------------------------------------------
# iFinD
# ---------------------------------------------------------------------------

def _fetch_ifind(dataset: str, bindings: dict, q: dict, remote: Any) -> dict:
    symbol = q['symbol']
    fields = list(bindings.keys())
    if dataset == 'etf_basic':
        query = f'{symbol} 基金简称 基金全称 基金管理人 基金托管人 上市日期 基金成立日 跟踪指数名称 管理费率 托管费率'
        raw = remote.call('get_security_indicators', {'market': '基金', 'query': query})
        merged: dict[str, Any] = {'symbol': symbol, 'date': None}
        for row, units in tables(raw):
            merged['name'] = merged.get('name') or row.get('基金简称') or row.get('证券简称')
            merged['full_name'] = merged.get('full_name') or row.get('基金全称')
            merged['mgr_name'] = merged.get('mgr_name') or row.get('基金管理人')
            merged['custod_name'] = merged.get('custod_name') or row.get('基金托管人')
            merged['index_name'] = merged.get('index_name') or row.get('跟踪指数名称') or row.get('跟踪指数')
            merged['setup_date'] = merged.get('setup_date') or norm_date(row.get('基金成立日') or row.get('成立日期'))
            merged['list_date'] = merged.get('list_date') or norm_date(row.get('上市日期'))
            for k, v in row.items():
                if '管理费率' in k and merged.get('mgt_fee') is None:
                    merged['mgt_fee'] = number(v, units.get(k, ''))
                elif '托管费率' in k and merged.get('custod_fee') is None:
                    merged['custod_fee'] = number(v, units.get(k, ''))
        if all(merged.get(f) is None for f in fields):
            return {'data': [], 'raw': raw, 'upstream': 'iFinD get_security_indicators (基金)', 'notes': []}
        return {
            'data': [{'symbol': symbol, 'date': None, **{f: merged.get(f) for f in fields}}],
            'raw': raw,
            'upstream': 'iFinD get_security_indicators (基金)',
            'notes': [],
        }

    # etf_daily
    adjust = q.get('adjust') or 'none'
    need_adj = adjust in {'qfq', 'hfq'}
    factor_part = ' 基金净值复权因子' if need_adj else ''
    query = f'{symbol} {q["start_date"]}至{q["end_date"]} 开盘价 收盘价 最高价 最低价 成交量 成交额 涨跌幅 单位净值 累计单位净值 基金份额{factor_part}'
    raw = remote.call('get_security_indicators', {'market': '基金', 'query': query})
    raw_out: Any = raw
    anchor_factor = None
    if adjust == 'qfq':
        anchor_raw = remote.call('get_security_indicators', {'market': '基金', 'query': f'{symbol} 最新基金净值复权因子'})
        raw_out = {'daily': raw, 'anchor': anchor_raw}
        for row, units in tables(anchor_raw):
            fac = next((number(v, units.get(k, '')) for k, v in row.items() if '复权因子' in str(k) and number(v, units.get(k, '')) is not None), None)
            if fac is not None and fac > 0:
                anchor_factor = fac
                break
        if not anchor_factor:
            raise RuntimeError(f'iFinD 未返回 {symbol} 最新基金净值复权因子，无法完成前复权计算')

    by_date: dict[str, dict[str, Any]] = {}
    factors_by_date: dict[str, float] = {}
    for row, units in tables(raw):
        d = norm_date(row.get('日期') or row.get('交易日期') or row.get('净值日期'))
        if not d or not (q['start_date'] <= d <= q['end_date']):
            continue
        entry = by_date.setdefault(d, {'symbol': symbol, 'date': d})
        for k, v in row.items():
            if v is None or str(v).strip() in ('', '--', '-'):
                continue
            u = units.get(k, '')
            if '复权因子' in k:
                fac = number(v, u)
                if fac is not None:
                    factors_by_date[d] = fac
                    entry['adj_factor'] = fac
            elif '开盘价' in k:
                entry['open'] = number(v, u)
            elif '最高价' in k:
                entry['high'] = number(v, u)
            elif '最低价' in k:
                entry['low'] = number(v, u)
            elif '收盘价' in k and '前' not in k and '昨' not in k:
                entry['close'] = number(v, u)
            elif '前收盘' in k or '昨收盘' in k:
                entry['pre_close'] = number(v, u)
            elif '涨跌幅' in k:
                entry['pct_change'] = number(v, u)
            elif '成交量' in k:
                entry['volume'] = _vol_to_hands(v, u or k)
            elif '成交额' in k:
                entry['amount'] = number(v, u or k)
            elif '累计单位净值' in k:
                entry['accum_nav'] = number(v, u)
            elif '单位净值' in k and '增长率' not in k and '币种' not in k:
                entry['unit_nav'] = number(v, u)
            elif '基金份额' in k:
                entry['fund_share'] = _share_to_wan(v, u or k)
    if need_adj:
        for d, entry in by_date.items():
            fac = factors_by_date.get(d)
            if fac is None:
                raise RuntimeError(f'iFinD 未返回 {symbol} 在 {d} 的基金净值复权因子，无法完成复权计算')
            ratio = (fac / anchor_factor) if adjust == 'qfq' else fac
            for pf in ('open', 'high', 'low', 'close', 'pre_close'):
                if entry.get(pf) is not None:
                    entry[pf] = round(entry[pf] * ratio, 6)
    out = [
        {'symbol': symbol, 'date': d, **{f: by_date[d].get(f) for f in fields}}
        for d in sorted(by_date.keys())
        if any(by_date[d].get(f) is not None for f in fields)
    ]
    return {'data': out, 'raw': raw_out, 'upstream': 'iFinD get_security_indicators (基金)', 'notes': []}


# ---------------------------------------------------------------------------
# TDX
# ---------------------------------------------------------------------------

def _fetch_tdx(dataset: str, bindings: dict, q: dict, remote: Any) -> dict:
    symbol = q['symbol']
    code, market = symbol.split('.')
    setcode = '1' if market == 'SH' else '0'
    fields = list(bindings.keys())

    if dataset == 'etf_basic':
        raw = remote.call('tdx_kline', {'code': code, 'setcode': setcode, 'period': '4', 'wantNum': 1, 'startxh': 0, 'tqFlag': '0'})
        name = None
        for c in (raw.get('content') or []):
            if isinstance(c, dict):
                m = re.search(r'【([^】]+)】', c.get('text', ''))
                if m:
                    name = m.group(1).strip()
                    break
        if not name:
            return {'data': [], 'raw': raw, 'upstream': '通达信 tdx_kline', 'notes': []}
        row = {'symbol': symbol, 'date': None, 'name': name, 'exchange': market}
        return {'data': [{'symbol': symbol, 'date': None, **{f: row.get(f) for f in fields}}], 'raw': raw, 'upstream': '通达信 tdx_kline', 'notes': []}

    # etf_daily via paginated tdx_kline (700 rows per page)
    adjust = q.get('adjust') or 'none'
    tq_flag = {'none': '0', 'qfq': '1', 'hfq': '2'}[adjust]
    by_date: dict[str, dict[str, Any]] = {}
    raw_pages = []
    page_size = 700
    for page in range(15):
        raw = remote.call('tdx_kline', {
            'code': code, 'setcode': setcode, 'period': '4',
            'wantNum': page_size, 'startxh': page * page_size, 'tqFlag': tq_flag,
        })
        raw_pages.append(raw)
        rows = []
        for c in (raw.get('content') or []):
            if isinstance(c, dict):
                for obj in json_objects(c.get('text', '')):
                    if isinstance(obj, dict) and isinstance(obj.get('Rows'), list):
                        rows.extend(obj['Rows'])
        if not rows:
            break
        page_dates = []
        for item in rows:
            d = norm_date(item.get('Data') or item.get('Date'))
            if not d:
                continue
            page_dates.append(d)
            if not (q['start_date'] <= d <= q['end_date']):
                continue
            by_date[d] = {
                'symbol': symbol,
                'date': d,
                'open': _to_float(item.get('Open')),
                'high': _to_float(item.get('High')),
                'low': _to_float(item.get('Low')),
                'close': _to_float(item.get('Close')),
                'volume': _vol_to_hands(item.get('RawVolume') or item.get('Volume'), '份'),
                'amount': _to_float(item.get('RawAmount') or item.get('Amount')),
            }
        if len(rows) < page_size or (page_dates and min(page_dates) <= q['start_date']):
            break

    # Supplement unit_nav / pct_change via tdx_indicator_select(rang='JJ') when single-day requested
    if set(fields) & {'unit_nav', 'pct_change'} and q['start_date'] == q['end_date']:
        try:
            ind_raw = remote.call('tdx_indicator_select', {
                'message': f'{code} {q["start_date"]} 收盘价、涨跌幅、单位净值',
                'rang': 'JJ',
            })
            raw_pages.append(ind_raw)
            for row, units in tables(ind_raw):
                for k, v in row.items():
                    if '单位净值' in k:
                        by_date.setdefault(q['start_date'], {'symbol': symbol, 'date': q['start_date']})['unit_nav'] = number(v, units.get(k, ''))
                    elif '涨跌幅' in k:
                        by_date.setdefault(q['start_date'], {'symbol': symbol, 'date': q['start_date']})['pct_change'] = number(v, units.get(k, ''))
        except Exception:
            pass

    out = [
        {'symbol': symbol, 'date': d, **{f: by_date[d].get(f) for f in fields}}
        for d in sorted(by_date.keys())
        if any(by_date[d].get(f) is not None for f in fields)
    ]
    return {'data': out, 'raw': raw_pages, 'upstream': '通达信 tdx_kline', 'notes': []}


# ---------------------------------------------------------------------------
# Choice (东方财富妙想)
# ---------------------------------------------------------------------------

def _parse_choice_matrix(raw: dict) -> list[dict[str, Any]]:
    """Parse Choice `mx_fund_finance_data` matrix JSON into flat dated or undated records."""
    records_out: list[dict[str, Any]] = []
    for c in (raw.get('content') or []):
        if not isinstance(c, dict):
            continue
        for obj in json_objects(c.get('text', '')):
            blocks = obj.get('data') if isinstance(obj, dict) else None
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                cols = block.get('columns') or []
                items = block.get('items') or []
                if len(cols) < 2 or not items:
                    continue
                header0 = str(cols[0])
                sym_m = re.search(r'(\d{6}\.(?:SH|SZ|BJ))', header0.upper())
                sym = sym_m.group(1) if sym_m else None
                for col_idx in range(1, len(cols)):
                    col_name = str(cols[col_idx])
                    d = norm_date(col_name)
                    rec: dict[str, Any] = {'_symbol': sym, '_date': d}
                    for row in items:
                        if isinstance(row, list) and len(row) > col_idx:
                            rec[str(row[0]).strip()] = row[col_idx]
                    records_out.append(rec)
    return records_out


def _fetch_choice(dataset: str, bindings: dict, q: dict, remote: Any) -> dict:
    symbol = q['symbol']
    fields = list(bindings.keys())
    if dataset == 'etf_basic':
        query = f'{symbol} 基金简称、基金全称、基金管理人、基金托管人、上市日期、成立日期、跟踪指数、管理费率、托管费率'
        raw = remote.call('mx_fund_finance_data', {'query': query})
        recs = _parse_choice_matrix(raw)
        if not recs:
            return {'data': [], 'raw': raw, 'upstream': '妙想 mx_fund_finance_data', 'notes': []}
        r0 = recs[0]
        row = {
            'symbol': symbol,
            'date': None,
            'name': r0.get('基金简称') or r0.get('证券简称'),
            'full_name': r0.get('基金全称'),
            'mgr_name': r0.get('基金管理人'),
            'custod_name': r0.get('基金托管人'),
            'index_name': r0.get('跟踪指数名称') or r0.get('跟踪指数'),
            'setup_date': norm_date(r0.get('基金成立日') or r0.get('成立日期')),
            'list_date': norm_date(r0.get('上市日期')),
            'mgt_fee': number(r0.get('管理费率'), '%'),
            'custod_fee': number(r0.get('托管费率'), '%'),
        }
        return {'data': [{'symbol': symbol, 'date': None, **{f: row.get(f) for f in fields}}], 'raw': raw, 'upstream': '妙想 mx_fund_finance_data', 'notes': []}

    adjust = q.get('adjust') or 'none'
    need_adj = adjust in {'qfq', 'hfq'}
    factor_part = '、复权因子(前)' if adjust == 'qfq' else ('、复权因子(后)' if adjust == 'hfq' else '')
    query = f'{symbol} {q["start_date"]}至{q["end_date"]} 开盘价、最高价、最低价、收盘价、成交量、成交额、涨跌幅、单位净值、累计单位净值、基金份额{factor_part}'
    raw = remote.call('mx_fund_finance_data', {'query': query})
    by_date: dict[str, dict[str, Any]] = {}
    factors_by_date: dict[str, float] = {}
    for rec in _parse_choice_matrix(raw):
        d = rec.get('_date')
        if not d or not (q['start_date'] <= d <= q['end_date']):
            continue
        entry = by_date.setdefault(d, {'symbol': symbol, 'date': d})
        for k, v in rec.items():
            if k.startswith('_') or v is None or str(v).strip() in ('', '--', '-'):
                continue
            if '复权因子' in k:
                fac = number(v)
                if fac is not None:
                    if (adjust == 'qfq' and '前' in k) or (adjust == 'hfq' and '后' in k):
                        factors_by_date[d] = fac
                        entry['adj_factor'] = fac
            elif '开盘价' in k:
                entry['open'] = number(v, '元')
            elif '最高价' in k:
                entry['high'] = number(v, '元')
            elif '最低价' in k:
                entry['low'] = number(v, '元')
            elif '收盘价' in k and '前' not in k and '昨' not in k:
                entry['close'] = number(v, '元')
            elif '前收盘' in k or '昨收盘' in k:
                entry['pre_close'] = number(v, '元')
            elif '涨跌幅' in k:
                entry['pct_change'] = number(v, '%')
            elif '成交量' in k:
                entry['volume'] = _vol_to_hands(v)
            elif '成交额' in k:
                entry['amount'] = number(v, '元')
            elif '累计单位净值' in k:
                entry['accum_nav'] = number(v, '元')
            elif '单位净值' in k and '增长率' not in k:
                entry['unit_nav'] = number(v, '元')
            elif '基金份额' in k:
                entry['fund_share'] = _share_to_wan(v)
    if need_adj:
        for d, entry in by_date.items():
            fac = factors_by_date.get(d)
            if fac is None:
                raise RuntimeError(f'妙想 mx_fund_finance_data 未返回 {symbol} 在 {d} 的{adjust}复权因子，无法完成复权计算')
            for pf in ('open', 'high', 'low', 'close', 'pre_close'):
                if entry.get(pf) is not None:
                    entry[pf] = round(entry[pf] * fac, 6)
    out = [
        {'symbol': symbol, 'date': d, **{f: by_date[d].get(f) for f in fields}}
        for d in sorted(by_date.keys())
        if any(by_date[d].get(f) is not None for f in fields)
    ]
    return {'data': out, 'raw': raw, 'upstream': '妙想 mx_fund_finance_data', 'notes': []}
