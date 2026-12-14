"""Regressions: exchange indexes, index_weight, daily override symbols, Choice wide tables."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, timedelta

import pytest

from gateway import config, core, explorer, sdk_catalog
from gateway.app import app
from gateway.coverage import coverage
from gateway.parsing import explode_wide_symbol_columns, tables, unpivot_choice_sheet


@pytest.fixture
def home(tmp_path, monkeypatch):
    @asynccontextmanager
    async def http_lifespan(app):
        yield
    monkeypatch.setattr(app.router, 'lifespan_context', http_lifespan)
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(core, 'available', lambda *args: True)
    monkeypatch.setattr(core, 'record', lambda *args: None)
    settings = {
        'global_route': ['tushare', 'choice'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'panel_route': ['tushare', 'choice']},
    }
    config.write_json(tmp_path / 'config.json', settings)
    (tmp_path / '.env').write_text('')
    return tmp_path


def test_index_weight_maps_symbol_to_index_code_not_ts_code():
    entry = sdk_catalog.tushare_override_entry('index_weight')
    assert 'index_code' in entry['params']
    kw = sdk_catalog.build_tushare_params(
        entry,
        {'symbol': '000688.SH', 'start_date': '2026-12-01', 'end_date': '2026-12-11'},
    )
    assert kw['index_code'] == '000688.SH'
    assert 'ts_code' not in kw

    stale = {'api_name': 'index_weight', 'params': ['ts_code', 'trade_date', 'start_date', 'end_date'], 'fields': []}
    kw_stale = sdk_catalog.build_tushare_params(
        stale,
        {'symbol': '000688.SH', 'start_date': '2026-12-01', 'end_date': '2026-12-11'},
    )
    assert kw_stale['index_code'] == '000688.SH'
    assert 'ts_code' not in kw_stale

    daily = sdk_catalog.build_tushare_params(
        {'api_name': 'daily', 'params': ['ts_code', 'trade_date', 'start_date', 'end_date'],
         'fields': ['ts_code', 'trade_date', 'close']},
        {'symbol': '688256.SH', 'start_date': '2026-12-01', 'end_date': '2026-12-11'},
    )
    assert daily['ts_code'] == '688256.SH'
    assert 'index_code' not in daily


def test_daily_override_joins_symbols_into_ts_code():
    entry = {'api_name': 'daily', 'params': ['ts_code', 'trade_date', 'start_date', 'end_date'],
             'fields': ['ts_code', 'trade_date', 'close']}
    symbols = ['688256.SH', '688981.SH', '688012.SH', '300750.SZ', '300308.SZ']
    kw = sdk_catalog.build_tushare_params(entry, {
        'symbols': symbols, 'start_date': '2026-12-01', 'end_date': '2026-12-11',
    })
    assert kw['ts_code'] == ','.join(symbols)
    assert kw['start_date'] == '20261201' and kw['end_date'] == '20261211'


def test_explore_daily_override_fetches_per_symbol_when_unfiltered(home, monkeypatch):
    calls = []

    async def fake_invoke(name, query, timeout):
        kw = query['sdk_probe']['kwargs']
        calls.append(dict(kw))
        ts_code = kw.get('ts_code') or ''
        if ',' not in ts_code and ts_code:
            start = date.fromisoformat('2026-12-01')
            rows = [
                {'ts_code': ts_code, 'trade_date': (start + timedelta(days=i)).strftime('%Y%m%d'), 'close': 10 + i}
                for i in range(11)
            ]
            return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': len(rows)}
        rows = []
        for i in range(6000):
            rows.append({
                'ts_code': f'{i % 5579:06d}.SZ',
                'trade_date': '20261210' if i < 3000 else '20261211',
                'close': 1.0,
            })
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': len(rows)}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    symbols = ['688256.SH', '688981.SH', '688012.SH', '300750.SZ', '300308.SZ']
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbols=symbols,
        start_date='2026-12-01', end_date='2026-12-11',
        providers=['tushare'], tool_overrides={'tushare': 'daily'},
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'ok'
    assert r0['sdk_kwargs']['ts_code'] == ','.join(symbols)
    assert r0['sdk_kwargs']['start_date'] == '20261201'
    assert r0['sdk_kwargs']['end_date'] == '20261211'
    csv_text = open(r0['csv_path'], encoding='utf-8-sig').read()
    for sym in symbols:
        assert sym in csv_text
    assert r0['row_count'] == 5 * 11
    assert r0.get('truncated') is not True
    assert any(c.get('ts_code') in symbols for c in calls)


def test_explore_daily_override_marks_truncated_all_market_dump(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        rows = [
            {'ts_code': f'{i:06d}.SZ', 'trade_date': '20261211', 'close': 1.0}
            for i in range(6000)
        ]
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': 6000}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbols=['688256.SH', '300750.SZ'],
        start_date='2026-12-01', end_date='2026-12-11',
        providers=['tushare'], tool_overrides={'tushare': 'daily'},
    )))
    r0 = res['results'][0]
    assert r0['status'] != 'ok'
    assert r0.get('truncated') is True
    assert '上限' in (r0.get('note') or r0.get('truncation_warning') or '')


def _choice_wide_raw(symbols, dates, prices):
    columns = ['时间'] + [f'名称({s})' for s in symbols]
    items = [[day] + [str(prices[s]) for s in symbols] for day in dates]
    return {'content': [{'type': 'text', 'text': json.dumps({'data': [{
        'columns': columns,
        'items': items,
    }]})}]}


def test_choice_wide_table_unpivot_and_close_coverage():
    symbols = ['688981.SH', '688012.SH', '688041.SH']
    raw = _choice_wide_raw(symbols, ['2024-01-02', '2024-01-03'], {'688981.SH': 50.1, '688012.SH': 20.3, '688041.SH': 100.5})
    rows = [r for r, _ in tables(raw)]
    got = {r['证券代码'] for r in rows}
    assert got == set(symbols)
    assert explorer._missing_symbols(symbols, rows) == []
    q = {'start_date': '2024-01-01', 'end_date': '2024-01-03', 'fields': ['close'], 'frequency': 'daily',
         'dataset': 'daily_prices'}
    cov = coverage(raw, rows, query=q)
    assert 'close' not in (cov.get('empty_requested_fields') or [])


def test_choice_wide_dict_rows_explode_and_missing_symbols():
    rows = [{
        '时间': '2024-01-02',
        '证券代码': '688981.SH',
        '收盘价': '50.1',
        '中微公司(688012.SH)': '20.3',
        '海光信息(688041.SH)': '100.5',
    }]
    exploded = explode_wide_symbol_columns(rows)
    assert {r['证券代码'] for r in exploded} == {'688981.SH', '688012.SH', '688041.SH'}
    assert explorer._missing_symbols(['688981.SH', '688012.SH', '688041.SH'], exploded) == []
    leftover = explorer._missing_symbols(['688981.SH', '688012.SH', '688041.SH', '688256.SH'], exploded)
    assert leftover == ['688256.SH']
    cov = coverage({}, exploded, query={
        'start_date': '2024-01-01', 'end_date': '2024-01-02', 'fields': ['close'], 'frequency': 'daily',
    })
    assert 'close' not in (cov.get('empty_requested_fields') or [])


def test_choice_wide_cache_does_not_leak_other_symbols(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    req = explorer.ExploreFieldRequest(
        request='日线收盘价', symbols=['688981.SH', '688012.SH', '688041.SH'],
        start_date='2024-01-01', end_date='2024-01-03',
    )
    wide = [{
        'date': '2024-01-02',
        '证券代码': '688981.SH',
        '收盘价': '50.1',
        '中微公司(688012.SH)': '20.3',
        '海光信息(688041.SH)': '100.5',
        'row_kind': 'history',
    }]
    explorer._save_choice_cache('mx_ashare_finance_data', req, wide, {})
    cached = explorer._load_choice_cache('mx_ashare_finance_data', req)
    assert set(cached['by_symbol']) >= {'688981.SH', '688012.SH', '688041.SH'}
    only = [explorer._project_row_to_symbol(dict(r), '688981.SH') for r in cached['by_symbol']['688981.SH']]
    blob = json.dumps(only, ensure_ascii=False)
    assert '688012.SH' not in blob and '688041.SH' not in blob
    assert '688981.SH' in blob


def test_choice_explore_wide_metadata_and_single_cache(home, monkeypatch):

    batch = ['688981.SH', '688012.SH', '688041.SH']

    async def fake_invoke(name, query, timeout):
        text = query['generic_call']['arguments'].get('query') or ''
        present = [s for s in batch if s in text]
        if not present:
            present = batch
        return _choice_wide_raw(present, ['2024-01-02', '2024-01-03'], {s: 10.0 for s in present})

    async def fake_ensure(provider):
        return ([{
            'name': 'mx_ashare_finance_data',
            'description': 'A股数据浏览器',
            'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
        }], None)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)

    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbols=batch,
        start_date='2024-01-01', end_date='2024-01-03',
        providers=['choice'],
    )))
    choice = res['results'][0]
    assert choice['status'] == 'ok'
    assert 'text_preview' not in choice
    assert choice['coverage']['returned_symbols'] == 3
    assert choice['coverage']['missing_symbols'] == []
    assert 'close' not in (choice['coverage'].get('empty_requested_fields') or [])
    csv_text = open(choice['csv_path'], encoding='utf-8-sig').read()
    for s in batch:
        assert s in csv_text

    single = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbol='688981.SH',
        start_date='2024-01-01', end_date='2024-01-03',
        providers=['choice'],
    )))
    s0 = single['results'][0]
    assert s0['coverage'].get('cache_hits') == 1
    single_csv = open(s0['csv_path'], encoding='utf-8-sig').read()
    assert '688981.SH' in single_csv
    assert '688012.SH' not in single_csv
    assert '688041.SH' not in single_csv


def test_choice_chunk_isolates_missing_wide_columns(home, monkeypatch):
    monkeypatch.setattr(explorer, 'CHOICE_MAX_WIDE_SYMBOL_COLUMNS', 2)
    monkeypatch.setattr(explorer, 'CHOICE_MAX_CHUNK_SYMBOLS', 2)

    requested = [f'688{i:03d}.SH' for i in range(20, 24)]
    calls = []

    async def fake_invoke(name, query, timeout):
        text = query['generic_call']['arguments'].get('query') or ''
        present = [s for s in requested if s in text]
        calls.append(present)
        # Upstream silently keeps only the first name as a column.
        keep = present[:1] if present else []
        if not keep:
            return {'content': [{'type': 'text', 'text': json.dumps({'data': []})}]}
        return _choice_wide_raw(keep, ['2024-01-02'], {keep[0]: 1.0})

    async def fake_ensure(provider):
        return ([{
            'name': 'mx_ashare_finance_data',
            'description': 'A股数据浏览器',
            'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
        }], None)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)

    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbols=requested,
        start_date='2024-01-01', end_date='2024-01-03',
        providers=['choice'],
    )))
    choice = res['results'][0]
    csv_text = open(choice['csv_path'], encoding='utf-8-sig').read() if choice.get('csv_path') else ''
    for s in requested:
        assert s in csv_text
    assert choice['coverage']['missing_symbols'] == []
    assert len(calls) > 2


def test_unpivot_time_header_is_history_not_snapshot():
    sheet = {
        'columns': ['时间', '中芯国际(688981.SH)', '中微公司(688012.SH)'],
        'items': [
            ['2024-01-02', '50.1', '20.3'],
            ['2024-01-03', '51.0', '21.0'],
        ],
    }
    rows = unpivot_choice_sheet(sheet)
    assert {r['证券代码'] for r in rows} == {'688981.SH', '688012.SH'}
    assert all(r.get('row_kind') == 'history' for r in rows)
    assert all('snapshot_time' not in r for r in rows)
