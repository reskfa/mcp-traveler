"""Regressions for Choice flatten alignment, unit mix, batch isolation, calendar empty routing."""
from __future__ import annotations

import asyncio
import json

import pandas as pd
import pytest

from gateway import core, explorer, helpers, parsing
from gateway.parsing import number, parse_yuan, tables, unpivot_choice_sheet


def _choice_raw(sheets):
    return {'content': [{'type': 'text', 'text': json.dumps({'data': sheets})}]}


def test_parse_yuan_two_character_units():
    assert parse_yuan('7454.75万元') == pytest.approx(74_547_500)
    assert parse_yuan('2.44亿元') == pytest.approx(244_000_000)
    assert parse_yuan('7.15亿元') == pytest.approx(715_000_000)
    assert parse_yuan('5.24亿') == pytest.approx(524_000_000)
    assert parse_yuan('7937.00元') == pytest.approx(7937)
    assert number('1326万元') == pytest.approx(13_260_000)
    assert number('7.007亿元') == pytest.approx(700_700_000)
    # Footgun: a 万|亿-only fullmatch would reject 万元/亿元 as missing.
    import re
    broken = re.compile(r'^([-+]?\d+(?:\.\d+)?)\s*(万|亿)$')
    assert broken.fullmatch('1326万元') is None
    assert parse_yuan('1326万元') is not None


def test_unpivot_keeps_existing_single_symbol_date_sheet():
    sheet = {
        'columns': ['贵州茅台(600519.SH)', '2025-11-05(日)', '2025-11-04(日)', '2025-11-03(日)'],
        'items': [['收盘价', '1420.08元', '1429元', '1435元']],
    }
    rows = unpivot_choice_sheet(sheet)
    assert {r['date'] for r in rows} == {'2025-11-05', '2025-11-04', '2025-11-03'}
    day = next(r for r in rows if r['date'] == '2025-11-05')
    assert day['证券代码'] == '600519.SH' and day['收盘价'] == '1420.08元'
    assert day['row_kind'] == 'history'


def test_snapshot_sheet_aligns_by_column_header_not_sheet_identity():
    """Reproduce five_code_batch_example.csv: snapshot columns mis-tagged with first fund's code."""
    hist = {
        'sheetName': '沪深300ETF(510300.SH)的总市值、成交额等',
        'columns': ['沪深300ETF(510300.SH)', '2026-12-03(日)', '2026-12-02(日)'],
        'items': [
            ['总市值', '2298.35亿', '2310.60亿'],
            ['成交额', '24.56亿', '43.02亿'],
            ['小单净流入资金', '7454.75万元', '2045.43万元'],
        ],
    }
    snap1 = {
        'sheetName': '沪深300ETF(510300.SH)的总市值、成交额等',
        'columns': ['2026-12-03 16:11:00', '沪深300ETF(510300.SH)', '证券ETF(512880.SH)', '科创50ETF(588000.SH)'],
        'items': [
            ['总市值', '2263亿', '521.3亿', '1522亿'],
            ['成交额', '24.56亿', '7.722亿', '88.3亿'],
            ['小单净流入资金', '7455万元', '1910万元', '7.007亿元'],
        ],
    }
    snap2 = {
        'sheetName': '创业板ETF(159915.SZ)的总市值、成交额等',
        'columns': ['2026-12-03 16:11:00', '创业板ETF(159915.SZ)', '创业板50ETF(159949.SZ)'],
        'items': [
            ['总市值', '1325亿', '274亿'],
            ['成交额', '102.5亿', '18.15亿'],
            ['小单净流入资金', '-604.6万元', '1163万元'],
        ],
    }
    rows = [r for r, _ in tables(_choice_raw([hist, snap1, snap2]))]
    hist_rows = [r for r in rows if r.get('row_kind') == 'history']
    snap_rows = [r for r in rows if r.get('row_kind') == 'snapshot']
    assert {r['证券代码'] for r in hist_rows} == {'510300.SH'}
    by_code = {r['证券代码']: r for r in snap_rows}
    assert set(by_code) == {'510300.SH', '512880.SH', '588000.SH', '159915.SZ', '159949.SZ'}
    assert by_code['510300.SH']['总市值'] == '2263亿'
    assert by_code['512880.SH']['总市值'] == '521.3亿'
    assert by_code['588000.SH']['总市值'] == '1522亿'
    assert by_code['159915.SZ']['总市值'] == '1325亿'
    assert by_code['159949.SZ']['总市值'] == '274亿'
    assert all(r.get('snapshot_time') for r in snap_rows)


def test_wide_symbol_columns_keep_security_code():
    sheet = {
        'columns': ['日期', '沪深300ETF(510300.SH)', '创业板ETF(159915.SZ)'],
        'items': [
            ['小单净流入资金', '-11.91万元', '-7416.98万元'],
            ['成交额', '178.71万', '5.01亿'],
        ],
    }
    rows = unpivot_choice_sheet(sheet)
    assert [r['证券代码'] for r in rows] == ['510300.SH', '159915.SZ']
    assert '小单净流入资金' in rows[0]
    assert rows[0].get('row_kind') == 'snapshot'


def test_normalize_exploration_rows_units_and_new_listing():
    rows = [
        {'证券代码': '510300.SH', 'date': '2026-12-03', '总市值': '2298.35亿', '小单净流入资金': '7454.75万元', 'row_kind': 'history'},
        {'证券代码': '561860.SH', 'date': '2026-12-03', '总市值': '', '小单净流入资金': '120.5万元', 'row_kind': 'history'},
        {'证券代码': '561860.SH', 'date': '2026-12-02', '总市值': None, '小单净流入资金': '80万元', 'row_kind': 'history'},
    ]
    out, units, missing_mv = parsing.normalize_exploration_rows(rows)
    assert units['总市值'] == '元' and units['小单净流入资金'] == '元'
    hs = next(r for r in out if r['证券代码'] == '510300.SH')
    assert hs['总市值'] == pytest.approx(229_835_000_000)
    assert hs['小单净流入资金'] == pytest.approx(74_547_500)
    listed = [r for r in out if r['证券代码'] == '561860.SH']
    assert '561860.SH' in missing_mv
    assert all(r['market_cap_status'] == 'unpublished_or_unlisted' for r in listed)
    assert all('无总市值' in r['availability_note'] for r in listed)
    assert listed[0]['flow_status'] == 'available'


def test_explicit_batch_not_marked_truncated():
    req = explorer.ExploreFieldRequest(
        request='小单净流入', symbols=['510300.SH', '159915.SZ', '512880.SH', '588000.SH', '159949.SZ'],
        start_date='2026-11-27', end_date='2026-12-03',
    )
    desc = {'row_count': 30, 'unique_symbols': 5}
    truncated, warn = explorer._detect_market_truncation(req, desc, 'partial')
    assert truncated is False and warn is None
    market = explorer.ExploreFieldRequest(request='小单净流入', scope='etf', start_date='2026-11-27', end_date='2026-12-03')
    truncated, warn = explorer._detect_market_truncation(market, {'row_count': 400, 'unique_symbols': 200}, 'partial')
    assert truncated is True and warn


RECORDED_TEXT_ONLY_WI = (
    '指数代码8841431.WI（万得微盘股日频等权指数）日线行情：开盘价、收盘价、最高价、最低价、成交量、成交额、换手率'
)


def test_text_named_security_is_not_all_market_truncation():
    desc = {'row_count': 4, 'unique_symbols': 1}
    text_only = explorer.ExploreFieldRequest(
        request=RECORDED_TEXT_ONLY_WI, start_date='2026-12-15', end_date='2026-12-18',
        providers=['wind'],
    )
    assert text_only.symbol is None and text_only.symbols is None
    assert explorer._query_mode(text_only) == 'market'
    truncated, warn = explorer._detect_market_truncation(
        text_only, desc, 'not_verified', queried_symbols=['8841431.WI'])
    assert truncated is False and warn is None

    with_symbol = explorer.ExploreFieldRequest(
        request=RECORDED_TEXT_ONLY_WI, symbol='8841431.WI',
        start_date='2026-12-15', end_date='2026-12-18', providers=['wind'],
    )
    truncated, warn = explorer._detect_market_truncation(with_symbol, desc, 'not_verified')
    assert truncated is False and warn is None

    market = explorer.ExploreFieldRequest(
        request='A股日线行情：开盘价、收盘价、最高价、最低价、成交量、成交额、换手率',
        start_date='2026-12-15', end_date='2026-12-18',
    )
    truncated, warn = explorer._detect_market_truncation(market, desc, 'not_verified')
    assert truncated is True
    assert warn and '全市场请求仅返回 1 只证券（4 行）' in warn

    two = explorer.ExploreFieldRequest(
        request='万得微盘股指数8841431.WI与868008.WI的日线行情：开高低收',
        start_date='2026-12-15', end_date='2026-12-18',
    )
    truncated, warn = explorer._detect_market_truncation(
        two, {'row_count': 8, 'unique_symbols': 2}, 'not_verified',
        queried_symbols=['8841431.WI', '868008.WI'])
    assert truncated is False and warn is None
    dump = explorer.ExploreFieldRequest(
        request='含 600519.SH 的市场截面收盘价', start_date='2026-12-15', end_date='2026-12-18',
    )
    truncated, warn = explorer._detect_market_truncation(
        dump, {'row_count': 50, 'unique_symbols': 50}, 'not_verified')
    assert truncated is True and warn and '全市场请求' in warn


def test_choice_batch_isolates_invalid_symbol(monkeypatch, tmp_path):
    from gateway import config
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    config.write_json(tmp_path / 'config.json', {
        'global_route': ['choice'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'panel_route': ['choice']},
    })
    monkeypatch.setattr(core, 'available', lambda *a, **k: True)
    monkeypatch.setattr(core, 'record', lambda *a, **k: None)

    async def fake_invoke(name, query, timeout):
        args = query['generic_call']['arguments']
        text = args.get('query') or args.get('question') or ''
        if '158001' in text:
            return {'content': [{'type': 'text', 'text': json.dumps({'data': []})}]}
        codes = [s for s in ('513050.SH', '510300.SH') if s in text]
        sheets = [{
            'columns': [f'基金({c})', '2026-12-03(日)'],
            'items': [['小单净流入资金', '1万元'], ['总市值', '10亿']],
        } for c in codes]
        return {'content': [{'type': 'text', 'text': json.dumps({'data': sheets})}]}

    async def fake_ensure(provider):
        return ([{
            'name': 'mx_fund_finance_data',
            'description': '基金数据浏览器 ETF',
            'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
        }], None)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)

    req = explorer.ExploreFieldRequest(
        request='小单净流入资金、总市值',
        symbols=['158001.SZ', '513050.SH'],
        start_date='2026-12-03', end_date='2026-12-03',
        providers=['choice'], scope='etf',
    )
    res = asyncio.run(explorer.explore_field(req))
    choice = res['results'][0]
    assert choice['status'] == 'ok'
    assert choice['missing_symbols'] == ['158001.SZ']
    codes = {r.get('证券代码') for r in choice['preview']}
    assert '513050.SH' in codes
    assert '158001.SZ' not in codes


def test_trade_calendar_empty_tushare_keeps_routing(monkeypatch, tmp_path):
    from gateway import config
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text(json.dumps({
        'global_route': ['tushare', 'akshare', 'wind'],
        'routes': {},
        'providers': {n: {'enabled': True, 'timeout_seconds': 10} for n in config.PROVIDERS},
        'market': {'min_request_interval_seconds': 0, 'max_concurrency': 4,
                   'per_provider_concurrency': 2, 'max_elapsed_seconds': 30},
    }))
    monkeypatch.setattr(core, 'available', lambda name, p: name in {'tushare', 'wind'})
    monkeypatch.setattr(core, 'record', lambda *a, **k: None)

    async def fake_invoke(name, query, timeout):
        if query['market_call']['operation'] != 'calendar':
            raise AssertionError(query)
        if name == 'tushare':
            return {'dates': [], 'data': [], 'raw': [], 'complete': True, 'calendar_mode': 'native',
                    'strategy': 'native_full', 'upstream': 'Tushare trade_cal (SSE)', 'notes': []}
        if name == 'wind':
            return {'dates': ['2026-12-02', '2026-12-03'], 'data': [
                {'date': '2026-12-02', 'exchange': 'SSE', 'is_open': True, 'pretrade_date': None},
                {'date': '2026-12-03', 'exchange': 'SSE', 'is_open': True, 'pretrade_date': None},
            ], 'raw': [], 'complete': True, 'calendar_mode': 'index_derived', 'strategy': 'native_full',
                'upstream': 'Wind 000001.SH', 'notes': []}
        raise AssertionError(name)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    out = asyncio.run(helpers.query_trade_calendar(helpers.TradeCalendarRequest(
        start_date='2026-12-01', end_date='2026-12-03', provider='auto',
    )))
    assert out['provider'] == 'wind'
    assert out['dates'] == ['2026-12-02', '2026-12-03']
    assert out['status'] == 'success'
    tushare_attempt = next(a for a in out['attempts'] if a['provider'] == 'tushare')
    assert tushare_attempt['status'] == 'empty'


def test_akshare_calendar_uses_renamed_function():
    from gateway import market_provider as mp

    class FakeAk:
        def calendar_trade_date_hist_sina(self):
            return pd.DataFrame({'trade_date': ['2026-12-02', '2026-12-03']})

    cal = mp._akshare_calendar(FakeAk(), {'start_date': '2026-12-01', 'end_date': '2026-12-03', 'exchange': 'SSE'})
    assert cal['dates'] == ['2026-12-02', '2026-12-03']
    assert 'calendar_trade_date_hist_sina' in cal['upstream']


def test_akshare_calendar_error_names_provider():
    from gateway import market_provider as mp

    class Boom:
        pass

    with pytest.raises(RuntimeError, match='AKShare'):
        mp._akshare_calendar(Boom(), {'start_date': '2026-12-01', 'end_date': '2026-12-03', 'exchange': 'SSE'})


def test_query_failure_includes_provider_error():
    exc = core.QueryFailure([
        {'provider': 'akshare', 'status': 'error', 'error': 'AttributeError: tool_trade_date_hist_sina'},
    ])
    assert 'akshare' in str(exc)
    assert 'tool_trade_date_hist_sina' in str(exc)


def test_request_300_char_limit_documented():
    schema = explorer.ExploreFieldRequest.model_json_schema()['properties']['request']
    assert schema.get('maxLength') == 300
    with pytest.raises(Exception):
        explorer.ExploreFieldRequest(request='x' * 301, symbol='510300.SH')


def test_market_calendar_skips_empty_tushare(monkeypatch, tmp_path):
    from gateway import config, market as m
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text(json.dumps({
        'global_route': ['tushare', 'akshare', 'wind'],
        'routes': {},
        'providers': {n: {'enabled': True, 'timeout_seconds': 10} for n in config.PROVIDERS},
        'market': {'min_request_interval_seconds': 0, 'max_concurrency': 4,
                   'per_provider_concurrency': 2, 'max_elapsed_seconds': 30},
    }))
    monkeypatch.setattr(core, 'available', lambda name, p: name in {'tushare', 'wind'})

    async def fake_invoke(name, query, timeout):
        if query['market_call']['operation'] != 'calendar':
            raise AssertionError(query)
        if name == 'tushare':
            return {'dates': [], 'data': [], 'raw': [], 'complete': True, 'calendar_mode': 'native',
                    'strategy': 'native_full', 'upstream': 'Tushare trade_cal (SSE)', 'notes': []}
        if name == 'wind':
            return {'dates': ['2026-12-02', '2026-12-03'], 'data': [], 'raw': [], 'complete': True,
                    'calendar_mode': 'index_derived', 'strategy': 'index_derived', 'upstream': 'Wind'}
        raise AssertionError(name)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    c = config.load()
    dates, attempts, _, provider = asyncio.run(
        m._calendar('2026-12-01', '2026-12-03', 'auto', c, 1e12, m._settings(c))
    )
    assert provider == 'wind'
    assert dates == ['2026-12-02', '2026-12-03']
    assert any(a['provider'] == 'tushare' and a['status'] == 'empty' for a in attempts)


def test_auto_calendar_continues_after_tushare_init_error(monkeypatch, tmp_path):
    from gateway import config, market as m
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text(json.dumps({
        'global_route': ['tushare', 'akshare', 'wind'],
        'routes': {},
        'providers': {n: {'enabled': True, 'timeout_seconds': 10} for n in config.PROVIDERS},
        'market': {'min_request_interval_seconds': 0, 'max_concurrency': 4,
                   'per_provider_concurrency': 2, 'max_elapsed_seconds': 30},
    }))
    monkeypatch.setattr(core, 'available', lambda name, p: name in {'tushare', 'akshare'})

    async def fake_invoke(name, query, timeout):
        if query['market_call']['operation'] != 'calendar':
            raise AssertionError(query)
        if name == 'tushare':
            raise RuntimeError('Exception: api init error.')
        if name == 'akshare':
            return {'dates': ['2026-12-02', '2026-12-03'], 'data': [], 'raw': [], 'complete': True,
                    'calendar_mode': 'native', 'strategy': 'native_full', 'upstream': 'AKShare'}
        raise AssertionError(name)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    c = config.load()
    dates, attempts, _, provider = asyncio.run(
        m._calendar('2026-12-01', '2026-12-03', 'auto', c, 1e12, m._settings(c))
    )
    assert provider == 'akshare'
    assert dates == ['2026-12-02', '2026-12-03']
    tushare_attempt = next(a for a in attempts if a['provider'] == 'tushare')
    assert tushare_attempt['status'] == 'error'
    assert 'api init error' in (tushare_attempt.get('error') or '')


def test_normalize_exploration_rows_does_not_corrupt_unitless_strings_or_codes():
    rows = [
        {
            '序号': '1',
            '基金代码': '000001',
            '证券代码': '510300.SH',
            '交易日期': '20261203',
            'PE_TTM': '25.3',
            '收盘价': '1.520',
            '成交额': '7454.75万元',
        },
        {
            '序号': '2',
            '基金代码': '000002',
            '证券代码': '159915.SZ',
            '交易日期': '20261203',
            'PE_TTM': '18.7',
            '收盘价': '2.100',
            '成交额': '0',
        },
    ]
    out, units, _ = parsing.normalize_exploration_rows(rows)
    assert out[0]['基金代码'] == '000001'
    assert out[0]['序号'] == '1'
    assert out[0]['交易日期'] == '20261203'
    assert out[0]['PE_TTM'] == '25.3'
    assert out[0]['收盘价'] == '1.520'
    assert out[0]['成交额'] == pytest.approx(74_547_500)
    assert out[1]['成交额'] == pytest.approx(0.0)
    assert units == {'成交额': '元'}


def test_symbol_columns_with_date_rows_and_time_header_is_history():
    sheet = {
        'columns': ['时间', '沪深300ETF(510300.SH)', '创业板ETF(159915.SZ)'],
        'items': [
            ['2026-12-03', '100万元', '200万元'],
            ['2026-12-02', '101万元', '201万元'],
        ],
    }
    rows = unpivot_choice_sheet(sheet)
    assert len(rows) == 4
    assert all(r['row_kind'] == 'history' for r in rows)
    assert all('snapshot_time' not in r for r in rows)
    assert {r['date'] for r in rows} == {'2026-12-02', '2026-12-03'}


def test_choice_batch_keeps_partial_rows_when_one_chunk_raises(monkeypatch, tmp_path):
    from gateway import config
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    config.write_json(tmp_path / 'config.json', {
        'global_route': ['choice'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'panel_route': ['choice']},
    })
    monkeypatch.setattr(core, 'available', lambda *a, **k: True)
    monkeypatch.setattr(core, 'record', lambda *a, **k: None)

    async def fake_invoke(name, query, timeout):
        text = query['generic_call']['arguments'].get('query') or ''
        if '158001' in text:
            raise TimeoutError('chunk timeout')
        sheets = [{
            'columns': ['基金(513050.SH)', '2026-12-03(日)'],
            'items': [['小单净流入资金', '1万元'], ['总市值', '10亿']],
        }]
        return {'content': [{'type': 'text', 'text': json.dumps({'data': sheets})}]}

    async def fake_ensure(provider):
        return ([{
            'name': 'mx_fund_finance_data',
            'description': '基金数据浏览器 ETF',
            'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
        }], None)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)

    req = explorer.ExploreFieldRequest(
        request='小单净流入资金、总市值',
        symbols=['158001.SZ', '513050.SH'],
        start_date='2026-12-03', end_date='2026-12-03',
        providers=['choice'], scope='etf',
    )
    res = asyncio.run(explorer.explore_field(req))
    choice = res['results'][0]
    assert choice['status'] == 'ok'
    assert choice['missing_symbols'] == ['158001.SZ']
    assert 'text_preview' not in choice
    assert any(r.get('证券代码') == '513050.SH' for r in choice['preview'])

