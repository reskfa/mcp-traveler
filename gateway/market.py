"""Cross-security market queries, coverage and close-to-close returns."""
from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
import weakref
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from . import config, core
from .market_provider import (
    CAPABILITIES, CB_PLACEHOLDER_FLAG, INDEX_SYMBOL_RE,
    OPTIONAL_UNRETURNED_FIELDS, STOCK_SYMBOL_RE,
    is_cb_symbol, is_etf_symbol, is_index_symbol, market_fields_for,
    normalize_symbol, pack_missing_dates, tushare_prefers_symbol_range,
)


Provider = Literal['auto', 'tushare', 'akshare', 'wind', 'ifind', 'tdx', 'choice']
Scope = Literal['stock', 'convertible_bond', 'etf', 'index']

FIELD_META = {
    'open': ('开盘价', '元'), 'high': ('最高价', '元'), 'low': ('最低价', '元'), 'close': ('收盘价', '元'),
    'volume': ('成交量', '股/手'), 'amount': ('成交额', '元'), 'turnover_rate': ('换手率', '%'),
    'pre_close': ('前收盘价', '元'), 'pct_change': ('涨跌幅', '%'),
    'conversion_value': ('转股价值（平价）', '元/100元面值'),
    'conversion_premium': ('转股溢价率', '%'),
    'bond_floor': ('纯债价值（债底）', '元/100元面值'),
    'bond_floor_premium': ('纯债溢价率', '%'),
    'name': ('证券简称', ''), 'list_date': ('上市日期', ''), 'delist_date': ('退市/摘牌日期', ''),
    'return_pct': ('区间价格收益率', '%'), 'return_method': ('收益计算方式', ''),
    'window_start': ('窗口开始日', ''), 'window_end': ('窗口结束日', ''), 'baseline_date': ('基准日', ''),
    'close_baseline': ('基准日复权收盘价', '元'), 'close_end': ('结束日复权收盘价', '元'),
    'provider': ('收益序列来源', ''), 'rank': ('排名', ''),
    CB_PLACEHOLDER_FLAG: ('停牌或占位', ''),
}

MARKET_DEFAULTS = {
    'batch_size': 50, 'max_concurrency': 4, 'per_provider_concurrency': 2,
    'min_request_interval_seconds': .25, 'max_elapsed_seconds': 900,
    'explicit_symbols_max_elapsed_seconds': 90,
    'max_symbols': 10000, 'max_symbol_days': 250000,
}


def _iso(value):
    if value and date.fromisoformat(value).isoformat() != value:
        raise ValueError('日期使用 YYYY-MM-DD')
    return value


def _is_cb(symbol):
    return is_cb_symbol(symbol)


def _is_etf(symbol):
    return is_etf_symbol(symbol)


def _scope_symbols(scope, symbols):
    if symbols is None:
        return None
    if not symbols:
        raise ValueError('symbols空数组无效；省略symbols才表示全市场')
    output = []
    for value in symbols:
        symbol = str(value).upper()
        normalized = normalize_symbol(symbol)
        if scope == 'index':
            if not re.fullmatch(INDEX_SYMBOL_RE, symbol) or normalized != symbol:
                raise ValueError(
                    f'指数代码格式不正确：{value}；请使用 000922.CSI、000688.SH、399006.SZ 这类指数代码，'
                    f'不要把普通股票代码当作指数'
                )
        else:
            if is_index_symbol(symbol):
                raise ValueError(f'{symbol}是中证指数代码，请使用 scope=index，不能当作股票/转债/ETF')
            if not re.fullmatch(STOCK_SYMBOL_RE, symbol) or normalized != symbol:
                raise ValueError(f'证券代码格式不正确：{value}')
            if scope == 'convertible_bond' and not _is_cb(symbol):
                raise ValueError(f'{symbol}不是网关支持的可转债代码')
            if scope == 'etf' and not _is_etf(symbol):
                raise ValueError(f'{symbol}不是网关支持的ETF代码')
            if scope == 'stock' and _is_cb(symbol):
                raise ValueError(f'{symbol}是转债，请使用convertible_bond范围')
            if scope == 'stock' and _is_etf(symbol):
                raise ValueError(f'{symbol}是ETF，请使用etf范围')
        if symbol not in output:
            output.append(symbol)
    return output


class MarketUniverseRequest(BaseModel):
    scope: Scope
    as_of_date: str | None = None
    provider: Provider = 'auto'

    @model_validator(mode='after')
    def valid(self):
        _iso(self.as_of_date)
        if self.scope == 'index':
            raise ValueError('指数没有全市场名单接口；请用 query_daily_prices / query_market_daily(scope=index, symbols=[...])')
        return self


class MarketDailyRequest(BaseModel):
    scope: Scope
    start_date: str
    end_date: str
    symbols: list[str] | None = None
    fields: list[str] | None = None
    provider: Provider = 'auto'
    adjust: Literal['none', 'qfq', 'hfq'] = 'none'
    sort_by: Literal['date', 'symbol', 'pct_change'] | None = None
    order: Literal['asc', 'desc'] = 'asc'
    top_n: int | None = Field(default=None, ge=1, le=1000)

    @model_validator(mode='after')
    def valid(self):
        _iso(self.start_date); _iso(self.end_date)
        if self.start_date > self.end_date:
            raise ValueError('开始日期不能晚于结束日期')
        self.symbols = _scope_symbols(self.scope, self.symbols)
        if self.scope == 'index' and self.symbols is None:
            raise ValueError('指数日线必须显式提供 symbols，不支持全市场指数')
        if self.scope == 'index' and self.adjust != 'none':
            raise ValueError('指数日线不接受复权参数')
        if self.scope == 'convertible_bond' and self.adjust != 'none':
            raise ValueError('转债不接受复权参数')
        self.fields = list(dict.fromkeys(self.fields or ['close', 'pct_change']))
        allowed = market_fields_for(self.scope)
        bad = sorted(set(self.fields) - set(allowed))
        if bad:
            raise ValueError(
                f'包含不支持的市场日线字段：{", ".join(bad)}；'
                f'当前 scope={self.scope} 允许：{", ".join(allowed)}'
            )
        if self.sort_by == 'pct_change' and self.start_date != self.end_date:
            raise ValueError('按单日涨跌幅排序时start_date必须等于end_date')
        return self


class MarketReturnsRequest(BaseModel):
    scope: Scope
    end_date: str
    start_date: str | None = None
    trading_days: int | None = Field(default=None, ge=1, le=250)
    symbols: list[str] | None = None
    provider: Provider = 'auto'
    order: Literal['asc', 'desc'] = 'asc'
    top_n: int | None = Field(default=None, ge=1, le=1000)

    @model_validator(mode='after')
    def valid(self):
        _iso(self.start_date); _iso(self.end_date)
        if bool(self.start_date) == bool(self.trading_days):
            raise ValueError('start_date与trading_days必须二选一')
        if self.start_date and self.start_date > self.end_date:
            raise ValueError('开始日期不能晚于结束日期')
        self.symbols = _scope_symbols(self.scope, self.symbols)
        if self.scope == 'index' and self.symbols is None:
            raise ValueError('指数收益必须显式提供 symbols')
        return self


_LIMITERS = weakref.WeakKeyDictionary()


def _settings(c):
    return {**MARKET_DEFAULTS, **c.get('market', {})}


def _limiters(settings):
    loop = asyncio.get_running_loop()
    if loop not in _LIMITERS:
        _LIMITERS[loop] = {
            'global': asyncio.Semaphore(settings['max_concurrency']),
            'providers': {name: asyncio.Semaphore(settings['per_provider_concurrency']) for name in config.PROVIDERS},
            'locks': {name: asyncio.Lock() for name in config.PROVIDERS},
            'next_start': {name: 0.0 for name in config.PROVIDERS},
        }
    return _LIMITERS[loop]


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('市场查询达到总时限')
    return remaining


def _query_deadline(start, settings, symbols):
    """Cap explicit multi-security calls under typical MCP client waits; full-market keeps the long budget."""
    budget = float(settings.get('max_elapsed_seconds', 900))
    if symbols is not None:
        cap = float(settings.get('explicit_symbols_max_elapsed_seconds', 90))
        budget = min(budget, cap)
    return start + budget


async def _invoke_limited(name, query, timeout, deadline, settings):
    limiters = _limiters(settings)
    await asyncio.wait_for(limiters['global'].acquire(), _remaining(deadline))
    try:
        await asyncio.wait_for(limiters['providers'][name].acquire(), _remaining(deadline))
        try:
            async with limiters['locks'][name]:
                delay = limiters['next_start'][name] - time.monotonic()
                if delay > 0:
                    await asyncio.wait_for(asyncio.sleep(delay), _remaining(deadline))
                limiters['next_start'][name] = time.monotonic() + settings['min_request_interval_seconds']
            result = await asyncio.wait_for(core.invoke(name, query, min(timeout, _remaining(deadline))), _remaining(deadline))
            core.record(name, True)
            return result
        finally:
            limiters['providers'][name].release()
    finally:
        limiters['global'].release()


def _route(c, scope, provider):
    if provider != 'auto':
        return [provider]
    dataset = {'stock': 'daily_prices', 'convertible_bond': 'cb_daily', 'etf': 'etf_daily', 'index': 'daily_prices'}[scope]
    route = c['routes'].get(dataset, c.get('global_route', config.PROVIDERS))

    def priority(name):
        capability = CAPABILITIES.get(name, {})
        if capability.get('native_full'):
            return 0
        if capability.get('native_batch'):
            return 1
        if capability.get('scalar'):
            return 2
        return 3

    # Single-security route preferences must not put hundreds of scalar calls
    # ahead of a provider that can fetch the whole market in one request.
    return sorted(route, key=priority)


def _query_fields(fields):
    return {field: {'label': FIELD_META.get(field, (field, ''))[0], 'unit': FIELD_META.get(field, (field, ''))[1]} for field in fields}


def _store(kind, request, payload, top_n=None):
    rid = uuid.uuid4().hex
    folder = config.ROOT / 'local/results'
    folder.mkdir(parents=True, exist_ok=True)
    data = payload['data']
    provenance = payload['field_sources']
    providers = list(dict.fromkeys(source for row in provenance for source in row.values()))
    full_count = len(data)
    answer = {
        **{key: value for key, value in payload.items() if key not in {'data', 'field_sources', 'raws'}},
        'id': rid, 'dataset': f'market_{kind}', 'query': request.model_dump(),
        'requested_provider': request.provider, 'provider': providers[0] if len(providers) == 1 else ('mixed' if providers else None),
        'providers': providers, 'fetched_at': core.now(), 'row_count': full_count, 'full_row_count': full_count,
        'data': data, 'field_sources': provenance,
        'raw_path': str(folder / f'{rid}.raw.json'), 'data_path': str(folder / f'{rid}.json'),
        'download_url': f'/api/results/{rid}/csv', 'raw_url': f'/api/results/{rid}/raw',
    }
    if top_n:
        answer['projection'] = {'type': 'top_n', 'top_n': top_n, 'full_row_count': full_count, 'returned_row_count': min(top_n, full_count)}
    config.write_json(folder / f'{rid}.raw.json', config.redact(payload.get('raws', [])))
    config.write_json(folder / f'{rid}.json', config.redact(answer))
    if top_n:
        answer['data'] = data[:top_n]
        answer['field_sources'] = provenance[:top_n]
        answer['row_count'] = len(answer['data'])
    return answer


async def _run_tasks(tasks, deadline, settings):
    results = []
    wave_size = max(1, settings['max_concurrency'] * 2)
    for offset in range(0, len(tasks), wave_size):
        if time.monotonic() >= deadline:
            for task in tasks[offset:]:
                results.append({'task': task, 'status': 'not_attempted', 'error': '达到总时限，未发起请求'})
            break
        wave = tasks[offset:offset + wave_size]
        async def run(task):
            try:
                result = await _invoke_limited(task['provider'], {'market_call': task['call']}, task['timeout'], deadline, settings)
                return {'task': task, 'status': 'success', 'result': result}
            except Exception as exc:
                return {'task': task, 'status': 'timeout' if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) else 'error',
                        'error': config.redact(str(exc) or '请求超时')}
        results.extend(await asyncio.gather(*(run(task) for task in wave)))
    return results


async def _calendar(start_date, end_date, provider, c, deadline, settings):
    if provider != 'auto':
        candidates = [provider]
    else:
        base = list(c.get('global_route') or config.PROVIDERS)
        for name in config.PROVIDERS:
            if name not in base:
                base.append(name)
        candidates = sorted(base, key=lambda n: 0 if CAPABILITIES.get(n, {}).get('calendar_mode') == 'native' else 1)
    attempts = []
    raws = []
    for name in candidates:
        p = c['providers'][name]
        if not core.available(name, p):
            attempts.append({'provider': name, 'operation': 'calendar', 'status': 'skipped', 'error': '未启用或配置未完成'})
            continue
        if not CAPABILITIES.get(name, {}).get('calendar'):
            attempts.append({'provider': name, 'operation': 'calendar', 'status': 'unsupported', 'error': '未接入交易日历'})
            continue
        call = {'operation': 'calendar', 'scope': 'stock', 'start_date': start_date, 'end_date': end_date}
        outcome = (await _run_tasks([{'provider': name, 'call': call, 'timeout': p.get('timeout_seconds', 60)}], deadline, settings))[0]
        if outcome['status'] == 'success':
            result = outcome['result']
            dates = list(result.get('dates') or [])
            if not dates:
                attempts.append({'provider': name, 'operation': 'calendar', 'status': 'empty',
                                 'error': f'{name} 交易日历返回 0 个交易日'})
                continue
            attempts.append({'provider': name, 'operation': 'calendar', 'status': 'success'})
            raws.append({'provider': name, 'query': call, 'raw': result['raw']})
            return dates, attempts, raws, name
        err = outcome.get('error') or outcome.get('status') or '未知错误'
        attempts.append({'provider': name, 'operation': 'calendar', 'status': outcome['status'], 'error': f'{name}: {err}'})
    detail = '；'.join(f"{a.get('provider')}:{a.get('error') or a.get('status')}" for a in attempts if a.get('status') != 'skipped') or '无可用来源'
    raise ValueError(f'市场查询需要可用的交易日历（{detail}）')


def _symbol_expected_dates(calendar, listing):
    """Narrow the calendar to a security's list_date/delist_date when known."""
    if not listing:
        return list(calendar)
    start = listing.get('list_date')
    end = listing.get('delist_date')
    if not start and not end:
        return list(calendar)
    out = []
    for day in calendar:
        if start and day < start:
            continue
        if end and day > end:
            continue
        out.append(day)
    return out


def _never_returned_optional_fields(fields, rows):
    if not rows:
        return set()
    empty = set()
    for field in fields:
        if field in OPTIONAL_UNRETURNED_FIELDS and all(row.get(field) is None for row in rows):
            empty.add(field)
    return empty


def _filter_universe(data, start_date, end_date):
    selected = []
    unknown = []
    for row in data:
        if not row.get('list_date'):
            unknown.append(row['symbol'])
            continue
        if row['list_date'] <= end_date and (not row.get('delist_date') or row['delist_date'] >= start_date):
            selected.append(row['symbol'])
    return selected, unknown


def _align_daily_dates(start_date, end_date, dates):
    """Roll range starts forward and ends backward; a single date rolls back."""
    if start_date == end_date and start_date not in dates:
        previous = [day for day in dates if day <= start_date]
        following = [day for day in dates if day >= start_date]
        if previous:
            start_date = end_date = previous[-1]
        elif following:
            start_date = end_date = following[0]
        else:
            raise ValueError('附近没有可用交易日')
    else:
        start_date = next((day for day in dates if day >= start_date), None)
        end_date = next((day for day in reversed(dates) if day <= end_date), None)
    if not start_date or not end_date or start_date > end_date:
        raise ValueError('请求日期范围内没有可用交易日')
    return start_date, end_date, [day for day in dates if start_date <= day <= end_date]


async def _load_universe(request, c, deadline, settings):
    rows = {}
    provenance = {}
    conflicts = []
    attempts = []
    raws = []
    complete = False
    notes = []
    for name in _route(c, request.scope, request.provider):
        p = c['providers'][name]
        if not core.available(name, p):
            attempts.append({'provider': name, 'operation': 'universe', 'status': 'skipped', 'error': '未启用或配置未完成'})
            continue
        if not CAPABILITIES.get(name, {}).get('universe'):
            attempts.append({'provider': name, 'operation': 'universe', 'status': 'unsupported', 'error': '未接入证券目录'})
            continue
        call = {'operation': 'universe', 'scope': request.scope}
        outcome = (await _run_tasks([{'provider': name, 'call': call, 'timeout': p.get('timeout_seconds', 60)}], deadline, settings))[0]
        if outcome['status'] != 'success':
            attempts.append({'provider': name, 'operation': 'universe', 'status': outcome['status'], 'error': outcome.get('error')})
            continue
        result = outcome['result']
        raws.append({'provider': name, 'query': call, 'raw': result['raw']})
        row_count = len(result.get('data') or [])
        if row_count == 0:
            attempts.append({'provider': name, 'operation': 'universe', 'strategy': result.get('strategy'),
                             'status': 'empty', 'row_count': 0, 'error': f'{name} 证券目录返回 0 条'})
            if request.provider != 'auto':
                break
            continue
        attempts.append({'provider': name, 'operation': 'universe', 'strategy': result.get('strategy'),
                         'status': 'success' if result.get('complete') else 'partial', 'row_count': row_count})
        for item in result['data']:
            symbol = item['symbol']
            target = rows.setdefault(symbol, {'symbol': symbol, 'name': None, 'list_date': None, 'delist_date': None})
            sources = provenance.setdefault(symbol, {})
            for field in ('name', 'list_date', 'delist_date'):
                value = item.get(field)
                if value is None:
                    continue
                if target[field] is not None and target[field] != value:
                    conflicts.append({'symbol': symbol, 'field': field, 'values': [target[field], value], 'provider': name})
                elif target[field] is None:
                    target[field] = value
                    sources[field] = name
        conflicts.extend(result.get('conflicts', []))
        notes.extend(result.get('notes', []))
        complete = bool(result.get('universe_complete'))
        if complete or request.provider != 'auto':
            break
    if request.as_of_date:
        selected, unknown = _filter_universe(list(rows.values()), request.as_of_date, request.as_of_date)
        allowed = set(selected)
        rows = {symbol: row for symbol, row in rows.items() if symbol in allowed}
        provenance = {symbol: sources for symbol, sources in provenance.items() if symbol in allowed}
    else:
        unknown = [symbol for symbol, row in rows.items() if not row.get('list_date')]
    if conflicts:
        complete = False
    complete = complete and not conflicts and not unknown
    data = sorted(rows.values(), key=lambda row: row['symbol'])
    return {'data': data, 'field_sources': [provenance[row['symbol']] for row in data], 'attempts': attempts, 'raws': raws,
            'universe': {'requested_count': len(data), 'resolved_count': len(data), 'complete': complete,
                         'unknown': unknown, 'conflicts': conflicts},
            'complete': complete, 'fields': _query_fields(('name', 'list_date', 'delist_date')),
            'notes': list(dict.fromkeys(notes))}


async def query_market_universe(request):
    request = MarketUniverseRequest.model_validate(request.model_dump())
    c = config.load(); settings = _settings(c); start = time.monotonic()
    deadline = start + settings['max_elapsed_seconds']
    payload = await _load_universe(request, c, deadline, settings)
    if not payload['data'] and any(item['status'] in {'error', 'timeout'} for item in payload['attempts']):
        raise core.QueryFailure(payload['attempts'])
    payload['status'] = 'success' if payload['complete'] else ('empty' if not payload['data'] else 'partial')
    payload['coverage'] = {'status': 'complete' if payload['complete'] else 'not_verified', **payload['universe']}
    payload['elapsed_seconds'] = round(time.monotonic() - start, 2)
    return _store('universe', request, payload)


def _daily_tasks(name, request, symbols, trade_dates, p, settings, adjustment_anchor_date=None):
    capability = CAPABILITIES.get(name, {})
    if request.adjust != 'none' and not capability.get('adjusted'):
        return []
    base = {'operation': 'daily', 'scope': request.scope, 'start_date': request.start_date, 'end_date': request.end_date,
            'fields': request.fields, 'adjust': request.adjust, 'trade_dates': trade_dates,
            'full_market': request.symbols is None, 'adjustment_anchor_date': adjustment_anchor_date}
    timeout = p.get('timeout_seconds', 60)
    tasks = []
    native_full = (
        capability.get('native_full') and (name == 'tushare' or request.symbols is None)
        and not (name == 'tushare' and request.adjust == 'hfq')
        and request.scope != 'index'
    )
    if native_full:
        use_symbol_range = name == 'tushare' and tushare_prefers_symbol_range(symbols, trade_dates)
        # Adjusted series must share one anchor; few-symbol long windows must not
        # spawn one full-market worker per trade date (that hangs past MCP clients).
        if use_symbol_range or request.adjust != 'none':
            strategy = 'native_range' if use_symbol_range else 'native_full'
            range_timeout = timeout
            if use_symbol_range:
                range_timeout = max(timeout, min(90, int(settings.get('explicit_symbols_max_elapsed_seconds', 90))))
            tasks.append({'provider': name, 'call': {**base, 'symbols': symbols}, 'timeout': range_timeout,
                          'strategy': strategy, 'symbol_count': len(symbols)})
        else:
            calls = [
                {**base, 'start_date': day, 'end_date': day, 'trade_dates': [day],
                 'symbols': symbols if name == 'tushare' else None}
                for day in trade_dates]
            for call in calls:
                tasks.append({'provider': name, 'call': call, 'timeout': timeout, 'strategy': 'native_full',
                              'symbol_count': len(symbols)})
    elif capability.get('native_batch') and symbols:
        size = min(settings['batch_size'], capability.get('batch_limit', settings['batch_size']))
        for offset in range(0, len(symbols), size):
            batch = symbols[offset:offset + size]
            tasks.append({'provider': name, 'call': {**base, 'symbols': batch}, 'timeout': timeout,
                          'strategy': 'native_batch', 'batch_index': offset // size, 'symbol_count': len(batch)})
    elif capability.get('scalar') and symbols:
        for symbol in symbols:
            tasks.append({'provider': name, 'call': {**base, 'symbols': [symbol]}, 'timeout': timeout,
                          'strategy': 'scalar', 'symbol_count': 1})
    return tasks


def _merge_result(rows, provenance, result, provider, request, allowed_symbols):
    for item in result.get('data', []):
        symbol = normalize_symbol(item.get('symbol'))
        actual = item.get('date')
        if not symbol or symbol not in allowed_symbols or not actual or not request.start_date <= actual <= request.end_date:
            continue
        key = (symbol, actual)
        target = rows.setdefault(key, {'symbol': symbol, 'date': actual, **{field: None for field in request.fields}})
        sources = provenance.setdefault(key, {})
        for field in request.fields:
            value = item.get(field)
            if value is None:
                continue
            if request.adjust != 'none' and field in {'open', 'high', 'low', 'close', 'pre_close'} and target.get(field) is not None and sources.get(field) != provider:
                continue
            if target.get(field) is None:
                target[field] = value
                sources[field] = provider
        if item.get(CB_PLACEHOLDER_FLAG) and target.get('close') is None:
            target[CB_PLACEHOLDER_FLAG] = True
        elif target.get('close') is not None:
            target.pop(CB_PLACEHOLDER_FLAG, None)


def _sort_daily(rows, provenance, request):
    pairs = list(zip(rows, provenance))
    if not request.sort_by or request.sort_by == 'date':
        return sorted(pairs, key=lambda pair: (pair[0]['date'], pair[0]['symbol']))
    if request.sort_by == 'symbol':
        return sorted(pairs, key=lambda pair: (pair[0]['symbol'], pair[0]['date']))
    field = request.sort_by
    present = [pair for pair in pairs if pair[0].get(field) is not None]
    missing = [pair for pair in pairs if pair[0].get(field) is None]
    present.sort(key=lambda pair: (pair[0]['symbol'], pair[0]['date']))
    present.sort(key=lambda pair: pair[0][field], reverse=request.order == 'desc')
    return present + missing


async def _daily_data(request, c, deadline, settings, only_dates=None):
    requested_start, requested_end = request.start_date, request.end_date
    calendar_start = (date.fromisoformat(requested_start) - timedelta(days=31)).isoformat()
    calendar_end = (date.fromisoformat(requested_end) + timedelta(days=31)).isoformat()
    all_dates, calendar_attempts, calendar_raws, calendar_provider = await _calendar(
        calendar_start, calendar_end, request.provider, c, deadline, settings)
    actual_start, actual_end, calendar = _align_daily_dates(requested_start, requested_end, all_dates)
    notes = [f'交易日历来源：{calendar_provider}']
    if (actual_start, actual_end) != (requested_start, requested_end):
        notes.append(f'非交易日自动对齐：{requested_start}至{requested_end} → {actual_start}至{actual_end}（开始日顺延、结束日提前；单日优先提前）')
    request = request.model_copy(update={'start_date': actual_start, 'end_date': actual_end})
    attempts = list(calendar_attempts)
    raws = list(calendar_raws)
    adjustment_anchor_date = None
    tushare = c['providers'].get('tushare', {})
    if (request.scope in {'stock', 'etf'} and request.adjust == 'qfq'
            and 'tushare' in _route(c, request.scope, request.provider)
            and core.available('tushare', tushare)):
        today = date.today().isoformat()
        if request.end_date > today:
            raise ValueError('前复权需要截至当前的完整因子历史，end_date不能晚于今天')
        if today > request.end_date:
            anchor_calendar, anchor_attempts, anchor_raws, _ = await _calendar(
                request.end_date, today, request.provider, c, deadline, settings)
            attempts.extend(anchor_attempts)
            raws.extend(anchor_raws)
        else:
            anchor_calendar = calendar
        anchor_dates = [day for day in anchor_calendar if day <= today]
        if not anchor_dates:
            raise ValueError('缺少前复权锚点交易日')
        adjustment_anchor_date = anchor_dates[-1]
        notes.append(f'Tushare前复权锚点交易日：{adjustment_anchor_date}（与单券完整因子历史口径一致）')
    universe_info = {'requested_count': len(request.symbols or []), 'resolved_count': len(request.symbols or []),
                     'complete': request.symbols is not None, 'unknown': [], 'conflicts': []}
    symbols = request.symbols
    listing_by_symbol = {}
    if symbols is None:
        directory_provider = request.provider if CAPABILITIES.get(request.provider, {}).get('universe') else 'auto'
        directory = await _load_universe(MarketUniverseRequest(scope=request.scope, provider=directory_provider), c, deadline, settings)
        symbols, unknown = _filter_universe(directory['data'], request.start_date, request.end_date)
        listing_by_symbol = {row['symbol']: row for row in directory['data']}
        universe_info = {**directory['universe'], 'requested_count': len(symbols), 'resolved_count': len(symbols), 'unknown': unknown}
        attempts.extend(directory['attempts']); raws.extend(directory['raws']); notes.extend(directory['notes'])
        if not symbols:
            raise core.QueryFailure(attempts)
    elif request.scope == 'convertible_bond':
        directory_provider = request.provider if CAPABILITIES.get(request.provider, {}).get('universe') else 'auto'
        try:
            directory = await _load_universe(MarketUniverseRequest(scope=request.scope, provider=directory_provider), c, deadline, settings)
            listing_by_symbol = {row['symbol']: row for row in directory['data'] if row['symbol'] in set(symbols)}
            attempts.extend(directory['attempts']); raws.extend(directory['raws'])
        except Exception:
            listing_by_symbol = {}
    if only_dates is not None:
        selected_dates = set(only_dates)
        calendar = [day for day in calendar if day in selected_dates]
        if set(calendar) != selected_dates:
            raise ValueError('收益端点不在已解析的交易日历中')
    if len(symbols) > settings['max_symbols']:
        raise ValueError(f'证券数量超过market.max_symbols={settings["max_symbols"]}')
    if len(symbols) * max(1, len(calendar)) > settings['max_symbol_days']:
        raise ValueError(f'证券×交易日超过market.max_symbol_days={settings["max_symbol_days"]}')
    rows = {}
    provenance = {}
    allowed_symbols = set(symbols)
    task_outcomes = []
    for name in _route(c, request.scope, request.provider):
        p = c['providers'][name]
        if not core.available(name, p):
            attempts.append({'provider': name, 'operation': 'daily', 'status': 'skipped', 'error': '未启用或配置未完成'})
            continue
        tasks = _daily_tasks(name, request, symbols, calendar, p, settings, adjustment_anchor_date)
        if not tasks:
            attempts.append({'provider': name, 'operation': 'daily', 'status': 'unsupported', 'error': '无可用的市场取数策略'})
            continue
        outcomes = await _run_tasks(tasks, deadline, settings)
        task_outcomes.extend(outcomes)
        for outcome in outcomes:
            task = outcome['task']
            attempt = {'provider': name, 'operation': 'daily', 'strategy': task['strategy'], 'status': outcome['status'],
                       'batch_index': task['call'].get('batch_index'), 'symbol_count': task.get('symbol_count', 0)}
            if outcome['status'] == 'success':
                result = outcome['result']
                if result.get('truncated') or not result.get('complete', True):
                    attempt['status'] = 'partial'
                attempt['row_count'] = len(result.get('data', []))
                for key in ('missing_symbols', 'missing_fields', 'missing_dates', 'missing_dates_count',
                            'missing_dates_range', 'missing_dates_omitted', 'missing_dates_note', 'skipped_rows'):
                    if result.get(key):
                        attempt[key] = result[key]
                _merge_result(rows, provenance, result, name, request, allowed_symbols)
                raws.append({'provider': name, 'query': task['call'], 'raw': result.get('raw')})
                notes.extend(result.get('notes', []))
            else:
                attempt['error'] = outcome.get('error')
            attempts.append(attempt)
        missing_cells = any(row.get(field) is None for row in rows.values() for field in request.fields)
        failed = any(outcome['status'] in {'error', 'timeout', 'not_attempted'} or
                     (outcome['status'] == 'success' and not outcome['result'].get('complete', True)) for outcome in outcomes)
        native_success = any(
            outcome['status'] == 'success' and outcome['task']['strategy'] in {'native_full', 'native_range'}
            for outcome in outcomes)
        symbols_seen = {symbol for symbol, day in rows}
        if request.provider != 'auto' or (not missing_cells and not failed and (native_success or set(symbols) <= symbols_seen)):
            break
    if not rows and calendar and symbols:
        if task_outcomes and not any(outcome['status'] == 'success' for outcome in task_outcomes):
            raise core.QueryFailure(attempts)
        if not task_outcomes:
            raise core.QueryFailure(attempts)
    pairs = _sort_daily(list(rows.values()), list(provenance.values()), request)
    # Re-align provenance by identity after sorting; dict insertion order is not a sort key.
    pairs = sorted(pairs, key=lambda pair: (pair[0]['date'], pair[0]['symbol'])) if not request.sort_by else pairs
    data = [row for row, sources in pairs]
    data_sources = [sources for row, sources in pairs]
    per_symbol = {}
    never_returned = _never_returned_optional_fields(request.fields, list(rows.values()))
    expected_total = 0
    for symbol in symbols:
        expected_dates = set(_symbol_expected_dates(calendar, listing_by_symbol.get(symbol)))
        expected_total += len(expected_dates)
        actual_dates = {day for sym, day in rows if sym == symbol}
        symbol_rows = [row for (sym, day), row in rows.items() if sym == symbol]
        missing_fields = sorted({field for row in symbol_rows for field in request.fields if row.get(field) is None})
        status_missing = [field for field in missing_fields if field not in never_returned]
        errors = [outcome.get('error') for outcome in task_outcomes
                  if outcome['status'] in {'error', 'timeout'} and symbol in (outcome['task']['call'].get('symbols') or [])]
        not_attempted = any(outcome['status'] == 'not_attempted' and symbol in (outcome['task']['call'].get('symbols') or []) for outcome in task_outcomes)
        missing_dates = sorted(expected_dates - actual_dates)
        if not_attempted and not symbol_rows:
            status = 'not_attempted'
        elif errors and not symbol_rows:
            status = 'failed'
        elif not symbol_rows:
            status = 'missing'
        elif errors or missing_dates or status_missing or not_attempted:
            status = 'partial'
        else:
            status = 'success'
        dates_pack = pack_missing_dates(missing_dates)
        per_symbol[symbol] = {'status': status, 'expected_rows': len(expected_dates), 'returned_rows': len(symbol_rows),
                              'missing_fields': missing_fields, 'errors': list(dict.fromkeys(filter(None, errors))),
                              **dates_pack}
    failed_tasks = any(outcome['status'] != 'success' or not outcome['result'].get('complete', True) for outcome in task_outcomes)
    truncated = any(outcome['status'] == 'success' and outcome['result'].get('truncated') for outcome in task_outcomes)
    missing_cells = any(
        row.get(field) is None for row in rows.values()
        for field in request.fields if field not in never_returned)
    timed_out = any(outcome['status'] in {'timeout', 'not_attempted'} for outcome in task_outcomes)
    if timed_out:
        notes.append('部分请求因时限中止，已保留已成功的数据；complete=false，不能当作完整结果')
    complete = bool(universe_info['complete']) and not failed_tasks and not truncated and not missing_cells and all(
        item['status'] == 'success' for item in per_symbol.values()) and bool(data) and not timed_out
    actual_dates = sorted({row['date'] for row in data})
    coverage = {'status': 'complete' if complete else 'partial' if data else 'empty',
                'expected_rows': expected_total, 'returned_rows': len(data), 'returned_symbols': len({row['symbol'] for row in data}),
                'symbols': per_symbol, 'ranking_complete': False}
    return {'status': 'success' if complete else 'empty' if not data else 'partial', 'complete': complete,
            'scope': request.scope, 'universe': universe_info,
            'window': {'requested_start': requested_start, 'requested_end': requested_end,
                       'actual_start': actual_start, 'actual_end': actual_end,
                       'actual_trade_dates': actual_dates, 'calendar_trade_dates': calendar, 'baseline_date': None},
            'data': data, 'field_sources': data_sources, 'coverage': coverage, 'attempts': attempts, 'raws': raws,
            'fields': _query_fields(request.fields), 'notes': list(dict.fromkeys(notes))}


async def query_market_daily(request):
    request = MarketDailyRequest.model_validate(request.model_dump())
    c = config.load(); settings = _settings(c); start = time.monotonic()
    deadline = _query_deadline(start, settings, request.symbols)
    payload = await _daily_data(request, c, deadline, settings)
    payload['elapsed_seconds'] = round(time.monotonic() - start, 2)
    return _store('daily', request, payload, request.top_n)


async def _returns_window(request, c, deadline, settings):
    lookback = max(20, (request.trading_days or 1) * 4 + 10)
    start = request.start_date or (date.fromisoformat(request.end_date) - timedelta(days=lookback)).isoformat()
    if request.start_date:
        start = (date.fromisoformat(request.start_date) - timedelta(days=20)).isoformat()
    dates, attempts, raws, provider = await _calendar(start, request.end_date, request.provider, c, deadline, settings)
    through_end = [day for day in dates if day <= request.end_date]
    if not through_end:
        raise ValueError('结束日期之前没有可用交易日')
    actual_end = through_end[-1]
    if request.trading_days:
        if len(through_end) < request.trading_days + 1:
            raise ValueError('交易日历不足以构造请求窗口和基准日')
        selected = through_end[-(request.trading_days + 1):]
        baseline = selected[0]
        window = selected[1:]
    else:
        actual_start = next((day for day in through_end if day >= request.start_date), None)
        if not actual_start:
            raise ValueError('开始日期顺延之后晚于实际结束交易日')
        index = through_end.index(actual_start)
        if index == 0:
            raise ValueError('交易日历缺少窗口前一交易日基准')
        baseline = through_end[index - 1]
        window = through_end[index:]
    return baseline, window, attempts, raws, provider


async def query_market_returns(request):
    request = MarketReturnsRequest.model_validate(request.model_dump())
    c = config.load(); settings = _settings(c); start = time.monotonic()
    deadline = _query_deadline(start, settings, request.symbols)
    baseline, window, calendar_attempts, calendar_raws, calendar_provider = await _returns_window(request, c, deadline, settings)
    actual_end = window[-1]
    daily_request = MarketDailyRequest(scope=request.scope, symbols=request.symbols, provider=request.provider,
                                       start_date=baseline, end_date=actual_end, fields=['close'],
                                       adjust='qfq' if request.scope in {'stock', 'etf'} else 'none', sort_by='date')
    # A close-to-close return needs only its baseline and end, not every row
    # in between. The full trading window remains in response metadata.
    daily = await _daily_data(daily_request, c, deadline, settings, only_dates=[baseline, actual_end])
    required = [baseline, actual_end]
    by_symbol = {}
    for row, sources in zip(daily['data'], daily['field_sources']):
        by_symbol.setdefault(row['symbol'], {})[row['date']] = (row.get('close'), sources.get('close'))
    expected_symbols = request.symbols or sorted(by_symbol)
    if request.symbols is None:
        expected_symbols = [symbol for symbol, state in daily['coverage']['symbols'].items()
                            if daily['coverage']['symbols'][symbol]['status'] != 'not_attempted']
    output = []
    excluded = {}
    for symbol in expected_symbols:
        observations = by_symbol.get(symbol, {})
        missing = [day for day in required if day not in observations or observations[day][0] is None]
        if missing:
            excluded[symbol] = {'reason': 'missing_window_prices', 'dates': missing}
            continue
        providers = {observations[day][1] for day in required}
        if len(providers) != 1 or None in providers:
            excluded[symbol] = {'reason': 'mixed_or_unknown_provider', 'providers': sorted(str(value) for value in providers)}
            continue
        base = observations[baseline][0]; end = observations[actual_end][0]
        if not all(math.isfinite(value) and value > 0 for value in (base, end)):
            excluded[symbol] = {'reason': 'invalid_close'}
            continue
        provider = next(iter(providers))
        output.append({'symbol': symbol, 'date': actual_end,
                       'return_pct': 100 * (end / base - 1),
                       'return_method': 'close_to_close_qfq' if request.scope in {'stock', 'etf'} else 'close_to_close_none',
                       'window_start': window[0], 'window_end': window[-1], 'baseline_date': baseline,
                       'close_baseline': base, 'close_end': end, 'provider': provider})
    output.sort(key=lambda row: row['symbol'])
    output.sort(key=lambda row: row['return_pct'], reverse=request.order == 'desc')
    provenance = []
    for rank, row in enumerate(output, 1):
        row['rank'] = rank
        provenance.append({field: row['provider'] for field in ('return_pct', 'close_baseline', 'close_end', 'provider')})
    expected_set = set(expected_symbols)
    ranking_complete = bool(output) and expected_set == set(by_symbol) and not excluded and daily['universe']['complete'] and daily['complete']
    coverage = {**daily['coverage'], 'status': 'complete' if ranking_complete else 'partial' if output else 'empty',
                'ranking_complete': ranking_complete, 'eligible_symbols': len(output), 'excluded_symbols': excluded,
                'returned_rows': len(output), 'returned_symbols': len(output)}
    fields = ('return_pct', 'return_method', 'window_start', 'window_end', 'baseline_date', 'close_baseline', 'close_end', 'provider', 'rank')
    alignment_notes = []
    if request.start_date and window[0] != request.start_date:
        alignment_notes.append(f'非交易日开始日自动顺延：{request.start_date} → {window[0]}')
    if actual_end != request.end_date:
        alignment_notes.append(f'非交易日结束日自动提前：{request.end_date} → {actual_end}')
    payload = {'status': 'success' if ranking_complete else 'empty' if not output else 'partial', 'complete': ranking_complete,
               'scope': request.scope, 'universe': daily['universe'],
               'window': {'requested_start': request.start_date, 'requested_end': request.end_date,
                          'actual_start': window[0], 'actual_end': actual_end,
                          'actual_trade_dates': window, 'baseline_date': baseline, 'trading_days': len(window)},
               'data': output, 'field_sources': provenance, 'coverage': coverage,
               'attempts': calendar_attempts + daily['attempts'], 'raws': calendar_raws + daily['raws'],
               'fields': _query_fields(fields),
               'notes': list(dict.fromkeys(daily['notes'] + alignment_notes + [
                   '收益为同源收盘价价格收益；股票使用前复权，转债不复权，不含现金分红或利息再投资。',
                   f'收益窗口交易日历来源：{calendar_provider}；基准日为{baseline}。',
                   f'仅提取基准日{baseline}和结束日{actual_end}两次收盘价，不提取窗口中间行情。',
                   '缺基准日或结束日价格、跨来源序列的证券不进入排名，缺失不当作0。'])),
               'elapsed_seconds': round(time.monotonic() - start, 2)}
    return _store('returns', request, payload, request.top_n)
