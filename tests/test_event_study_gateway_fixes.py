"""Saved-result-shaped regressions from the convertible-bond event study on 97c3f4d.

No live Wind / Tushare high-quota calls. Fixtures replay the recorded shapes:
2000-row all-market cb_daily cap, 20-bond complete batch, Choice mismatch
announcements, close=0 placeholders, and listing-window expected_rows.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, timedelta

import pandas as pd
import pytest

from gateway import config, core, dictionary, explorer, info
from gateway import market as m
from gateway import market_provider as mp
from gateway.coverage import coverage
from gateway.parsing import explode_wide_symbol_columns
from tests.test_market import install_market_fake, result


@pytest.fixture
def home(tmp_path, monkeypatch):
    @asynccontextmanager
    async def http_lifespan(app):
        yield

    from gateway.app import app
    monkeypatch.setattr(app.router, 'lifespan_context', http_lifespan)
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(core, 'available', lambda *args: True)
    monkeypatch.setattr(core, 'record', lambda *args: None)
    settings = {
        'global_route': ['tushare', 'choice', 'akshare', 'wind', 'ifind', 'tdx'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {
            'min_request_interval_seconds': 0, 'max_concurrency': 4,
            'per_provider_concurrency': 2, 'max_elapsed_seconds': 30,
            'panel_route': ['tushare', 'choice', 'ifind', 'tdx', 'wind', 'akshare'],
        },
    }
    config.write_json(tmp_path / 'config.json', settings)
    (tmp_path / '.env').write_text('TUSHARE_TOKEN="tushare-test"\n')
    schemas_dir = tmp_path / 'local/schemas'
    schemas_dir.mkdir(parents=True, exist_ok=True)
    for prov, tool_name, param_key in [
        ('wind', 'get_stock_fundamentals', 'question'),
        ('ifind', 'get_security_indicators', 'query'),
        ('tdx', 'tdx_indicator_select', 'query'),
        ('choice', 'mx_ashare_finance_data', 'query'),
    ]:
        config.write_json(schemas_dir / f'{prov}.json', {
            'tools': [{
                'name': tool_name,
                'description': 'A股行情与指标查询',
                'annotations': {'readOnlyHint': True},
                'inputSchema': {'type': 'object', 'properties': {param_key: {'type': 'string'}}, 'required': [param_key]},
            }]
        })
    dictionary.reload_dictionary(force=True)
    return tmp_path


def _choice_notice_payload(items):
    columns = ['标题', '摘要', '发布时间', '来源', '跳转链接', '代码', '信息类型']
    return {
        'content': [{'type': 'text', 'text': json.dumps({'data': [{'columns': columns, 'items': items}]}, ensure_ascii=False)}],
        'isError': False,
    }


def test_market_daily_cb_valuation_fields_map_from_tushare():
    class SDK:
        def cb_daily(self, **kwargs):
            assert 'cb_value' in kwargs['fields']
            assert 'ytm' not in kwargs['fields']
            return pd.DataFrame([{
                'ts_code': '113052.SH', 'trade_date': '20251105',
                'close': 124.15, 'pct_chg': 1.2, 'vol': 10, 'amount': 2,
                'cb_value': 85.2, 'cb_over_rate': 25.3,
                'bond_value': 70.1, 'bond_over_rate': 14.2,
            }])

    call = {
        'scope': 'convertible_bond', 'start_date': '2025-11-05', 'end_date': '2025-11-05',
        'trade_dates': ['2025-11-05'], 'symbols': ['113052.SH'],
                'fields': ['close', 'amount', 'conversion_value', 'conversion_premium', 'bond_floor', 'bond_floor_premium'],
        'adjust': 'none',
    }
    response = mp._tushare_daily(SDK(), 'convertible_bond', call)
    row = response['data'][0]
    assert row['conversion_value'] == 85.2
    assert row['conversion_premium'] == 25.3
    assert row['bond_floor'] == 70.1
    assert row['bond_floor_premium'] == 14.2
    assert row['close'] == 124.15
    assert row['amount'] == 20000  # market daily still converts 万元 → 元


def test_cb_day_cache_misses_when_valuation_columns_needed(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    day = '2021-01-04'
    cache_dir = tmp_path / 'local/cache/tushare_daily'
    cache_dir.mkdir(parents=True)
    old_row = {
        'ts_code': '113052.SH', 'trade_date': '20210104',
        'open': 110, 'high': 111, 'low': 109, 'close': 110.5,
        'pre_close': 110, 'pct_chg': 0.45, 'vol': 10, 'amount': 2,
    }
    cache_path = cache_dir / f'convertible_bond_daily_{day}.json'
    cache_path.write_text(json.dumps([old_row]), encoding='utf-8')
    calls = []

    class SDK:
        _enable_daily_cache = True

        def cb_daily(self, **kwargs):
            calls.append(kwargs)
            assert 'cb_value' in kwargs['fields']
            return pd.DataFrame([{
                **old_row,
                'cb_value': 85.2, 'cb_over_rate': 25.3,
                'bond_value': 70.1, 'bond_over_rate': 14.2,
            }])

    close_call = {
        'scope': 'convertible_bond', 'start_date': day, 'end_date': day,
        'trade_dates': [day], 'symbols': ['113052.SH'],
        'fields': ['close'], 'adjust': 'none',
    }
    close_res = mp._tushare_daily(SDK(), 'convertible_bond', close_call)
    assert close_res['data'][0]['close'] == 110.5
    assert calls == []
    assert 'cb_value' not in json.loads(cache_path.read_text(encoding='utf-8'))[0]

    val_call = {**close_call, 'fields': ['close', 'conversion_value']}
    val_res = mp._tushare_daily(SDK(), 'convertible_bond', val_call)
    assert val_res['data'][0]['conversion_value'] == 85.2
    assert val_res['data'][0]['close'] == 110.5
    assert len(calls) == 1
    assert json.loads(cache_path.read_text(encoding='utf-8'))[0]['cb_value'] == 85.2


def test_tushare_daily_cache_uses_shanghai_date_not_local_today(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(mp, 'cn_today_iso', lambda: '2026-12-22')

    class LocalDate(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 21)

    monkeypatch.setattr(mp, 'date', LocalDate)

    calls = []

    class SDK:
        _enable_daily_cache = True

        def daily(self, **kwargs):
            calls.append(kwargs)
            return pd.DataFrame([{
                'ts_code': '600519.SH', 'trade_date': kwargs['trade_date'],
                'open': 1400, 'high': 1410, 'low': 1390, 'close': 1405,
                'pre_close': 1400, 'pct_chg': 0.36, 'vol': 10, 'amount': 2,
            }])

    past = {
        'scope': 'stock', 'start_date': '2026-12-21', 'end_date': '2026-12-21',
        'trade_dates': ['2026-12-21'], 'symbols': ['600519.SH'],
        'fields': ['close'], 'adjust': 'none',
    }
    first = mp._tushare_daily(SDK(), 'stock', past)
    assert first['data'][0]['close'] == 1405
    cache_path = tmp_path / 'local/cache/tushare_daily' / 'stock_daily_2026-12-21.json'
    assert cache_path.exists()
    assert len(calls) == 1
    second = mp._tushare_daily(SDK(), 'stock', past)
    assert second['data'][0]['close'] == 1405
    assert len(calls) == 1

    today_call = {**past, 'start_date': '2026-12-22', 'end_date': '2026-12-22', 'trade_dates': ['2026-12-22']}
    mp._tushare_daily(SDK(), 'stock', today_call)
    assert not (tmp_path / 'local/cache/tushare_daily' / 'stock_daily_2026-12-22.json').exists()
    assert len(calls) == 2


def test_stock_and_etf_reject_cb_valuation_fields_and_list_allowed():
    with pytest.raises(ValueError, match='当前 scope=stock 允许') as stock_err:
        m.MarketDailyRequest(
            scope='stock', start_date='2026-11-20', end_date='2026-11-20',
            symbols=['600519.SH'], fields=['close', 'conversion_value'],
        )
    msg = str(stock_err.value)
    assert 'conversion_value' in msg
    assert 'open' in msg and 'turnover_rate' in msg
    assert 'conversion_premium' not in msg.split('允许：', 1)[1]
    with pytest.raises(ValueError, match='当前 scope=etf 允许'):
        m.MarketDailyRequest(
            scope='etf', start_date='2026-11-20', end_date='2026-11-20',
            symbols=['510300.SH'], fields=['bond_floor'],
        )
    req = m.MarketDailyRequest(
        scope='convertible_bond', start_date='2026-11-20', end_date='2026-11-20',
        symbols=['113052.SH'],
        fields=['close', 'conversion_value', 'conversion_premium', 'bond_floor', 'bond_floor_premium'],
    )
    assert 'conversion_value' in req.fields
    with pytest.raises(ValueError, match='ytm'):
        m.MarketDailyRequest(
            scope='convertible_bond', start_date='2026-11-20', end_date='2026-11-20',
            symbols=['113052.SH'], fields=['close', 'ytm', 'conversion_price', 'outstanding'],
        )


def test_explore_cb_daily_2000_row_cap_marks_truncated_and_actual_range(home, monkeypatch):
    days = ['20210122', '20210125', '20210126', '20210127', '20210128', '20210129']

    async def fake_invoke(name, query, timeout):
        rows = [{
            'ts_code': f'11{i % 400:04d}.SH',
            'trade_date': days[i % len(days)],
            'close': 100.0,
            'amount': 1.5,
        } for i in range(2000)]
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close', 'amount'], 'row_count': 2000}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='可转债日线收盘价', scope='convertible_bond',
        start_date='2021-01-04', end_date='2021-01-29',
        providers=['tushare'], tool_overrides={'tushare': 'cb_daily'},
    )))
    r0 = res['results'][0]
    assert r0['row_count'] == 2000
    assert r0['coverage']['range_mismatch'] is True
    assert r0['truncated'] is True
    assert r0['status'] == 'truncated'
    assert r0['coverage'].get('upstream_row_limit') == 2000
    note = (r0.get('note') or r0.get('truncation_warning') or '') + (r0['coverage'].get('note') or '')
    assert '2021-01-04' in note and '2021-01-22' in note
    assert r0['coverage']['actual_range']['start_date'] == '2021-01-22'
    assert 'text_preview' not in r0


def test_explore_20_bond_complete_batch_is_not_truncated(home, monkeypatch):
    symbols = [f'11{800 + i:04d}.SH' for i in range(20)]
    start = date(2020, 12, 18)
    dates = [(start + timedelta(days=i)).strftime('%Y%m%d') for i in range(400)]

    async def fake_invoke(name, query, timeout):
        rows = [
            {'ts_code': sym, 'trade_date': day, 'close': 110.0 + n, 'pct_chg': 0.1, 'amount': 3.0}
            for n, sym in enumerate(symbols)
            for day in dates
        ]
        assert len(rows) >= 6000
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close', 'pct_chg', 'amount'], 'row_count': len(rows)}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='可转债日线收盘价涨跌幅', scope='convertible_bond', symbols=symbols,
        start_date='2020-12-18', end_date='2022-01-21',
        providers=['tushare'], tool_overrides={'tushare': 'cb_daily'},
    )))
    r0 = res['results'][0]
    assert r0['row_count'] == 20 * 400
    assert r0['describe']['unique_symbols'] == 20
    assert r0.get('truncated') is not True
    assert r0['status'] == 'ok'
    assert '6000' not in (r0.get('note') or r0.get('truncation_warning') or '')
    assert 'text_preview' not in r0


def test_explore_cb_daily_units_mark_amount_wan_yuan_without_rescaling(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return {'rows': [{
            'ts_code': '113052.SH', 'trade_date': '20251105', 'close': 124.15, 'amount': 2.0,
        }], 'columns': ['ts_code', 'trade_date', 'close', 'amount'], 'row_count': 1}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='可转债成交额', symbol='113052.SH', scope='convertible_bond',
        start_date='2025-11-05', end_date='2025-11-05',
        providers=['tushare'], tool_overrides={'tushare': 'cb_daily'},
    )))
    r0 = res['results'][0]
    assert r0['preview'][0]['amount'] == 2.0
    assert r0['units']['amount'] == '万元'
    assert r0['status'] == 'ok'
    assert 'text_preview' not in r0


def test_explore_daily_basic_units_mark_mv_wan_yuan(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return {'rows': [{
            'ts_code': '600519.SH', 'trade_date': '20251105',
            'close': 1400.0, 'total_mv': 18000.0, 'circ_mv': 18000.0, 'turnover_rate': 0.3,
        }], 'columns': ['ts_code', 'trade_date', 'close', 'total_mv', 'circ_mv', 'turnover_rate'], 'row_count': 1}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='总市值流通市值', symbol='600519.SH', scope='stock',
        start_date='2025-11-05', end_date='2025-11-05',
        providers=['tushare'], tool_overrides={'tushare': 'daily_basic'},
    )))
    r0 = res['results'][0]
    assert r0['preview'][0]['total_mv'] == 18000.0
    assert r0['units']['total_mv'] == '万元'
    assert r0['units']['circ_mv'] == '万元'


def test_cb_placeholder_zero_close_nulled_but_row_kept():
    class SDK:
        def cb_daily(self, **kwargs):
            rows = [
                {'ts_code': '127033.SZ', 'trade_date': '20240226', 'open': 0, 'high': 0, 'low': 0,
                 'close': 0, 'pre_close': 0, 'pct_chg': 0, 'vol': 0, 'amount': 0},
                {'ts_code': '127033.SZ', 'trade_date': '20240227', 'open': 110, 'high': 111, 'low': 109,
                 'close': 110.5, 'pre_close': 110, 'pct_chg': 0.45, 'vol': 0, 'amount': 0},
                {'ts_code': '123239.SZ', 'trade_date': '20240126', 'open': 0, 'high': 0, 'low': 0,
                 'close': 0, 'pre_close': 0, 'pct_chg': 0, 'vol': 0, 'amount': 0},
            ]
            trade_date = kwargs.get('trade_date')
            if trade_date:
                rows = [row for row in rows if row['trade_date'] == trade_date]
            return pd.DataFrame(rows)

    call = {
        'scope': 'convertible_bond', 'start_date': '2024-01-26', 'end_date': '2024-02-27',
        'trade_dates': ['2024-01-26', '2024-02-26', '2024-02-27'],
        'symbols': ['127033.SZ', '123239.SZ'],
        'fields': ['open', 'high', 'low', 'close', 'volume', 'pct_change'],
        'adjust': 'none',
    }
    response = mp._tushare_daily(SDK(), 'convertible_bond', call)
    assert len(response['data']) == 3
    halt = [row for row in response['data'] if row['close'] is None]
    live = [row for row in response['data'] if row['close'] is not None]
    assert len(halt) == 2
    assert all(row.get('suspend_or_placeholder') is True for row in halt)
    assert all(row['open'] is None and row['high'] is None and row['low'] is None for row in halt)
    assert live[0]['close'] == 110.5 and live[0]['volume'] == 0
    assert live[0].get('suspend_or_placeholder') is not True


def test_cb_daily_query_placeholder_via_acquisition():
    from gateway import acquisition

    class SDK:
        def cb_daily(self, **args):
            rows = [
                dict(ts_code='127033.SZ', trade_date='20240226', close=0, vol=0, amount=0),
                dict(ts_code='127033.SZ', trade_date='20240227', close=110.5, vol=12, amount=3),
            ]
            start = args.get('start_date')
            end = args.get('end_date')
            if start or end:
                rows = [row for row in rows if (not start or row['trade_date'] >= start) and (not end or row['trade_date'] <= end)]
            return pd.DataFrame(rows)

    q = core.Query(
        dataset='cb_daily', symbol='127033.SZ', start_date='2024-02-26', end_date='2024-02-27',
        fields=['close', 'volume', 'amount'], provider='tushare',
    ).model_dump()
    r = acquisition.acquire('tushare', q, sdk=SDK())
    assert r['data'][0]['close'] is None
    assert r['data'][0]['suspend_or_placeholder'] is True
    assert r['data'][1]['close'] == 110.5
    assert r['data'][1]['amount'] == 30000


def test_announcements_do_not_stamp_request_code_on_unrelated_bonds(home, monkeypatch):
    async def fake_ensure(name):
        return [{'name': 'mx_finance_search_notice'}], None

    async def fake_invoke(provider, tool, arguments, timeout):
        items = [
            ['24宁河02:2024年跟踪评级报告', '摘要', '2024-06-01', '上交所', 'http://example.test/a', '', 'NOTICE'],
            ['24苏国资:付息公告', '摘要', '2024-06-02', '上交所', 'http://example.test/b', '242212', 'NOTICE'],
            ['24某债242997本息兑付', '摘要', '2024-06-03', '上交所', 'http://example.test/c', '', 'NOTICE'],
        ]
        items[0][0] = '240448:24宁河02跟踪评级'
        return _choice_notice_payload(items)

    async def no_underlying(symbol):
        return None

    monkeypatch.setattr(info, 'ensure_tools', fake_ensure)
    monkeypatch.setattr(info, 'cached_tools', lambda name: [{'name': 'mx_finance_search_notice'}])
    monkeypatch.setattr(info, '_invoke_document', fake_invoke)
    monkeypatch.setattr(info, '_lookup_cb_underlying', no_underlying)
    answer = asyncio.run(info.search_announcements(symbol='118010.SH', provider='choice', limit=10))
    assert answer['status'] == 'empty'
    assert answer['row_count'] == 0
    assert answer['complete'] is False
    blob = ' '.join(answer.get('notes') or [])
    assert '118010.SH' in blob
    assert '240448' in blob or '242212' in blob
    for item in answer.get('items') or []:
        assert item.get('symbol') != '118010.SH'
    assert 'text_preview' not in answer


def test_announcements_cb_maps_to_underlying_and_keeps_match(home, monkeypatch):
    async def fake_ensure(name):
        return [{'name': 'mx_finance_search_notice'}], None

    async def fake_invoke(provider, tool, arguments, timeout):
        assert '600000.SH' in arguments['query'] or '118010.SH' in arguments['query']
        items = [[
            '浦发银行:关于可转债的公告', '摘要', '2024-06-01', '上交所',
            'http://example.test/ok', '600000', 'NOTICE',
        ]]
        return _choice_notice_payload(items)

    async def underlying(symbol):
        assert symbol == '118010.SH'
        return '600000.SH'

    monkeypatch.setattr(info, 'ensure_tools', fake_ensure)
    monkeypatch.setattr(info, 'cached_tools', lambda name: [{'name': 'mx_finance_search_notice'}])
    monkeypatch.setattr(info, '_invoke_document', fake_invoke)
    monkeypatch.setattr(info, '_lookup_cb_underlying', underlying)
    answer = asyncio.run(info.search_announcements(symbol='118010.SH', provider='choice', limit=10))
    assert answer['status'] == 'success'
    assert answer['row_count'] == 1
    assert answer['items'][0]['symbol'] == '600000.SH'
    assert answer.get('underlying_symbol') == '600000.SH'
    assert '118010.SH' in (answer.get('searched_symbols') or [])
    assert '600000.SH' in (answer.get('searched_symbols') or [])
    assert 'text_preview' not in answer


def test_pct_chg_covers_chinese_pct_change_alias():
    rows = [{'ts_code': '113052.SH', 'trade_date': '20251105', 'close': 124.15, 'pct_chg': 1.23}]
    q = explorer._coverage_query(explorer.ExploreFieldRequest(
        request='可转债日线涨跌幅', symbol='113052.SH', scope='convertible_bond',
        start_date='2025-11-05', end_date='2025-11-05', providers=['tushare'],
    ), 'tushare')
    assert '涨跌幅' in q['fields']
    cov = coverage({}, rows, query=q)
    assert cov.get('empty_requested_fields') == []
    assert '涨跌幅' not in (cov.get('empty_requested_fields') or [])


def test_explore_empty_cb_daily_is_empty_not_success(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return {'rows': [], 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': 0}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='可转债日线收盘价', symbol='110813.SH', scope='convertible_bond',
        start_date='2020-01-01', end_date='2026-12-18',
        providers=['tushare'], tool_overrides={'tushare': 'cb_daily'},
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'empty'
    assert r0['row_count'] == 0
    assert r0['status'] != 'ok'
    assert res['status'] != 'success'
    assert '定向转债' not in (r0.get('note') or '')
    assert 'text_preview' not in r0


def test_empty_cb_daily_is_empty_not_success(home, monkeypatch):
    async def fake(name, q, timeout):
        return {'data': [], 'raw': {}}

    monkeypatch.setattr(core, 'invoke', fake)
    r = asyncio.run(core.query(core.Query(
        dataset='cb_daily', symbol='110813.SH',
        start_date='2020-01-01', end_date='2026-12-18',
        fields=['close'], provider='tushare',
    )))
    assert r['status'] == 'empty'
    assert r['row_count'] == 0
    assert r['complete'] is False
    assert any('没有返回行情' in n for n in r['notes'])
    assert not any('定向转债' in n for n in r['notes'])
    assert 'text_preview' not in r


def test_listing_window_does_not_mark_partial(home, monkeypatch):
    universe = [
        {'symbol': '113052.SH', 'name': '兴业转债', 'list_date': '2026-11-20', 'delist_date': None},
    ]

    def daily(name, call):
        return result([
            {'symbol': '113052.SH', 'date': '2026-11-20', 'close': 124.15, 'pct_change': 0.2},
        ])

    install_market_fake(
        monkeypatch, ['2026-11-18', '2026-11-19', '2026-11-20'],
        ['113052.SH'], daily, universe=universe,
    )
    response = asyncio.run(m.query_market_daily(m.MarketDailyRequest(
        scope='convertible_bond', symbols=['113052.SH'],
        start_date='2026-11-18', end_date='2026-11-20', provider='tushare',
        fields=['close', 'pct_change'],
    )))
    cov = response['coverage']['symbols']['113052.SH']
    assert cov['expected_rows'] == 1
    assert cov['missing_dates'] == []
    assert cov['status'] == 'success'
    assert response['status'] == 'success'
    assert response['complete'] is True
    assert 'text_preview' not in response


def test_optional_turnover_rate_alone_does_not_mark_partial(home, monkeypatch):
    def daily(name, call):
        return result([
            {'symbol': '600519.SH', 'date': day, 'close': 1400 + i, 'turnover_rate': None}
            for i, day in enumerate(call['trade_dates'])
        ])

    install_market_fake(
        monkeypatch, ['2026-11-19', '2026-11-20'], ['600519.SH'], daily,
        universe=[{'symbol': '600519.SH', 'name': '贵州茅台', 'list_date': '2001-08-27', 'delist_date': None}],
    )
    response = asyncio.run(m.query_market_daily(m.MarketDailyRequest(
        scope='stock', symbols=['600519.SH'], start_date='2026-11-19', end_date='2026-11-20',
        provider='tushare', adjust='qfq', fields=['close', 'turnover_rate'],
    )))
    cov = response['coverage']['symbols']['600519.SH']
    assert cov['missing_fields'] == ['turnover_rate']
    assert cov['missing_dates'] == []
    assert cov['status'] == 'success'
    assert response['status'] == 'success'


def test_optional_turnover_rate_with_missing_dates_stays_partial(home, monkeypatch):
    def daily(name, call):
        return result([
            {'symbol': '600519.SH', 'date': '2026-11-20', 'close': 1400, 'turnover_rate': None},
        ])

    install_market_fake(
        monkeypatch, ['2026-11-19', '2026-11-20'], ['600519.SH'], daily,
        universe=[{'symbol': '600519.SH', 'name': '贵州茅台', 'list_date': '2001-08-27', 'delist_date': None}],
    )
    response = asyncio.run(m.query_market_daily(m.MarketDailyRequest(
        scope='stock', symbols=['600519.SH'], start_date='2026-11-19', end_date='2026-11-20',
        provider='tushare', adjust='qfq', fields=['close', 'turnover_rate'],
    )))
    cov = response['coverage']['symbols']['600519.SH']
    assert cov['missing_dates'] == ['2026-11-19']
    assert cov['status'] == 'partial'
    assert response['status'] == 'partial'


def test_time_header_not_renamed_and_partial_source_kept(home, monkeypatch):
    rows = explode_wide_symbol_columns([{
        '证券代码': '113052.SH', '时间': '2024-01-02', '收盘价': '108.5',
    }])
    assert rows
    assert rows[0]['时间'] == '2024-01-02'
    assert '时间' in rows[0]

    calls = []

    async def fake(name, q, timeout):
        calls.append(name)
        if name == 'tushare':
            raise RuntimeError('simulated failure')
        return {'data': [{'symbol': '113052.SH', 'date': '2025-11-05', 'close': 124.15}], 'raw': {}}

    monkeypatch.setattr(core, 'invoke', fake)
    r = asyncio.run(core.query(core.Query(
        dataset='cb_daily', symbol='113052.SH', start_date='2025-11-05', end_date='2025-11-05',
        fields=['close'],
    )))
    assert r['data'][0]['close'] == 124.15
    assert any(a['status'] == 'error' for a in r['attempts'])
    assert r['provider'] in {'choice', 'akshare', 'wind', 'ifind', 'tdx'}
    assert 'text_preview' not in r
