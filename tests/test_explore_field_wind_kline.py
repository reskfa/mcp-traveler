"""Wind explore_field must use structured get_stock_kline for daily prices."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

import pytest

from gateway import config, core, dictionary, explorer, generic_data as g
from gateway.app import app


WI_PRICE_REQUEST = '万得微盘股指数8841431.WI日线行情：开高低收、成交量、成交额、换手率'
RECORDED_PRICE_NO_OVERRIDE = WI_PRICE_REQUEST
RECORDED_PRICE_WITH_OVERRIDE = '指数代码8841431.WI的日线行情：开盘价、收盘价、最高价、最低价、成交量、成交额、换手率'
RECORDED_TEXT_ONLY_WI_PRICE = (
    '指数代码8841431.WI（万得微盘股日频等权指数）日线行情：开盘价、收盘价、最高价、最低价、成交量、成交额、换手率'
)
RECORDED_PE_BURST = '每日市盈率PE_TTM、市净率PB_LF、市销率PS_TTM、股息率'
RECORDED_CSI2000 = '中证2000指数 932000.CSI 历史日线收盘价 2013-12-31 至 2026-12-07'
RECORDED_CSI_DIVIDEND = '中证红利指数 000922.CSI 历史日线收盘价 2004-12-31 至 2026-12-07'
RECORDED_STAR_CHINEXT = '科创50 000688.SH 与 创业板指 399006.SZ 2020年以来每日收盘点位'
RECORDED_TWO_WI = '万得微盘股指数8841431.WI与868008.WI的日线行情：开高低收、成交量、成交额、换手率'
RECORDED_THREE_WI = '仅查询以下三个指数：8841431.WI、868008.WI、881001.WI 的日线行情：开高低收、成交量、成交额、换手率'
RECORDED_DIVIDEND_NO_CODE = '中证红利指数日线收盘价'
CSI_CATALOG_COLUMNS = ['指数代码', '指数简称', '指数全称']
CSI_CATALOG_ROWS = [
    ['000001.CSI', '上证综指', '上证综合指数'],
    ['000300.CSI', '沪深300', '沪深300指数'],
    ['000905.CSI', '中证500', '中证500指数'],
]


def _nl_tool(name, description, key='question'):
    return {
        'name': name,
        'description': description,
        'annotations': {'readOnlyHint': True},
        'inputSchema': {'type': 'object', 'properties': {key: {'type': 'string'}}, 'required': [key]},
    }


def _kline_tool():
    return {
        'name': 'get_stock_kline',
        'description': 'K线行情，入参 windcode/begin_date/end_date',
        'annotations': {'readOnlyHint': True},
        'inputSchema': {
            'type': 'object',
            'properties': {
                'windcode': {'type': 'string'},
                'begin_date': {'type': 'string'},
                'end_date': {'type': 'string'},
                'period': {'type': 'string'},
            },
            'required': ['windcode', 'begin_date', 'end_date'],
        },
    }


def _table_raw(columns, rows):
    return {'content': [{'type': 'text', 'text': json.dumps({
        'data': {
            'columns': [{'name': name} for name in columns],
            'rows': rows,
        }
    }, ensure_ascii=False)}]}


def _kline_raw(windcode='8841431.WI', day='2026-11-03'):
    return _kline_raw_days(windcode, [day])


def _kline_raw_days(windcode, days):
    return _table_raw(
        ['WINDCODE', 'TIME', 'OPEN', 'HIGH', 'LOW', 'MATCH', 'VOLUME', 'TURNOVER', 'CHANGEHANDRATE'],
        [[windcode, day, 2500.1, 2510.2, 2490.3, 2505.4, 12345, 67890, 1.2] for day in days],
    )


def _csi_catalog_raw():
    return _table_raw(CSI_CATALOG_COLUMNS, CSI_CATALOG_ROWS)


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
        'global_route': ['wind', 'ifind', 'tdx', 'choice', 'tushare', 'akshare'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'panel_route': ['tushare', 'choice', 'ifind', 'tdx', 'wind', 'akshare']},
    }
    config.write_json(tmp_path / 'config.json', settings)
    (tmp_path / '.env').write_text('')
    schemas_dir = tmp_path / 'local/schemas'
    schemas_dir.mkdir(parents=True, exist_ok=True)
    config.write_json(schemas_dir / 'wind.json', {'tools': [
        _nl_tool('get_risk_metrics', '风险指标与指数目录'),
        _nl_tool('get_stock_fundamentals', '财务基本面与估值'),
        _kline_tool(),
    ]})
    for prov, tool_name, param_key in [
        ('ifind', 'get_security_indicators', 'query'),
        ('tdx', 'tdx_indicator_select', 'query'),
        ('choice', 'mx_ashare_finance_data', 'query'),
    ]:
        config.write_json(schemas_dir / f'{prov}.json', {'tools': [
            _nl_tool(tool_name, 'A股行情与指标查询', key=param_key),
        ]})
    dictionary.reload_dictionary(force=True)
    return tmp_path


def test_daily_price_request_classifier():
    assert explorer.is_daily_price_kline_request(WI_PRICE_REQUEST)
    assert explorer.is_daily_price_kline_request(RECORDED_PRICE_WITH_OVERRIDE)
    assert explorer.is_daily_price_kline_request('开盘价、收盘价、最高价、最低价、成交量')
    assert explorer.is_daily_price_kline_request('日线行情')
    assert not explorer.is_daily_price_kline_request('每日市盈率PE_TTM')
    assert not explorer.is_daily_price_kline_request(RECORDED_PE_BURST)
    assert not explorer.is_daily_price_kline_request('市净率 PB')
    assert not explorer.is_daily_price_kline_request('营业收入')
    assert not explorer.is_daily_price_kline_request('风险指标 VaR 波动率')


def test_explicit_codes_in_text_do_not_invent_suffixes():
    assert explorer._explicit_codes_in_text(RECORDED_PRICE_WITH_OVERRIDE) == ['8841431.WI']
    assert explorer._explicit_codes_in_text(RECORDED_PRICE_NO_OVERRIDE) == ['8841431.WI']
    assert explorer._explicit_codes_in_text('指数代码881001.WI的日线行情：开盘价、收盘价') == ['881001.WI']
    assert explorer._explicit_codes_in_text('A股日线行情：开高低收、成交量') == []
    assert explorer._explicit_codes_in_text('微盘股指数日线') == []
    assert explorer._explicit_codes_in_text('600519 日线') == []
    assert explorer._explicit_codes_in_text(RECORDED_PE_BURST) == []
    req = explorer.ExploreFieldRequest(
        request=RECORDED_PRICE_WITH_OVERRIDE, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert req.symbol is None and req.symbols is None
    assert explorer._wind_kline_symbols(req) == ['8841431.WI']
    row = {'WINDCODE': '8841431.WI', 'TIME': '2026-11-03', 'MATCH': 2505.4, '证券代码': '8841431.WI'}
    assert explorer._missing_symbols(['8841431.WI'], [row]) == []
    csi2000 = explorer.ExploreFieldRequest(
        request=RECORDED_CSI2000, symbol='932000.SH',
        start_date='2013-12-31', end_date='2026-12-07',
    )
    assert explorer._wind_kline_symbols(csi2000) == ['932000.CSI']
    dividend = explorer.ExploreFieldRequest(
        request=RECORDED_CSI_DIVIDEND, symbol='000922.SZ',
        start_date='2004-12-31', end_date='2026-12-07',
    )
    assert explorer._wind_kline_symbols(dividend) == ['000922.CSI']
    pair = explorer.ExploreFieldRequest(
        request=RECORDED_STAR_CHINEXT, symbol='000688.SH',
        start_date='2020-01-01', end_date='2026-12-07',
    )
    assert explorer._wind_kline_symbols(pair) == ['000688.SH', '399006.SZ']
    two = explorer.ExploreFieldRequest(
        request=RECORDED_TWO_WI, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert explorer._wind_kline_symbols(two) == ['8841431.WI', '868008.WI']
    three = explorer.ExploreFieldRequest(
        request=RECORDED_THREE_WI, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert explorer._wind_kline_symbols(three) == ['8841431.WI', '868008.WI', '881001.WI']
    no_code = explorer.ExploreFieldRequest(
        request=RECORDED_DIVIDEND_NO_CODE, symbol='000922.SZ',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert explorer._wind_kline_symbols(no_code) == []


def test_explore_field_accepts_wind_index_suffix_without_rewriting_csi():
    req = explorer.ExploreFieldRequest(
        request=WI_PRICE_REQUEST, symbol='8841431.WI', scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert req.symbol == '8841431.WI' and req.scope == 'index'
    csi = explorer.ExploreFieldRequest(
        request='中证红利日线', symbol='000922.CSI',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert csi.symbol == '000922.CSI' and csi.scope == 'index'
    vendor = explorer.ExploreFieldRequest(
        request='指数日线', symbol='700050.TI',
        start_date='2026-11-01', end_date='2026-12-18',
    )
    assert vendor.symbol == '700050.TI' and vendor.scope == 'index'


def test_query_data_symbol_validation_unchanged():
    with pytest.raises(Exception):
        core.Query(dataset='daily_prices', symbol='8841431.WI',
                   start_date='2026-11-01', end_date='2026-12-18')
    with pytest.raises(Exception):
        core.Query(dataset='daily_prices', symbol='700050.TI',
                   start_date='2026-11-01', end_date='2026-12-18')
    ok = core.Query(dataset='daily_prices', symbol='000922.CSI',
                    start_date='2026-11-01', end_date='2026-12-18')
    assert ok.symbol == '000922.CSI'


@pytest.mark.parametrize('request_text,overrides', [
    (RECORDED_PRICE_NO_OVERRIDE, None),
    (RECORDED_PRICE_WITH_OVERRIDE, {'wind': 'get_risk_metrics'}),
])
def test_recorded_no_symbol_price_texts_call_kline(home, monkeypatch, request_text, overrides):
    seen = []

    async def fake_invoke(name, query, timeout):
        call = query['generic_call']
        seen.append((name, call['tool'], dict(call['arguments'])))
        if call['tool'] in {'get_risk_metrics', 'get_stock_fundamentals'}:
            return _csi_catalog_raw()
        return _kline_raw(call['arguments']['windcode'])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    kwargs = dict(
        request=request_text, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )
    if overrides:
        kwargs['tool_overrides'] = overrides
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(**kwargs)))
    r0 = res['results'][0]
    assert seen == [('wind', 'get_stock_kline', {
        'windcode': '8841431.WI', 'begin_date': '2026-11-01', 'end_date': '2026-12-18', 'period': '10',
    })]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert r0.get('missing_symbols') in (None, [])
    assert 'text_preview' not in r0
    blob = json.dumps(r0, ensure_ascii=False)
    assert '上证综指' not in blob


def test_recorded_text_only_wi_price_is_not_all_market_truncated(home, monkeypatch):
    days = ['2026-12-15', '2026-12-16', '2026-12-17', '2026-12-18']
    seen = []

    async def fake_invoke(name, query, timeout):
        call = query['generic_call']
        seen.append((call['tool'], dict(call['arguments'])))
        return _kline_raw_days(call['arguments']['windcode'], days)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    kwargs = dict(
        request=RECORDED_TEXT_ONLY_WI_PRICE,
        start_date='2026-12-15', end_date='2026-12-18',
        providers=['wind'],
    )
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(**kwargs)))
    r0 = res['results'][0]
    assert seen == [('get_stock_kline', {
        'windcode': '8841431.WI', 'begin_date': '2026-12-15', 'end_date': '2026-12-18', 'period': '10',
    })]
    assert explorer._query_mode(explorer.ExploreFieldRequest(**kwargs)) == 'market'
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert r0['row_count'] == 4
    assert r0.get('truncated') is not True
    warn = r0.get('truncation_warning') or ''
    assert '全市场请求' not in warn
    assert '疑似被上游静默截断' not in warn
    assert 'text_preview' not in r0

    seen.clear()
    res_sym = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        **kwargs, symbol='8841431.WI',
    )))
    s0 = res_sym['results'][0]
    assert seen == [('get_stock_kline', {
        'windcode': '8841431.WI', 'begin_date': '2026-12-15', 'end_date': '2026-12-18', 'period': '10',
    })]
    assert res_sym['mode'] == 'single'
    assert s0['tool'] == 'get_stock_kline'
    assert s0['status'] == 'ok'
    assert s0['row_count'] == 4
    assert s0.get('truncated') is not True
    assert '全市场请求' not in (s0.get('truncation_warning') or '')
    assert 'text_preview' not in s0


def test_recorded_two_wi_text_only_is_not_all_market_truncated(home, monkeypatch):
    days = ['2026-12-15', '2026-12-16']
    seen = []

    async def fake_invoke(name, query, timeout):
        call = query['generic_call']
        seen.append(call['arguments']['windcode'])
        return _kline_raw_days(call['arguments']['windcode'], days)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_TWO_WI, start_date='2026-12-15', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == ['8841431.WI', '868008.WI']
    assert r0['status'] == 'ok'
    assert r0['row_count'] == 4
    assert r0.get('truncated') is not True
    assert '全市场请求' not in (r0.get('truncation_warning') or '')
    assert r0.get('missing_symbols') in (None, [])
    assert 'text_preview' not in r0


def _kline_calls(monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        call = query['generic_call']
        seen.append((call['tool'], dict(call['arguments'])))
        if call['tool'] in {'get_risk_metrics', 'get_stock_fundamentals'}:
            return _csi_catalog_raw()
        return _kline_raw(call['arguments']['windcode'])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    return seen


def test_recorded_csi2000_prefers_text_csi_over_symbol_sh(home, monkeypatch):
    seen = _kline_calls(monkeypatch)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_CSI2000, symbol='932000.SH',
        start_date='2013-12-31', end_date='2026-12-07',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == [('get_stock_kline', {
        'windcode': '932000.CSI', 'begin_date': '2013-12-31', 'end_date': '2026-12-07', 'period': '10',
    })]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert 'text_preview' not in r0


def test_recorded_csi_dividend_prefers_text_csi_over_symbol_sz(home, monkeypatch):
    seen = _kline_calls(monkeypatch)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_CSI_DIVIDEND, symbol='000922.SZ',
        start_date='2004-12-31', end_date='2026-12-07',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == [('get_stock_kline', {
        'windcode': '000922.CSI', 'begin_date': '2004-12-31', 'end_date': '2026-12-07', 'period': '10',
    })]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert 'text_preview' not in r0


def test_recorded_star_and_chinext_includes_both_text_codes(home, monkeypatch):
    seen = _kline_calls(monkeypatch)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_STAR_CHINEXT, symbol='000688.SH',
        start_date='2020-01-01', end_date='2026-12-07',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == [
        ('get_stock_kline', {
            'windcode': '000688.SH', 'begin_date': '2020-01-01', 'end_date': '2026-12-07', 'period': '10',
        }),
        ('get_stock_kline', {
            'windcode': '399006.SZ', 'begin_date': '2020-01-01', 'end_date': '2026-12-07', 'period': '10',
        }),
    ]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert r0['row_count'] == 2
    assert 'text_preview' not in r0


@pytest.mark.parametrize('request_text,windcodes', [
    (RECORDED_TWO_WI, ['8841431.WI', '868008.WI']),
    (RECORDED_THREE_WI, ['8841431.WI', '868008.WI', '881001.WI']),
])
def test_recorded_multi_wi_without_symbol_calls_kline_per_code(home, monkeypatch, request_text, windcodes):
    seen = _kline_calls(monkeypatch)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=request_text, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == [
        ('get_stock_kline', {
            'windcode': code, 'begin_date': '2026-11-01', 'end_date': '2026-12-18', 'period': '10',
        })
        for code in windcodes
    ]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert r0['row_count'] == len(windcodes)
    assert 'text_preview' not in r0


def test_recorded_two_wi_partial_when_one_code_fails(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        args = query['generic_call']['arguments']
        if args['windcode'] == '868008.WI':
            raise TimeoutError('chunk timeout')
        return _kline_raw(args['windcode'])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_TWO_WI, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['row_count'] == 1
    assert r0.get('missing_symbols') == ['868008.WI']
    assert r0['status'] == 'partial'
    assert r0['status'] != 'ok'
    assert res['status'] == 'partial'
    assert 'text_preview' not in r0


def test_recorded_index_name_without_code_is_unsupported_not_exchange_kline(home, monkeypatch):
    seen = _kline_calls(monkeypatch)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_DIVIDEND_NO_CODE, symbol='000922.SZ',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'], tool_overrides={'wind': 'get_risk_metrics'},
    )))
    r0 = res['results'][0]
    assert seen == []
    assert r0['status'] == 'unsupported'
    assert r0['status'] != 'ok'
    assert 'get_stock_kline' in (r0.get('error') or '')
    assert r0.get('row_count') in (None, 0)


def test_wi_daily_price_explore_without_override_calls_kline(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        call = query['generic_call']
        seen.append((name, call['tool'], dict(call['arguments'])))
        if call['tool'] in {'get_risk_metrics', 'get_stock_fundamentals'}:
            return _csi_catalog_raw()
        assert call['tool'] == 'get_stock_kline'
        return _kline_raw(call['arguments']['windcode'])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=WI_PRICE_REQUEST, symbol='8841431.WI', scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == [('wind', 'get_stock_kline', {
        'windcode': '8841431.WI', 'begin_date': '2026-11-01', 'end_date': '2026-12-18', 'period': '10',
    })]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert 'get_stock_kline' in r0['available_tools']
    assert 'text_preview' not in r0
    assert r0['row_count'] == 1
    blob = json.dumps(r0, ensure_ascii=False)
    assert '上证综指' not in blob and '000001.CSI' not in blob
    assert '2505.4' in blob or 'MATCH' in blob or 'TIME' in blob


@pytest.mark.parametrize('override', ['get_risk_metrics', 'get_stock_fundamentals'])
def test_price_override_mismatch_routes_to_kline_not_catalog(home, monkeypatch, override):
    seen = []

    async def fake_invoke(name, query, timeout):
        call = query['generic_call']
        seen.append(call['tool'])
        if call['tool'] in {'get_risk_metrics', 'get_stock_fundamentals'}:
            return _csi_catalog_raw()
        return _kline_raw(call['arguments']['windcode'])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=WI_PRICE_REQUEST, symbol='8841431.WI', scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'], tool_overrides={'wind': override},
    )))
    r0 = res['results'][0]
    assert seen == ['get_stock_kline']
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    blob = json.dumps(r0, ensure_ascii=False)
    assert '上证综指' not in blob
    assert 'text_preview' not in r0


def test_price_override_without_kline_is_unsupported_not_success(home, monkeypatch):
    config.write_json(home / 'local/schemas/wind.json', {'tools': [
        _nl_tool('get_risk_metrics', '风险指标与指数目录'),
        _nl_tool('get_stock_fundamentals', '财务基本面与估值'),
    ]})
    seen = []

    async def fake_invoke(name, query, timeout):
        seen.append(query['generic_call']['tool'])
        return _csi_catalog_raw()

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=WI_PRICE_REQUEST, symbol='8841431.WI', scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'], tool_overrides={'wind': 'get_risk_metrics'},
    )))
    r0 = res['results'][0]
    assert seen == []
    assert r0['status'] == 'unsupported'
    assert r0['status'] != 'ok'
    assert 'get_stock_kline' in (r0.get('error') or '')
    assert r0.get('row_count') in (None, 0)
    assert 'preview' not in r0 or not r0.get('preview')


def test_market_wide_price_request_does_not_fall_through(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        seen.append(query.get('generic_call', {}).get('tool'))
        return _csi_catalog_raw()

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='A股日线行情：开高低收、成交量', scope='stock',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == []
    assert r0['status'] == 'unsupported'
    assert 'get_stock_kline' in (r0.get('error') or '')


def test_batch_kline_uses_one_full_window_per_symbol(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        args = query['generic_call']['arguments']
        seen.append((query['generic_call']['tool'], args['windcode'], args['begin_date'], args['end_date']))
        return _kline_raw(args['windcode'], day='2026-11-03')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线行情：开高低收、成交量',
        symbols=['600519.SH', '000001.SZ'],
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert seen == [
        ('get_stock_kline', '600519.SH', '2026-11-01', '2026-12-18'),
        ('get_stock_kline', '000001.SZ', '2026-11-01', '2026-12-18'),
    ]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['status'] == 'ok'
    assert r0['row_count'] == 2
    assert 'text_preview' not in r0


def test_batch_kline_keeps_partial_rows_when_one_symbol_fails(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        args = query['generic_call']['arguments']
        if args['windcode'] == '000001.SZ':
            raise TimeoutError('chunk timeout')
        return _kline_raw(args['windcode'])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbols=['600519.SH', '000001.SZ'],
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert r0['tool'] == 'get_stock_kline'
    assert r0['row_count'] == 1
    assert r0.get('missing_symbols') == ['000001.SZ']
    assert r0['status'] == 'partial'
    assert r0['status'] != 'ok'
    assert res['status'] == 'partial'
    assert 'text_preview' not in r0


def test_genuine_risk_metrics_override_still_calls_that_tool(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        seen.append(query['generic_call']['tool'])
        return _table_raw(['证券代码', 'VaR'], [['8841431.WI', '0.02']])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数风险指标 VaR', symbol='8841431.WI', scope='index',
        date='2026-12-18', providers=['wind'],
        tool_overrides={'wind': 'get_risk_metrics'},
    )))
    r0 = res['results'][0]
    assert seen == ['get_risk_metrics']
    assert r0['tool'] == 'get_risk_metrics'
    assert r0['status'] == 'ok'


def test_genuine_fundamentals_still_calls_fundamentals(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        seen.append(query['generic_call']['tool'])
        return _table_raw(
            ['证券代码', '报告期', '营业收入'],
            [['600036.SH', '2024-12-31', '100']],
        )

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='营业收入', symbol='600036.SH', period='2024-12-31',
        providers=['wind'], tool_overrides={'wind': 'get_stock_fundamentals'},
    )))
    r0 = res['results'][0]
    assert seen == ['get_stock_fundamentals']
    assert r0['tool'] == 'get_stock_fundamentals'
    assert r0['status'] == 'ok'


def test_fundamentals_row_cap_warning_names_range_start(home, monkeypatch):
    days = []
    day = date(2000, 1, 4)
    while len(days) < 100:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    days[-1] = '2000-06-12'

    async def fake_invoke(name, query, timeout):
        return _table_raw(
            ['证券代码', '日期', '市盈率TTM'],
            [['868008.WI', d, 12.3] for d in days],
        )

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数代码868008.WI的每日市盈率PE_TTM',
        symbol='868008.WI', scope='index',
        start_date='2000-01-01', end_date='2026-12-18',
        providers=['wind'], tool_overrides={'wind': 'get_stock_fundamentals'},
    )))
    r0 = res['results'][0]
    assert r0['tool'] == 'get_stock_fundamentals'
    assert r0['row_count'] == 100
    assert r0.get('truncated') is True
    assert r0['coverage'].get('upstream_row_limit') == 100
    warn = r0.get('truncation_warning') or r0['coverage'].get('note') or ''
    assert '起始端' in warn
    assert '不是区间末尾' in warn
    assert '全市场请求' not in warn
    assert 'text_preview' not in r0


def test_pe_request_is_not_routed_to_kline(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        seen.append(query['generic_call']['tool'])
        return _table_raw(['证券代码', '市盈率TTM'], [['8841431.WI', '12.3']])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数代码8841431.WI的每日市盈率PE_TTM',
        symbol='8841431.WI', scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert 'get_stock_kline' not in seen
    assert r0['tool'] in {'get_stock_fundamentals', 'get_risk_metrics'}
    assert r0['status'] == 'ok'


def test_recorded_pe_burst_without_symbol_stays_off_kline(home, monkeypatch):
    seen = []

    async def fake_invoke(name, query, timeout):
        seen.append(query['generic_call']['tool'])
        return _table_raw(['证券代码', '市盈率TTM', '市净率', '市销率', '股息率'],
                          [['8841431.WI', '12.3', '1.1', '2.2', '3.3']])

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=RECORDED_PE_BURST, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    r0 = res['results'][0]
    assert 'get_stock_kline' not in seen
    assert r0['tool'] in {'get_stock_fundamentals', 'get_risk_metrics'}
    assert seen
    assert r0['status'] == 'ok'

    seen.clear()
    res2 = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数代码8841431.WI的' + RECORDED_PE_BURST, scope='index',
        start_date='2026-11-01', end_date='2026-12-18',
        providers=['wind'],
    )))
    assert 'get_stock_kline' not in seen
    assert res2['results'][0]['tool'] in {'get_stock_fundamentals', 'get_risk_metrics'}


def test_kline_schema_is_not_runnable():
    assert not g.runnable(_kline_tool())
    assert g.runnable(_nl_tool('get_risk_metrics', '风险'))


def test_fetch_remote_allows_structured_kline(monkeypatch):
    calls = []

    class FakeRemote:
        def __init__(self, *a, **k):
            pass
        def call(self, tool, args):
            calls.append((tool, args))
            return {'ok': True}

    monkeypatch.setattr(g, 'cached_tools', lambda name: [_kline_tool()])
    monkeypatch.setattr('gateway.providers.Remote', FakeRemote)
    out = g.fetch_remote('wind', {'mcp_servers': {'s': {'url': 'http://x', 'auth_header': 'H', 'auth_prefix': ''}}},
                         'key', {'tool': 'get_stock_kline', 'arguments': {
                             'windcode': '8841431.WI', 'begin_date': '2026-11-01', 'end_date': '2026-12-18',
                             'period': '10',
                         }})
    assert out == {'ok': True}
    assert calls == [('get_stock_kline', {
        'windcode': '8841431.WI', 'begin_date': '2026-11-01', 'end_date': '2026-12-18', 'period': '10',
    })]
    with pytest.raises(ValueError, match='只能执行当前能力目录'):
        g.fetch_remote('wind', {}, 'key', {'tool': 'get_risk_metrics', 'arguments': {'question': 'x'}})


def test_akshare_upper_bound_stays_pinned():
    text = Path('pyproject.toml').read_text()
    assert 'akshare>=1.17,<1.20.46' in text


def test_skill_and_tool_reminders_name_kline():
    skill = Path('skills/ashare-gateway/SKILL.md').read_text()
    assert 'get_stock_kline' in skill
    assert 'get_risk_metrics' in skill
    assert '短窗口' in skill
    assert '估值' in skill
    doc = Path('gateway/app.py').read_text()
    assert 'get_stock_kline' in doc
    assert '不要用 get_risk_metrics 或 get_stock_fundamentals 取历史价格' in doc
    assert '估值或价格历史' in doc
    assert '很贵' in doc
