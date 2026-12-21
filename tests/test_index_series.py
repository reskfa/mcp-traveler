"""CSI index identity, truncation/frequency honesty, and cloned first-row handling."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, timedelta

import pandas as pd
import pytest

from gateway import config, core, explorer, generic_data as g, market as m, market_provider as mp, panel
from gateway.acquisition import acquire, context, execute_recipe
from gateway.app import app
from gateway.coverage import coverage
from gateway.index_series import (
    adapt_index_recipe,
    drop_cloned_index_base_row,
    filter_rows_to_symbol,
    identity_conflict,
    infer_series_frequency,
)
from gateway.sdk_catalog import search_sdk_candidates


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
        'global_route': ['tushare', 'akshare', 'wind', 'choice'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'min_request_interval_seconds': 0, 'max_concurrency': 4,
                   'per_provider_concurrency': 2, 'max_elapsed_seconds': 30},
    }
    config.write_json(tmp_path / 'config.json', settings)
    (tmp_path / '.env').write_text('')
    return tmp_path


def test_normalize_symbol_keeps_csi_and_does_not_rewrite_to_exchange():
    assert mp.normalize_symbol('000922.CSI') == '000922.CSI'
    assert mp.normalize_symbol('000922.csi') == '000922.CSI'
    assert mp.normalize_symbol('中证红利 000922.CSI') == '000922.CSI'
    assert mp.normalize_symbol('932000.CSI') == '932000.CSI'
    assert mp.normalize_symbol('000922.CSI') != '000922.SZ'
    assert mp.normalize_symbol('932000.CSI') != '932000.SH'
    assert mp.normalize_symbol('000922.FOO') is None
    assert mp.is_index_symbol('000922.CSI')
    assert mp.is_index_symbol('000688.SH')
    assert mp.is_index_symbol('399006.SZ')
    assert not mp.is_index_symbol('000922.SZ')
    assert not mp.is_index_symbol('000001.SZ')
    assert not mp.is_index_symbol('000688.SZ')
    assert not mp.is_index_symbol('688256.SH')
    assert not mp.is_index_symbol('399006.SH')
    assert mp.coerce_symbol_to_requested('000922', ['000922.CSI']) == '000922.CSI'
    assert mp.coerce_symbol_to_requested('000922.CSI', ['000922.SZ']) == '000922.CSI'
    assert mp.coerce_symbol_to_requested('000922.SH', ['000922.CSI']) == '000922.CSI'
    assert mp.coerce_symbol_to_requested('000922.SZ', ['000922.CSI']) == '000922.SZ'
    assert mp.coerce_symbol_to_requested('000922', ['000922.CSI', '000922.SZ']) == '000922.SZ'
    assert mp.normalize_symbol('700050.TI') == '700050.TI'
    assert mp.normalize_symbol('700050B.TI') == '700050B.TI'
    assert mp.normalize_symbol('801813.SI') == '801813.SI'
    assert mp.normalize_symbol('801813.SWI') == '801813.SWI'
    assert mp.normalize_symbol('861520.EI') == '861520.EI'
    assert mp.normalize_symbol('980202.CNI') == '980202.CNI'
    assert mp.normalize_symbol('700050.TI') != '700050.SH'
    assert mp.normalize_symbol('700050.TI') != '700050.CSI'
    assert mp.is_index_symbol('700050.TI')
    assert mp.is_index_symbol('700050B.TI')
    assert mp.is_index_symbol('801813.SWI')
    assert not mp.is_index_symbol('700050.SZ')
    assert mp.coerce_symbol_to_requested('801813.SI', ['801813.SWI']) == '801813.SI'
    assert mp.coerce_symbol_to_requested('700050B.TI', ['700050.TI']) == '700050B.TI'


def test_normalize_symbol_stock_etf_cb_unchanged():
    assert mp.normalize_symbol('600519.SH') == '600519.SH'
    assert mp.normalize_symbol('000001.SZ') == '000001.SZ'
    assert mp.normalize_symbol('920000.BJ') == '920000.BJ'
    assert mp.normalize_symbol('113050.SH') == '113050.SH'
    assert mp.normalize_symbol('123157.SZ') == '123157.SZ'
    assert mp.normalize_symbol('510300.SH') == '510300.SH'
    assert mp.normalize_symbol('159915.SZ') == '159915.SZ'
    assert mp.normalize_symbol('000001') == '000001.SZ'
    assert mp.normalize_symbol('600519') == '600519.SH'
    assert mp.normalize_symbol('113050') == '113050.SH'
    assert mp.normalize_symbol('T600018.SH') == 'T600018.SH'
    assert mp.normalize_symbol('600519.XSHG') == '600519.SH'


def test_query_daily_prices_accepts_csi_and_stock_only_validators_stay_tight():
    q = core.Query(dataset='daily_prices', symbol='000922.CSI', start_date='2005-01-01', end_date='2026-12-07')
    assert q.symbol == '000922.CSI'
    with pytest.raises(ValueError, match='仅支持 daily_prices'):
        core.Query(dataset='financials', symbol='000922.CSI', period='2024-12-31')
    with pytest.raises(ValueError, match='仅支持 daily_prices'):
        core.Query(dataset='valuations', symbol='932000.CSI')
    with pytest.raises(ValueError, match='不接受复权'):
        core.Query(dataset='daily_prices', symbol='000922.CSI', start_date='2005-01-01', end_date='2026-12-07', adjust='qfq')
    core.Query(dataset='daily_prices', symbol='600519.SH', start_date='2025-11-03', end_date='2025-11-05')
    core.Query(dataset='daily_prices', symbol='000688.SH', start_date='2026-12-01', end_date='2026-12-11')
    core.Query(dataset='daily_prices', symbol='399006.SZ', start_date='2026-12-01', end_date='2026-12-11')
    with pytest.raises(ValueError, match='不接受复权'):
        core.Query(dataset='daily_prices', symbol='000688.SH', start_date='2026-12-01', end_date='2026-12-11', adjust='qfq')


def test_market_and_panel_index_scope_accepts_csi_stock_scope_rejects():
    with pytest.raises(ValueError, match='scope=index'):
        m.MarketDailyRequest(scope='stock', start_date='2026-01-01', end_date='2026-01-05', symbols=['000922.CSI'])
    with pytest.raises(ValueError, match='scope=index'):
        panel.TimeSeriesRequest(scope='stock', start_date='2026-01-01', end_date='2026-01-05', symbols=['932000.CSI'])
    req = m.MarketDailyRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05',
                               symbols=['000922.CSI', '932000.CSI'])
    assert req.symbols == ['000922.CSI', '932000.CSI']
    ts = panel.TimeSeriesRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05',
                                 symbols=['000922.CSI'])
    assert ts.symbols == ['000922.CSI']
    with pytest.raises(ValueError, match='显式提供 symbols'):
        m.MarketDailyRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05')
    with pytest.raises(ValueError, match='没有全市场名单'):
        m.MarketUniverseRequest(scope='index')
    with pytest.raises(ValueError, match='格式不正确'):
        m.MarketDailyRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05', symbols=['000922.SZ'])
    with pytest.raises(ValueError, match='格式不正确'):
        m.MarketDailyRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05', symbols=['000001.SZ'])
    with pytest.raises(ValueError, match='格式不正确'):
        m.MarketDailyRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05', symbols=['688256.SH'])
    exch = m.MarketDailyRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05',
                                symbols=['000688.SH', '399006.SZ'])
    assert exch.symbols == ['000688.SH', '399006.SZ']
    ts_ex = panel.TimeSeriesRequest(scope='index', start_date='2026-01-01', end_date='2026-01-05',
                                    symbols=['000688.SH'])
    assert ts_ex.symbols == ['000688.SH']


def test_explore_field_keeps_csi_and_infers_index_scope():
    req = explorer.ExploreFieldRequest(request='中证红利指数日线', symbol='000922.CSI',
                                       start_date='2005-01-01', end_date='2026-12-07')
    assert req.symbol == '000922.CSI'
    assert req.scope == 'index'
    req2 = explorer.ExploreFieldRequest(request='中证2000', symbol='932000.CSI',
                                        start_date='2013-12-31', end_date='2026-12-07')
    assert req2.symbol == '932000.CSI' and req2.scope == 'index'
    stock = explorer.ExploreFieldRequest(request='收盘价', symbol='000922.SZ',
                                         start_date='2026-01-01', end_date='2026-01-05')
    assert stock.symbol == '000922.SZ' and stock.scope == 'stock'
    sh_idx = explorer.ExploreFieldRequest(request='科创50日线', symbol='000688.SH',
                                          start_date='2026-12-01', end_date='2026-12-11')
    assert sh_idx.symbol == '000688.SH' and sh_idx.scope == 'index'
    sz_idx = explorer.ExploreFieldRequest(request='创业板指日线', symbol='399006.SZ',
                                          start_date='2026-12-01', end_date='2026-12-11')
    assert sz_idx.symbol == '399006.SZ' and sz_idx.scope == 'index'
    bank = explorer.ExploreFieldRequest(request='收盘价', symbol='000001.SZ',
                                        start_date='2026-12-01', end_date='2026-12-11')
    assert bank.symbol == '000001.SZ' and bank.scope == 'stock'
    with pytest.raises(ValueError, match='不能混用'):
        explorer.ExploreFieldRequest(request='日线', symbols=['000922.CSI', '000922.SZ'],
                                     start_date='2026-01-01', end_date='2026-01-05')
    prompt = explorer._build_mcp_prompt(req, provider='wind')
    assert '000922.CSI' in prompt
    assert '000922.SZ' not in prompt
    assert '.CSI' in prompt


def test_identity_conflict_does_not_mix_csi_and_stock():
    rows = [
        {'证券代码': '000922.CSI', 'date': '2024-01-02', 'close': 5123.4, '指数中文全称': '中证红利指数'},
        {'证券代码': '000922.SZ', 'date': '2024-01-02', 'close': 12.3, '证券简称': '佳电股份'},
    ]
    conflict = identity_conflict('000922.CSI', rows)
    assert conflict
    assert '000922.SZ' in conflict['conflicting_symbols']
    assert '佳电股份' in conflict['note']
    kept, dropped = filter_rows_to_symbol(rows, '000922.CSI')
    assert [r['证券代码'] for r in kept] == ['000922.CSI']
    assert [r['证券代码'] for r in dropped] == ['000922.SZ']
    assert identity_conflict('600519.SH', [{'证券代码': '600519.SH', 'date': '2024-01-02'}]) is None
    assert identity_conflict('000922.CSI', [{'证券代码': '000922.SH', '指数中文全称': '中证红利指数'}]) is None
    assert identity_conflict('000922.CSI', [{'指数代码': '000922.CSI', '代码': '000922', '指数中文全称': '中证红利指数'}]) is None
    kept_alias, dropped_alias = filter_rows_to_symbol(
        [{'证券代码': '000922.SH', 'date': '2024-01-02', 'close': 5000}], '000922.CSI')
    assert dropped_alias == []
    from gateway.index_series import align_index_identities
    aligned, conflict = align_index_identities(
        [{'证券代码': '000922.SH', '指数中文全称': '中证红利指数', 'date': '2024-01-02'}], '000922.CSI')
    assert conflict is None and aligned[0]['证券代码'] == '000922.CSI'


def test_row_cap_warning_says_returned_rows_are_range_start():
    data = [{'symbol': '868008.WI', 'date': (date(2000, 1, 4) + timedelta(days=i)).isoformat(),
             'pe_ttm': 20 + i * 0.01} for i in range(100)]
    data[-1]['date'] = '2000-06-12'
    q = {'dataset': 'valuations', 'provider': 'wind', 'symbol': '868008.WI',
         'start_date': '2000-01-01', 'end_date': '2026-12-18', 'fields': ['pe_ttm'], 'frequency': 'daily'}
    cov = coverage([{'provider': 'wind'}], data, query=q)
    assert cov.get('truncated') is True
    assert cov.get('upstream_row_limit') == 100
    assert cov['actual_range']['start_date'] == '2000-01-04'
    assert cov['actual_range']['end_date'] == '2000-06-12'
    assert '起始端' in cov['note']
    assert '不是区间末尾' in cov['note']


def test_wind_index_window_marked_truncated_without_swallowing_failed_chunk():
    data = [{'symbol': '932000.CSI', 'date': (date(2013, 12, 31) + timedelta(days=i)).isoformat(),
             'close': 1000 + i} for i in range(100)]
    data[-1]['date'] = '2014-05-30'
    q = {'dataset': 'daily_prices', 'provider': 'wind', 'symbol': '932000.CSI',
         'start_date': '2013-12-31', 'end_date': '2026-12-07', 'fields': ['close'], 'frequency': 'daily'}
    cov = coverage([{'provider': 'wind'}], data, query=q)
    assert cov['requested_range'] == {'start_date': '2013-12-31', 'end_date': '2026-12-07'}
    assert cov['actual_range']['end_date'] == '2014-05-30'
    assert cov.get('truncated') is True
    assert cov.get('upstream_row_limit') == 100
    assert cov['range_mismatch'] is True

    failed = coverage(
        [{'_coverage_hints': {'failed_windows': [{'provider': 'wind', 'start_date': '2014-06-01',
                                                  'end_date': '2014-06-30', 'status': 'error', 'error': 'timeout'}],
                              'truncated': True}}],
        data, query=q)
    assert failed.get('truncated') is True
    assert failed.get('failed_windows')
    assert failed.get('upstream_row_limit') is None


def test_choice_frequency_downgrade_and_empty_close_are_explicit():
    rows = [{'symbol': '000922.CSI', 'date': f'{year}-12-31', 'close': None, 'volume': 1,
             'frequency': 'monthly'} for year in range(2005, 2027)]
    q = {'dataset': 'daily_prices', 'provider': 'choice', 'symbol': '000922.CSI',
         'start_date': '2005-01-01', 'end_date': '2026-12-07', 'fields': ['close'], 'frequency': 'daily'}
    cov = coverage([{'_coverage_hints': {'truncated': False}}], rows, query=q)
    assert cov.get('frequency_downgraded') is True
    assert cov.get('observed_frequency') == 'monthly'
    assert 'close' in cov['empty_requested_fields']
    assert '不能视为已取到日度收盘价' in cov['note']
    assert '不能当作完整日线' in cov['note']
    assert cov.get('upstream_row_limit') is None
    assert infer_series_frequency(rows) == 'monthly'


def test_akshare_cloned_holiday_first_row_dropped():
    rows = [
        {'date': '2005-01-01', 'open': 1000, 'high': 1000, 'low': 1000, 'close': 1000, 'volume': 0},
        {'date': '2005-01-04', 'open': 1000, 'high': 1000, 'low': 1000, 'close': 1000, 'volume': 0},
        {'date': '2005-01-05', 'open': 1001, 'high': 1002, 'low': 999, 'close': 1001, 'volume': 10},
    ]
    kept, meta = drop_cloned_index_base_row(rows)
    assert meta and meta['dropped_date'] == '2005-01-01'
    assert [r['date'] for r in kept] == ['2005-01-04', '2005-01-05']

    cs2000 = [
        {'date': '2013-01-01', 'open': 1000, 'high': 1000, 'low': 1000, 'close': 1000, 'volume': 0},
        {'date': '2013-12-31', 'open': 1000, 'high': 1000, 'low': 1000, 'close': 1000, 'volume': 0},
        {'date': '2014-01-02', 'open': 1001, 'high': 1002, 'low': 999, 'close': 1001, 'volume': 10},
    ]
    kept2, meta2 = drop_cloned_index_base_row(cs2000)
    assert meta2['dropped_date'] == '2013-01-01'
    assert kept2[0]['date'] == '2013-12-31'
    empty_close = [
        {'date': '2005-12-30', 'close': None},
        {'date': '2006-12-29', 'close': None},
    ]
    kept3, meta3 = drop_cloned_index_base_row(empty_close)
    assert meta3 is None and len(kept3) == 2


def test_adapt_index_recipe_swaps_stock_transports():
    q = {'symbol': '000922.CSI', 'dataset': 'daily_prices'}
    assert adapt_index_recipe({'method': 'daily', 'adjustment': {'method': 'adj_factor'}}, q)['method'] == 'index_daily'
    assert 'adjustment' not in adapt_index_recipe({'method': 'daily', 'adjustment': {}}, q)
    ak = adapt_index_recipe({'method': 'stock_zh_a_hist', 'params': {'symbol': '$code'}, 'fallback': 'ak_daily_sina'}, q)
    assert ak['method'] == 'index_hist_csindex' and ak.get('fallback') is None
    stock_q = {'symbol': '000922.SZ', 'dataset': 'daily_prices'}
    assert adapt_index_recipe({'method': 'daily'}, stock_q)['method'] == 'daily'
    sh_index = {'symbol': '000688.SH', 'dataset': 'daily_prices'}
    assert adapt_index_recipe({'method': 'daily', 'adjustment': {'method': 'adj_factor'}}, sh_index)['method'] == 'index_daily'
    sz_index = {'symbol': '399006.SZ', 'dataset': 'daily_prices'}
    assert adapt_index_recipe({'method': 'daily'}, sz_index)['method'] == 'index_daily'
    star_stock = {'symbol': '688256.SH', 'dataset': 'daily_prices'}
    assert adapt_index_recipe({'method': 'daily'}, star_stock)['method'] == 'daily'


def test_context_does_not_require_exchange_market_code_for_csi():
    ctx = context({'symbol': '000922.CSI', 'adjust': 'none', 'start_date': '2024-01-01', 'end_date': '2024-01-05',
                   'dataset': 'daily_prices'}, {'params': {}}, {})
    assert ctx['code'] == '000922' and ctx['market'] == 'CSI'
    assert ctx['market_code'] == ''
    stock = context({'symbol': '600519.SH', 'adjust': 'none', 'start_date': '2024-01-01', 'end_date': '2024-01-05',
                     'dataset': 'daily_prices'}, {'params': {}}, {})
    assert stock['market_code'] == '1' and stock['sina_symbol'] == 'sh600519'


def test_akshare_index_hist_drops_clone_and_keeps_csi_symbol():
    class SDK:
        def index_hist_csindex(self, **kwargs):
            assert kwargs['symbol'] == '000922'
            return pd.DataFrame([
                {'日期': '2005-01-01', '开盘': 1000, '最高': 1000, '最低': 1000, '收盘': 1000, '成交量': 0, '指数代码': '000922.CSI', '指数中文全称': '中证红利指数'},
                {'日期': '2005-01-04', '开盘': 1000, '最高': 1000, '最低': 1000, '收盘': 1000, '成交量': 0, '指数代码': '000922.CSI', '指数中文全称': '中证红利指数'},
                {'日期': '2005-01-05', '开盘': 1001, '最高': 1002, '最低': 999, '收盘': 1001, '成交量': 10, '指数代码': '000922.CSI', '指数中文全称': '中证红利指数'},
            ])

    recipe = {'provider': 'akshare', 'dataset': 'daily_prices', 'kind': 'sdk', 'method': 'stock_zh_a_hist',
              'params': {'symbol': '$code'}, 'fallback': 'ak_daily_sina'}
    bindings = {'open': {'columns': ['开盘', 'open']}, 'high': {'columns': ['最高', 'high']},
                'low': {'columns': ['最低', 'low']}, 'close': {'columns': ['收盘', 'close']},
                'volume': {'columns': ['成交量', 'volume']}}
    q = {'dataset': 'daily_prices', 'symbol': '000922.CSI', 'start_date': '2005-01-01', 'end_date': '2005-01-05',
         'adjust': 'none', 'fields': ['open', 'high', 'low', 'close', 'volume']}
    data, raw = execute_recipe('ak_daily', recipe, bindings, q, SDK(), None)
    assert [r['date'] for r in data] == ['2005-01-04', '2005-01-05']
    assert all(r['symbol'] == '000922.CSI' for r in data)

    class SHAliasSDK:
        def index_hist_csindex(self, **kwargs):
            return pd.DataFrame([
                {'日期': '2005-01-04', '开盘': 1000, '最高': 1000, '最低': 1000, '收盘': 1000, '成交量': 0,
                 '指数代码': '000922.SH', '指数中文全称': '中证红利指数'},
                {'日期': '2005-01-05', '开盘': 1001, '最高': 1002, '最低': 999, '收盘': 1001, '成交量': 10,
                 '指数代码': '000922.SH', '指数中文全称': '中证红利指数'},
            ])
        def stock_zh_a_daily(self, **kwargs):
            raise AssertionError('CSI must not fall back to sina stock daily')

    from gateway.acquisition import acquire
    q2 = {**q, 'fields': ['open', 'high', 'low', 'close', 'volume']}
    got = acquire('akshare', q2, sdk=SHAliasSDK())
    assert [r['symbol'] for r in got['data']] == ['000922.CSI', '000922.CSI']
    assert [r['date'] for r in got['data']] == ['2005-01-04', '2005-01-05']
    hints = next(item for item in raw if isinstance(item, dict) and item.get('_coverage_hints'))
    assert hints['_coverage_hints']['cloned_base_row_dropped'] is True


def test_sdk_explore_attaches_coverage_and_keeps_csi(home, monkeypatch):
    async def fake_invoke(name, query, timeout):
        rows = [
            {'日期': '2013-01-01', '开盘': 1000, '收盘': 1000, '指数代码': '932000.CSI', '指数中文全称': '中证2000指数'},
            {'日期': '2013-12-31', '开盘': 1000, '收盘': 1000, '指数代码': '932000.CSI', '指数中文全称': '中证2000指数'},
            {'日期': '2014-01-02', '开盘': 1001, '收盘': 1002, '指数代码': '932000.CSI', '指数中文全称': '中证2000指数'},
        ]
        return {'rows': rows, 'columns': list(rows[0]), 'row_count': 3}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(explorer.explore_field(explorer.ExploreFieldRequest(
        request='中证2000指数日线收盘价', symbol='932000.CSI',
        start_date='2013-01-01', end_date='2026-12-07',
        providers=['akshare'], tool_overrides={'akshare': 'index_hist_csindex'},
    )))
    assert res['request']['symbol'] == '932000.CSI'
    r0 = res['results'][0]
    assert r0['status'] == 'ok'
    assert r0.get('queried_symbol') == '932000.CSI'
    assert r0.get('actual_name') == '中证2000指数'
    assert 'coverage' in r0
    assert r0['coverage']['requested_range']['end_date'] == '2026-12-07'
    assert r0['coverage'].get('cloned_base_row_dropped') is True
    dates = [row.get('日期') or row.get('date') for row in r0['preview']]
    assert '2013-01-01' not in dates
    assert r0['truncated'] is True or r0['coverage'].get('range_mismatch') is True


def test_search_capabilities_news_hint_when_no_corpus(home, monkeypatch):
    async def fake_invoke(*args, **kwargs):
        raise RuntimeError('offline')
    monkeypatch.setattr(core, 'invoke', fake_invoke)

    async def check():
        r = await g.search_capabilities('证监会 严监管 政策 新闻 资讯 公告', query_scope='security')
        assert r['results'] == [] or r.get('news_corpus') == 'none'
        assert r['external_search_recommended'] is True
        assert r.get('news_corpus') == 'none'
        assert '没有证监会政策' in r['note']
        assert '不是对真实新闻语料的成功检索' in r['note']
    asyncio.run(check())


def test_sdk_catalog_prefers_index_apis_for_csi_scope():
    hits = search_sdk_candidates('tushare', '指数日线行情收盘价', scope='index', limit=5)
    assert hits
    assert hits[0]['api_name'] in {'index_daily', 'index_dailybasic'}


def test_tushare_index_daily_empty_is_empty_not_invented(home):
    class SDK:
        def index_daily(self, **kwargs):
            assert kwargs['ts_code'] == '000300.SH' or kwargs.get('ts_code')
            return pd.DataFrame([])

    q = core.Query(dataset='daily_prices', symbol='000922.CSI', start_date='2005-01-01',
                   end_date='2005-01-10', fields=['close']).model_dump()
    recipe = {'provider': 'tushare', 'dataset': 'daily_prices', 'kind': 'sdk', 'method': 'daily',
              'params': {'ts_code': '$symbol', 'start_date': '$start_compact', 'end_date': '$end_compact'}}
    data, raw = execute_recipe('ts_daily', recipe, {'close': {'columns': ['close']}}, q, SDK(), None)
    assert data == []


def test_tushare_index_daily_retries_exchange_alias_for_empty_csi(home):
    seen = []

    class SDK:
        def index_daily(self, **kwargs):
            seen.append(kwargs.get('ts_code'))
            if kwargs.get('ts_code') == '000688.SH':
                return pd.DataFrame([
                    {'ts_code': '000688.SH', 'trade_date': '20261210', 'close': 1300.1},
                    {'ts_code': '000688.SH', 'trade_date': '20261211', 'close': 1301.2},
                ])
            return pd.DataFrame([])

    q = core.Query(dataset='daily_prices', symbol='000688.CSI', start_date='2026-12-10',
                   end_date='2026-12-11', fields=['close']).model_dump()
    recipe = {'provider': 'tushare', 'dataset': 'daily_prices', 'kind': 'sdk', 'method': 'daily',
              'params': {'ts_code': '$symbol', 'start_date': '$start_compact', 'end_date': '$end_compact'}}
    data, raw = execute_recipe('ts_daily', recipe, {'close': {'columns': ['close']}}, q, SDK(), None)
    assert '000688.CSI' in seen and '000688.SH' in seen
    assert [r['date'] for r in data] == ['2026-12-10', '2026-12-11']
    assert all(r['symbol'] == '000688.CSI' for r in data)
    assert any(item.get('_coverage_hints', {}).get('index_code_mapped', {}).get('used') == '000688.SH'
               for item in raw if isinstance(item, dict))


def test_empty_index_coverage_is_partial_not_complete_success():
    q = {'dataset': 'daily_prices', 'provider': 'tushare', 'symbol': '000688.CSI',
         'start_date': '2026-12-01', 'end_date': '2026-12-11', 'fields': ['close'], 'frequency': 'daily'}
    cov = coverage([], [], query=q)
    assert cov['range_mismatch'] is True
    assert cov['status'] == 'partial'
    assert '不能视为取数成功' in cov['note']
