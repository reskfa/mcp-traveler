"""Regressions: vendor index suffixes, Choice quota-as-error, Tushare row-cap truncation."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from gateway import config, core, explorer, market as m, market_provider as mp, panel, sdk_catalog
from gateway.app import app
from gateway.index_series import index_vendor_aliases
from gateway.parsing import choice_identity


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


VENDOR_INDEXES = [
    '700050.TI', '700050B.TI', '700049.TI', '801813.SI', '801813.SWI', '861520.EI', '980202.CNI',
]


def test_explore_field_accepts_vendor_index_suffixes_and_rejects_chinese_names():
    for code in VENDOR_INDEXES:
        req = explorer.ExploreFieldRequest(
            request='指数日线', symbol=code, scope='index',
            start_date='2026-12-16', end_date='2026-12-18',
        )
        assert req.symbol == code
        assert req.scope == 'index'
    mixed = explorer.ExploreFieldRequest(
        request='指数日线', symbols=['801813.SI', '801813.SWI'],
        start_date='2026-12-16', end_date='2026-12-18',
    )
    assert mixed.symbols == ['801813.SI', '801813.SWI']
    assert mixed.scope == 'index'
    with pytest.raises(ValueError, match='格式不正确'):
        explorer.ExploreFieldRequest(request='指数日线', symbol='微盘股', scope='index',
                                     start_date='2026-12-16', end_date='2026-12-18')
    with pytest.raises(ValueError, match='格式不正确'):
        explorer.ExploreFieldRequest(request='指数日线', symbol='700050.FOO', scope='index',
                                     start_date='2026-12-16', end_date='2026-12-18')
    stock = explorer.ExploreFieldRequest(
        request='收盘价', symbol='000922.SZ', start_date='2026-12-16', end_date='2026-12-18',
    )
    assert stock.symbol == '000922.SZ' and stock.scope == 'stock'
    csi = explorer.ExploreFieldRequest(
        request='收盘价', symbol='000922.CSI', start_date='2026-12-16', end_date='2026-12-18',
    )
    assert csi.symbol == '000922.CSI' and csi.scope == 'index'
    with pytest.raises(ValueError, match='不一致'):
        explorer.ExploreFieldRequest(
            request='收盘价', symbol='700050.TI', scope='stock',
            start_date='2026-12-16', end_date='2026-12-18',
        )


def test_vendor_index_suffixes_are_not_rewritten_or_aliased_to_exchange():
    assert mp.normalize_symbol('700050.TI') == '700050.TI'
    assert mp.normalize_symbol('700050B.TI') == '700050B.TI'
    assert mp.normalize_symbol('801813.SI') != mp.normalize_symbol('801813.SWI')
    assert index_vendor_aliases('700050.TI') == {'700050.TI'}
    assert index_vendor_aliases('801813.SI') == {'801813.SI'}
    assert '700050.SH' not in index_vendor_aliases('700050.TI')
    assert '700050.CSI' not in index_vendor_aliases('700050.TI')
    assert '801813.SWI' not in index_vendor_aliases('801813.SI')
    assert mp.normalize_symbol('600519.SH') == '600519.SH'
    assert mp.normalize_symbol('113050.SH') == '113050.SH'
    assert mp.normalize_symbol('510300.SH') == '510300.SH'
    assert not mp.is_index_symbol('600519.SH')
    assert not mp.is_index_symbol('000922.SZ')
    assert choice_identity('微盘股(700050.TI)') == '700050.TI'
    assert choice_identity('申万(801813.SWI)') == '801813.SWI'


def test_query_data_and_stock_scope_validators_stay_tight():
    with pytest.raises(Exception):
        core.Query(dataset='daily_prices', symbol='700050.TI', start_date='2026-12-16', end_date='2026-12-18')
    with pytest.raises(ValueError, match='scope=index'):
        m.MarketDailyRequest(scope='stock', start_date='2026-12-16', end_date='2026-12-18', symbols=['700050.TI'])
    with pytest.raises(ValueError, match='格式不正确'):
        m.MarketDailyRequest(scope='stock', start_date='2026-12-16', end_date='2026-12-18', symbols=['600519.FOO'])
    idx = m.MarketDailyRequest(scope='index', start_date='2026-12-16', end_date='2026-12-18',
                               symbols=['700050.TI', '700050B.TI'])
    assert idx.symbols == ['700050.TI', '700050B.TI']
    ts = panel.TimeSeriesRequest(scope='index', start_date='2026-12-16', end_date='2026-12-18',
                                 symbols=['801813.SI'])
    assert ts.symbols == ['801813.SI']
    cb = explorer.ExploreFieldRequest(request='转债日线', symbol='113050.SH',
                                      start_date='2026-12-16', end_date='2026-12-18')
    assert cb.scope == 'convertible_bond'
    etf = explorer.ExploreFieldRequest(request='ETF日线', symbol='510300.SH',
                                       start_date='2026-12-16', end_date='2026-12-18')
    assert etf.scope == 'etf'


def test_explore_field_passes_vendor_suffix_to_ths_daily(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        kw = query['sdk_probe']['kwargs']
        seen.append((query['sdk_probe']['api_name'], kw.get('ts_code')))
        return {'rows': [
            {'ts_code': kw['ts_code'], 'trade_date': '20261218', 'close': 1234.5},
        ], 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': 1}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='同花顺微盘股指数日线', symbol='700050.TI',
        start_date='2026-12-16', end_date='2026-12-18',
        providers=['tushare'],
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'ok'
    assert r0['tool'] == 'ths_daily'
    assert r0['sdk_kwargs']['ts_code'] == '700050.TI'
    assert seen == [('ths_daily', '700050.TI')]
    assert 'text_preview' not in r0
    assert res['status'] == 'success'

    seen.clear()
    res_sw = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='申万行业指数日线', symbol='801813.SWI',
        start_date='2026-12-16', end_date='2026-12-18',
        providers=['tushare'],
    )))
    assert res_sw['results'][0]['tool'] == 'sw_daily'
    assert res_sw['results'][0]['sdk_kwargs']['ts_code'] == '801813.SWI'
    assert seen == [('sw_daily', '801813.SWI')]

    seen.clear()
    res_cni = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数日线', symbol='980202.CNI',
        start_date='2026-12-16', end_date='2026-12-18',
        providers=['tushare'], tool_overrides={'tushare': 'index_daily'},
    )))
    assert res_cni['results'][0]['sdk_kwargs']['ts_code'] == '980202.CNI'
    assert seen == [('index_daily', '980202.CNI')]
    assert 'text_preview' not in res_cni['results'][0]


def test_tushare_api_for_index_symbols_does_not_mix_suffixes():
    assert sdk_catalog.tushare_api_for_index_symbols(['700050.TI', '700050B.TI']) == 'ths_daily'
    assert sdk_catalog.tushare_api_for_index_symbols(['801813.SI', '801813.SWI']) == 'sw_daily'
    assert sdk_catalog.tushare_api_for_index_symbols(['700050.TI', '000922.CSI']) is None
    assert sdk_catalog.tushare_api_for_index_symbols(['861520.EI']) is None
    assert sdk_catalog.tushare_api_for_index_symbols(['600519.SH']) is None


def _choice_quota_raw():
    payload = {
        'message': '量化类型数据超出本周单元格限制，当前套餐上限为300000，已不返回该类型数据',
        'data': [],
    }
    return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]}


def _choice_tool():
    return ([{
        'name': 'mx_ashare_finance_data',
        'description': 'A股数据浏览器 指数',
        'annotations': {'readOnlyHint': True},
        'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
    }], None)


def test_choice_cell_limit_classifies_as_quota_exceeded():
    msg = '量化类型数据超出本周单元格限制，当前套餐上限为300000，已不返回该类型数据'
    assert explorer.classify_upstream_limit_error(msg) == 'quota_exceeded'
    assert explorer.classify_upstream_limit_error('HTTP error: 400 未找到相关的实体') is None


def test_choice_weekly_cell_quota_is_error_not_no_data(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return _choice_quota_raw()

    async def fake_ensure(provider):
        return _choice_tool()

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数日线', symbol='700050.TI',
        start_date='2026-12-16', end_date='2026-12-18',
        providers=['choice'],
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'error'
    assert r0.get('error_code') == 'quota_exceeded'
    assert '单元格限制' in (r0.get('error') or '')
    assert '300000' in (r0.get('error') or '')
    assert r0.get('status') != 'empty'
    assert res['status'] == 'error'
    assert res.get('error_code') == 'quota_exceeded'
    assert 'text_preview' not in r0


def test_choice_genuine_empty_stays_no_data(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return {'content': [{'type': 'text', 'text': json.dumps({'data': []})}]}

    async def fake_ensure(provider):
        return _choice_tool()

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数日线', symbol='600519.SH',
        start_date='2026-12-16', end_date='2026-12-18',
        providers=['choice'],
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'empty'
    assert res['status'] == 'no_data'
    assert 'error' not in r0 or not r0.get('error')


def _ths_daily_rows(n_18, n_17):
    rows = []
    for i in range(n_18):
        rows.append({'ts_code': f'{i:06d}.TI', 'trade_date': '20261218', 'close': 1.0})
    for i in range(n_17):
        rows.append({'ts_code': f'{i:06d}.TI', 'trade_date': '20261217', 'close': 1.0})
    return rows


def test_tushare_market_wide_row_cap_is_truncated_not_success(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        kw = query['sdk_probe']['kwargs']
        assert 'ts_code' not in kw
        rows = _ths_daily_rows(1872, 1128)
        assert len(rows) == 3000
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': 3000}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='同花顺板块指数日线', scope='index',
        start_date='2026-12-16', end_date='2026-12-18',
        providers=['tushare'], tool_overrides={'tushare': 'ths_daily'},
    )))
    r0 = res['results'][0]
    assert r0['row_count'] == 3000
    assert r0.get('truncated') is True
    assert r0['status'] != 'ok'
    assert r0['status'] == 'truncated'
    assert r0['coverage'].get('truncated') is True
    assert r0['coverage'].get('range_mismatch') is True
    assert res['status'] != 'success'
    assert res['status'] == 'partial'
    assert 'text_preview' not in r0
    assert '上限' in (r0.get('note') or r0.get('truncation_warning') or '')


def test_tushare_complete_result_below_cap_is_not_truncated(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        rows = _ths_daily_rows(1872, 0)
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': len(rows)}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='同花顺板块指数日线', scope='index',
        start_date='2026-12-18', end_date='2026-12-18',
        providers=['tushare'], tool_overrides={'tushare': 'ths_daily'},
    )))
    r0 = res['results'][0]
    assert r0['row_count'] == 1872
    assert r0.get('truncated') is not True
    assert r0['status'] == 'ok'
    assert res['status'] == 'success'
    assert 'text_preview' not in r0


def test_sdk_row_dates_use_namechange_columns_not_numeric_fields():
    rows = [
        {'ts_code': '000001.SZ', 'name': '平安银行', 'start_date': '20061009', 'ann_date': '20061008',
         'vol': 19900101, 'amount': 19910101, 'change': 20000101},
        {'ts_code': '000002.SZ', 'name': '万科A', 'start_date': '20120101', 'ann_date': '20111231',
         'vol': 19950101, 'amount': 19960101},
    ]
    days = explorer._sdk_row_dates(rows)
    assert days[0] == '2006-10-08'
    assert days[-1] == '2012-01-01'
    assert '1990-01-01' not in days
    assert '1991-01-01' not in days
    assert explorer._tushare_market_row_cap([{}] * 10000, {}) == 10000
    assert explorer._tushare_market_row_cap([{}] * 10000, {'ts_code': '000001.SZ'}) is None


def test_tushare_namechange_10000_cap_is_truncated(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        kw = query['sdk_probe']['kwargs']
        assert 'ts_code' not in kw
        rows = [{
            'ts_code': f'{i:06d}.SZ',
            'name': f'N{i}',
            'start_date': '20061009',
            'ann_date': '20061008',
        } for i in range(10000)]
        return {'rows': rows, 'columns': ['ts_code', 'name', 'start_date', 'ann_date'], 'row_count': 10000}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='证券曾用名', scope='stock',
        start_date='1990-01-01', end_date='2026-12-22',
        providers=['tushare'], tool_overrides={'tushare': 'namechange'},
    )))
    r0 = res['results'][0]
    assert r0['row_count'] == 10000
    assert r0.get('truncated') is True
    assert r0['status'] == 'truncated'
    assert r0['coverage'].get('truncated') is True
    assert r0['coverage'].get('range_mismatch') is True
    assert r0['coverage'].get('upstream_row_limit') == 10000
    assert res['status'] != 'success'
    assert 'text_preview' not in r0


def test_tushare_10000_covering_trade_dates_is_not_truncated(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        rows = [{'ts_code': f'{i:06d}.TI', 'trade_date': '20261218', 'close': 1.0} for i in range(10000)]
        return {'rows': rows, 'columns': ['ts_code', 'trade_date', 'close'], 'row_count': 10000}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='同花顺板块指数日线', scope='index',
        start_date='2026-12-18', end_date='2026-12-18',
        providers=['tushare'], tool_overrides={'tushare': 'ths_daily'},
    )))
    r0 = res['results'][0]
    assert r0['row_count'] == 10000
    assert r0.get('truncated') is not True
    assert r0['status'] == 'ok'
