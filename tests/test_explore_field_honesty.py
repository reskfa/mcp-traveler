"""explore_field must not hide dropped metrics or treat Wind quota/QPS as no_data."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from gateway import config, core, dictionary, explorer
from gateway.coverage import coverage, requested_explore_fields
from gateway.app import app


# Column names copied from the 2026-12-20 TDX probe (exp_d6d01a9a91b748e1):
# request asked for 成交金额 and 换手率, but the wide table only returned OHLC + 成交量.
TDX_DROPPED_COLUMNS = [
    'market', 'code', 'sec_name',
    '开盘价(算术平均)(交易日:20261210)', '开盘价(算术平均)(交易日:20261218)',
    '收盘价(算术平均)(交易日:20261210)', '收盘价(算术平均)(交易日:20261218)',
    '最高价(算术平均)(交易日:20261210)', '最高价(算术平均)(交易日:20261218)',
    '最低价(算术平均)(交易日:20261210)', '最低价(算术平均)(交易日:20261218)',
    '成交量(合计)(交易日:20261210)', '成交量(合计)(交易日:20261218)',
]
TDX_DROPPED_ROW = [
    1, '880823', '通达信风格-微盘股',
    '10.9668', '11.3138', '11.14', '11.14',
    '11.2719', '11.4975', '10.8229', '11.0199',
    '1927377072', '2103841205',
]

# Split request exp_71f15be799ad4aea actually returned amount + turnover.
TDX_AMOUNT_COLUMNS = [
    'market', 'code', 'sec_name',
    '成交金额(合计)(交易日:20261210)', '成交金额(合计)(交易日:20261218)',
    '换手率(整体法)(交易日:20261210)', '换手率(整体法)(交易日:20261218)',
]
TDX_AMOUNT_ROW = [
    1, '880823', '通达信风格-微盘股',
    '13110486745', '12691838711', '2.21', '2.31',
]

TDX_MULTI_REQUEST = '880823微盘股指数日线行情：开盘价、收盘价、最高价、最低价、成交量、成交金额、换手率'
WIND_QPS = '上游工具执行失败：原因：每秒请求频率（QPS）超过限制。建议：降低调用频率。'
WIND_QUOTA = '上游工具执行失败：原因：账户积分余额不足。建议：充值后再试。'
WIND_ABNORMAL = '上游工具执行失败：原因：短时间内异常调用次数过多，当前请求暂时受限。建议：立即停止自动重试。'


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
    wind_tools = [
        {
            'name': 'get_risk_metrics',
            'description': 'A股行情与指标查询',
            'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': {'question': {'type': 'string'}}, 'required': ['question']},
        },
        {
            'name': 'get_stock_kline',
            'description': 'K线行情',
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
        },
    ]
    config.write_json(schemas_dir / 'wind.json', {'tools': wind_tools})
    for prov, tool_name, param_key in [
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


def _table_raw(columns, row):
    return {'content': [{'type': 'text', 'text': json.dumps({
        'data': {
            'columns': [{'name': name} for name in columns],
            'rows': [row],
        }
    })}]}


def test_requested_explore_fields_from_tdx_probe_wording():
    names = requested_explore_fields(TDX_MULTI_REQUEST)
    assert names == ['开盘价', '收盘价', '最高价', '最低价', '成交量', '成交金额', '换手率']
    amount_only = requested_explore_fields('880823微盘股指数每日成交金额、换手率')
    assert amount_only == ['成交金额', '换手率']
    assert requested_explore_fields('880823微盘股指数每日成交额、换手率') == ['成交金额', '换手率']


def test_tdx_wide_table_marks_dropped_amount_and_turnover():
    rows = [dict(zip(TDX_DROPPED_COLUMNS, TDX_DROPPED_ROW))]
    q = explorer._coverage_query(explorer.ExploreFieldRequest(
        request=TDX_MULTI_REQUEST, symbol='880823.BJ', scope='stock',
        start_date='2026-12-10', end_date='2026-12-18', providers=['tdx'],
    ), 'tdx')
    assert '成交金额' in q['fields'] and '换手率' in q['fields']
    cov = coverage({}, rows, query=q)
    assert '成交金额' in cov['empty_requested_fields']
    assert '换手率' in cov['empty_requested_fields']
    assert '开盘价' not in cov['empty_requested_fields']
    assert '收盘价' not in cov['empty_requested_fields']
    assert '成交量' not in cov['empty_requested_fields']
    # Shared coverage() must not flip to partial just because extras are empty.
    assert cov['status'] == 'not_verified'
    assert '不能视为完整取数' not in (cov.get('note') or '')
    annotated = explorer._annotate_explore_coverage(cov, rows)
    assert annotated is not cov
    assert cov['status'] == 'not_verified'
    assert annotated['status'] == 'partial'
    assert '成交金额' in annotated['note'] and '换手率' in annotated['note']


def test_tdx_wide_table_amount_turnover_is_complete():
    rows = [dict(zip(TDX_AMOUNT_COLUMNS, TDX_AMOUNT_ROW))]
    q = explorer._coverage_query(explorer.ExploreFieldRequest(
        request='880823微盘股指数每日成交金额、换手率', symbol='880823.BJ',
        scope='stock', start_date='2026-12-10', end_date='2026-12-18', providers=['tdx'],
    ), 'tdx')
    cov = coverage({}, rows, query=q)
    assert cov.get('empty_requested_fields') == []


def test_tdx_multifield_drop_is_partial_not_success(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        assert name == 'tdx'
        return _table_raw(TDX_DROPPED_COLUMNS, TDX_DROPPED_ROW)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=TDX_MULTI_REQUEST, symbol='880823.BJ', scope='stock',
        start_date='2026-12-10', end_date='2026-12-18', providers=['tdx'],
    )))
    r0 = res['results'][0]
    assert res['status'] == 'partial'
    assert r0['status'] == 'partial'
    assert r0['status'] != 'ok'
    missing = r0['coverage']['empty_requested_fields']
    assert '成交金额' in missing and '换手率' in missing
    assert '成交量' not in missing
    assert r0['coverage']['status'] == 'partial'
    assert '成交金额' in (r0['coverage'].get('note') or '')
    columns = r0['columns']
    assert any('开盘价' in c for c in columns)
    assert any('成交量' in c for c in columns)
    assert not any('成交金额' in c for c in columns)
    assert not any('换手率' in c for c in columns)
    assert 'text_preview' not in r0
    assert res.get('ok_providers') == []
    assert res.get('partial_providers') == ['tdx']


def test_shared_coverage_empty_open_turnover_keeps_prechange_status():
    data = [{
        'symbol': '000001.SZ', 'date': '2026-12-10',
        'close': 10.5, 'open': None, 'turnover_rate': None,
    }]
    q = {
        'dataset': 'daily_prices', 'symbol': '000001.SZ',
        'fields': ['open', 'close', 'turnover_rate'],
        'start_date': '2026-12-10', 'end_date': '2026-12-10', 'frequency': 'daily',
    }
    cov = coverage([{'provider': 'tushare'}], data, query=q)
    assert cov['status'] == 'not_verified'
    assert cov.get('truncated') is not True
    assert 'open' in cov['empty_requested_fields']
    assert 'turnover_rate' in cov['empty_requested_fields']
    assert 'close' not in cov['empty_requested_fields']
    assert '不能视为完整取数' not in (cov.get('note') or '')
    missing = core.missing_fields(q['fields'], data, q['dataset'])
    complete = not missing and cov['status'] not in {'partial', 'empty'} and not cov.get('truncated')
    assert missing == ['open', 'turnover_rate']
    assert complete is False


def test_query_data_empty_open_turnover_does_not_mark_coverage_partial(home, monkeypatch):
    async def fake(name, q, timeout):
        return {'data': [{
            'symbol': '000001.SZ', 'date': '2026-12-10',
            'close': 10.5, 'open': None, 'turnover_rate': None,
        }], 'raw': {}}

    monkeypatch.setattr(core, 'invoke', fake)
    r = asyncio.run(core.query(core.Query(
        dataset='daily_prices', symbol='000001.SZ',
        start_date='2026-12-10', end_date='2026-12-10',
        fields=['open', 'close', 'turnover_rate'], provider='tushare',
    )))
    assert r['coverage']['status'] == 'not_verified'
    assert r['coverage']['status'] != 'partial'
    assert 'open' in r['coverage']['empty_requested_fields']
    assert 'turnover_rate' in r['coverage']['empty_requested_fields']
    assert 'close' not in r['coverage']['empty_requested_fields']
    assert r['complete'] is False
    assert sorted(r['missing_fields']) == ['open', 'turnover_rate']


def test_tdx_split_amount_turnover_stays_success(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return _table_raw(TDX_AMOUNT_COLUMNS, TDX_AMOUNT_ROW)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='880823微盘股指数每日成交金额、换手率', symbol='880823.BJ',
        scope='stock', start_date='2026-12-10', end_date='2026-12-18', providers=['tdx'],
    )))
    r0 = res['results'][0]
    assert res['status'] == 'success'
    assert r0['status'] == 'ok'
    assert r0['coverage']['empty_requested_fields'] == []
    assert any('成交金额' in c for c in r0['columns'])
    assert any('换手率' in c for c in r0['columns'])
    assert 'text_preview' not in r0


@pytest.mark.parametrize('message,code,needle', [
    (WIND_QPS, 'rate_limited', '每秒请求频率'),
    (WIND_QUOTA, 'quota_exceeded', '积分余额不足'),
    (WIND_ABNORMAL, 'abnormal_call_limited', '异常调用次数过多'),
])
def test_wind_limit_errors_are_not_no_data(home, monkeypatch, message, code, needle):
    async def fake_invoke(name, query, timeout):
        raise RuntimeError(message)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数代码8841431.WI的日线行情：开盘价、收盘价、最高价、最低价、成交量、成交额、换手率',
        symbol='600519.SH', scope='stock',
        start_date='2024-01-01', end_date='2024-06-30',
        providers=['wind'], tool_overrides={'wind': 'get_risk_metrics'},
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'error'
    assert r0['error_code'] == code
    assert needle in (r0.get('error') or '')
    assert res['status'] == 'error'
    assert res['status'] != 'no_data'
    assert res['error_code'] == code
    assert r0.get('row_count') in (None, 0)
    assert 'text_preview' not in r0


def test_wind_quota_in_body_is_error_not_empty_table(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return {'content': [{'type': 'text', 'text': WIND_QUOTA}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数代码8841431.WI的每日市盈率PE_TTM',
        symbol='600519.SH', scope='stock',
        start_date='2024-01-01', end_date='2024-06-30',
        providers=['wind'], tool_overrides={'wind': 'get_risk_metrics'},
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'error'
    assert r0['status'] != 'empty'
    assert r0['error_code'] == 'quota_exceeded'
    assert '积分余额不足' in (r0.get('error') or '')
    assert res['status'] == 'error'
    assert res['status'] != 'no_data'
    assert 'text_preview' not in r0


def test_genuine_empty_stays_no_data(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        return {'content': [{'type': 'text', 'text': json.dumps({
            'data': {'columns': [{'name': 'date'}, {'name': 'close'}], 'rows': []}
        })}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='日线收盘价', symbol='000001.SZ', scope='stock',
        start_date='2026-12-10', end_date='2026-12-18', providers=['tdx'],
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'empty'
    assert r0['row_count'] == 0
    assert res['status'] == 'no_data'
    assert 'error_code' not in res
    assert 'error_code' not in r0


def test_generic_upstream_error_still_no_data(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        raise RuntimeError('HTTP error: 400 \nResponse: {"detail":"未找到相关的实体"}')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request=TDX_MULTI_REQUEST, symbol='880823.BJ', scope='stock',
        start_date='2026-12-10', end_date='2026-12-18', providers=['tdx'],
    )))
    r0 = res['results'][0]
    assert r0['status'] == 'error'
    assert 'error_code' not in r0
    assert res['status'] == 'no_data'


def test_wind_row_cap_truncation_keeps_top_level_success(home, monkeypatch):
    rows = [
        {'symbol': '8841431.WI', 'date': f'2024-01-{(i % 28) + 1:02d}', 'close': 1000 + i,
         'open': 999 + i, 'high': 1001 + i, 'low': 998 + i, 'volume': 1, 'amount': 2}
        for i in range(100)
    ]
    rows[-1]['date'] = '2024-04-01'

    async def fake_invoke(name, query, timeout):
        return {'content': [{'type': 'text', 'text': json.dumps({
            'data': {
                'columns': [{'name': k} for k in rows[0]],
                'rows': [[r[k] for k in rows[0]] for r in rows],
            }
        })}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='指数代码8841431.WI的日线行情：开盘价、收盘价',
        symbol='600519.SH', scope='stock',
        start_date='2024-01-01', end_date='2026-12-18',
        providers=['wind'], tool_overrides={'wind': 'get_risk_metrics'},
    )))
    r0 = res['results'][0]
    assert r0['tool'] == 'get_stock_kline'
    assert res['status'] == 'success'
    assert r0['status'] == 'ok'
    assert r0['truncated'] is True
    assert r0['coverage'].get('truncated') is True
    assert r0['coverage'].get('range_mismatch') is True
    assert r0['row_count'] == 100
    assert 'text_preview' not in r0


def test_classify_upstream_limit_error_matches_recorded_wording():
    assert explorer.classify_upstream_limit_error(WIND_QPS) == 'rate_limited'
    assert explorer.classify_upstream_limit_error(WIND_QUOTA) == 'quota_exceeded'
    assert explorer.classify_upstream_limit_error(WIND_ABNORMAL) == 'abnormal_call_limited'
    assert explorer.classify_upstream_limit_error('HTTP error: 400 未找到相关的实体') is None
    assert explorer.classify_upstream_limit_error('') is None
