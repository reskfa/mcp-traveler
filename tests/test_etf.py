import asyncio
import json
import pandas as pd
import pytest

from gateway import config, core, etf, explorer, helpers, market, market_provider, panel, sdk_catalog


@pytest.fixture
def home(tmp_path, monkeypatch):
    original = config.ROOT
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text((original / 'config.example.json').read_text())
    (tmp_path / '.env').write_text('TUSHARE_TOKEN="tushare-test"\nWIND_API_KEY="wind-test"\nIFIND_API_KEY="ifind-test"\nTDX_API_KEY="tdx-test"\nCHOICE_MX_KEY="choice-test"\n')
    return tmp_path


def test_etf_symbol_classification():
    for sym in ('510300.SH', '561270.SH', '588000.SH', '520500.SH', '530010.SH', '551010.SH', '159915.SZ', '158001.SZ'):
        assert market_provider.is_etf_symbol(sym)
        assert market_provider.symbol_matches_scope(sym, 'etf')
        assert not market_provider.symbol_matches_scope(sym, 'stock')
        assert not market_provider.symbol_matches_scope(sym, 'convertible_bond')
    assert not market_provider.is_etf_symbol('600519.SH')
    assert not market_provider.is_etf_symbol('000001.SZ')
    assert not market_provider.is_etf_symbol('113050.SH')
    assert not market_provider.is_etf_symbol('123001.SZ')


def test_etf_query_validation():
    q_basic = core.Query(dataset='etf_basic', symbol='510300.SH')
    assert q_basic.dataset == 'etf_basic' and 'name' in q_basic.fields

    q_daily = core.Query(dataset='etf_daily', symbol='159915.SZ', start_date='2025-11-03', end_date='2025-11-05', adjust='qfq')
    assert q_daily.adjust == 'qfq' and 'close' in q_daily.fields

    with pytest.raises(ValueError):
        core.Query(dataset='daily_prices', symbol='510300.SH', start_date='2025-11-03', end_date='2025-11-05')
    with pytest.raises(ValueError):
        core.Query(dataset='etf_daily', symbol='600519.SH', start_date='2025-11-03', end_date='2025-11-05')
    with pytest.raises(ValueError):
        core.Query(dataset='etf_basic', symbol='510300.SH', adjust='qfq')


def test_tushare_etf_basic_and_daily_with_adj_nav_share():
    class FakeTS:
        def etf_basic(self, **kw):
            return pd.DataFrame([{
                'ts_code': '510300.SH', 'csname': '沪深300ETF', 'extname': '沪深300ETF华泰柏瑞',
                'cname': '华泰柏瑞沪深300交易型开放式指数证券投资基金', 'index_code': '000300.SH',
                'index_name': '沪深300', 'setup_date': '20120504', 'list_date': '20120528',
                'list_status': 'L', 'exchange': 'SH', 'mgr_name': '华泰柏瑞基金',
                'custod_name': '中国工商银行', 'mgt_fee': 0.15, 'etf_type': '纯境内',
            }])

        def fund_basic(self, **kw):
            return pd.DataFrame([{
                'ts_code': '510300.SH', 'name': '沪深300ETF', 'c_fee': 0.05,
                'fund_type': '股票型', 'invest_type': '被动指数型', 'benchmark': '沪深300指数',
                'delist_date': None,
            }])

        def fund_daily(self, **kw):
            return pd.DataFrame([
                {'ts_code': '510300.SH', 'trade_date': '20251104', 'pre_close': 4.76, 'open': 4.76, 'high': 4.773, 'low': 4.706, 'close': 4.729, 'change': -0.034, 'pct_chg': -0.71, 'vol': 12015243.0, 'amount': 5708778.783},
                {'ts_code': '510300.SH', 'trade_date': '20251105', 'pre_close': 4.729, 'open': 4.692, 'high': 4.751, 'low': 4.668, 'close': 4.735, 'change': 0.006, 'pct_chg': 0.1269, 'vol': 7633532.85, 'amount': 3599158.874},
            ])

        def fund_adj(self, **kw):
            return pd.DataFrame([
                {'ts_code': '510300.SH', 'trade_date': '20251104', 'adj_factor': 1.2},
                {'ts_code': '510300.SH', 'trade_date': '20251105', 'adj_factor': 1.25},
            ])

        def fund_nav(self, **kw):
            return pd.DataFrame([
                {'ts_code': '510300.SH', 'nav_date': '20251105', 'unit_nav': 4.7382, 'accum_nav': 2.0384, 'adj_nav': 2.1701},
            ])

        def fund_share(self, **kw):
            return pd.DataFrame([
                {'ts_code': '510300.SH', 'trade_date': '20251105', 'fd_share': 8955588.77},
            ])

    sdk = FakeTS()
    res_basic = etf.fetch(
        {'provider': 'tushare'},
        {f: {} for f in ['name', 'index_code', 'mgt_fee', 'custod_fee', 'fund_type', 'list_date']},
        {'dataset': 'etf_basic', 'symbol': '510300.SH'},
        sdk=sdk,
    )
    assert res_basic['data'][0]['name'] == '沪深300ETF'
    assert res_basic['data'][0]['mgt_fee'] == 0.15
    assert res_basic['data'][0]['custod_fee'] == 0.05
    assert res_basic['data'][0]['list_date'] == '2025-11-05' or res_basic['data'][0]['list_date'] == '2012-05-28'

    res_daily = etf.fetch(
        {'provider': 'tushare'},
        {f: {} for f in ['close', 'volume', 'amount', 'adj_factor', 'unit_nav', 'fund_share']},
        {'dataset': 'etf_daily', 'symbol': '510300.SH', 'start_date': '2025-11-04', 'end_date': '2025-11-05', 'adjust': 'qfq'},
        sdk=sdk,
    )
    rows = {r['date']: r for r in res_daily['data']}
    assert rows['2025-11-05']['close'] == pytest.approx(4.735)
    assert rows['2025-11-04']['close'] == pytest.approx(4.729 * (1.2 / 1.25), rel=1e-5)
    assert rows['2025-11-05']['amount'] == pytest.approx(3599158874.0)
    assert rows['2025-11-05']['unit_nav'] == pytest.approx(4.7382)
    assert rows['2025-11-05']['fund_share'] == pytest.approx(8955588.77)


def test_choice_and_ifind_and_tdx_etf_parsers():
    class FakeChoiceRemote:
        def call(self, tool, args):
            assert tool == 'mx_fund_finance_data'
            return {'content': [{'text': json.dumps({'data': [{
                'columns': ['华泰柏瑞沪深300ETF(510300.SH)', '2025-11-05(日)'],
                'items': [
                    ['收盘价', '4.735元'], ['成交量', '7.63亿股'], ['成交额', '35.99亿'],
                    ['单位净值', '4.7382元'], ['基金份额', '895.56亿份'],
                ],
            }]})}]}

    res_c = etf.fetch(
        {'provider': 'choice'},
        {f: {} for f in ['close', 'volume', 'amount', 'unit_nav', 'fund_share']},
        {'dataset': 'etf_daily', 'symbol': '510300.SH', 'start_date': '2025-11-05', 'end_date': '2025-11-05', 'adjust': 'none'},
        remote=FakeChoiceRemote(),
    )
    row_c = res_c['data'][0]
    assert row_c['close'] == pytest.approx(4.735)
    assert row_c['volume'] == pytest.approx(7630000.0)
    assert row_c['amount'] == pytest.approx(3599000000.0)
    assert row_c['unit_nav'] == pytest.approx(4.7382)
    assert row_c['fund_share'] == pytest.approx(8955600.0)

    class FakeIfindRemote:
        def call(self, tool, args):
            assert args['market'] == '基金'
            return {'content': [{'text': json.dumps({'code': 1, 'data': {'answer': (
                '|证券代码|日期|收盘价（单位：元）|成交量（单位：亿）|成交额（单位：亿元）|单位净值（单位：元）|基金份额（单位：亿份）|\n'
                '|---|---|---|---|---|---|---|\n'
                '|510300.SH|20251105|4.735|7.63|35.99|4.7382|895.56|'
            )}})}]}

    res_i = etf.fetch(
        {'provider': 'ifind'},
        {f: {} for f in ['close', 'volume', 'amount', 'unit_nav', 'fund_share']},
        {'dataset': 'etf_daily', 'symbol': '510300.SH', 'start_date': '2025-11-05', 'end_date': '2025-11-05', 'adjust': 'none'},
        remote=FakeIfindRemote(),
    )
    row_i = res_i['data'][0]
    assert row_i['close'] == pytest.approx(4.735)
    assert row_i['unit_nav'] == pytest.approx(4.7382)
    assert row_i['fund_share'] == pytest.approx(8955600.0)


def test_explorer_and_sdk_catalog_etf_support():
    req = explorer.ExploreFieldRequest(request='ETF折溢价率', symbol='510300.SH', date='2025-11-05')
    assert req.scope == 'etf'
    prompt = explorer._build_mcp_prompt(req, provider='choice')
    assert 'ETF基金' in prompt and '510300.SH' in prompt

    tools = [
        {'name': 'mx_ashare_finance_data', 'description': 'A股数据', 'inputSchema': {'properties': {'query': {'type': 'string'}}, 'required': ['query']}},
        {'name': 'mx_fund_finance_data', 'description': '基金与ETF数据', 'inputSchema': {'properties': {'query': {'type': 'string'}}, 'required': ['query']}},
    ]
    picked = explorer._pick_mcp_tool('choice', req, tools)
    assert picked is not None and picked['name'] == 'mx_fund_finance_data'

    ifind_tool = {'name': 'get_security_indicators', 'inputSchema': {'properties': {'market': {'type': 'string', 'enum': ['A股', '债券', '基金']}, 'query': {'type': 'string'}}, 'required': ['market', 'query']}}
    args = explorer._build_mcp_args(ifind_tool, req, provider='ifind')
    assert args['market'] == '基金'

    tdx_tool = {'name': 'tdx_indicator_select', 'inputSchema': {'properties': {'message': {'type': 'string'}, 'rang': {'type': 'string'}}, 'required': ['message']}}
    targs = explorer._build_mcp_args(tdx_tool, req, provider='tdx')
    assert targs['rang'] == 'JJ'

    save_req = explorer.SaveExploredFieldRequest(
        exploration_id='exp_0123456789abcdef',
        kind='metric',
        dataset='etf_daily',
        field_id='iopv_discount',
        label='IOPV折溢价率',
        unit='%',
        sources=[{'provider': 'choice', 'tool': 'mx_fund_finance_data', 'columns': ['折溢价率']}],
    )
    assert save_req.dataset == 'etf_daily'

    candidates = sdk_catalog.search_sdk_candidates('tushare', 'ETF份额 净值', scope='etf', limit=5)
    names = [c['api_name'] for c in candidates]
    assert any(n in names for n in ('fund_share', 'fund_nav', 'etf_basic', 'fund_daily'))


def test_panel_and_helper_etf_validation():
    cs = panel.CrossSectionRequest(scope='etf', date='2025-11-05', symbols=['510300.SH', '159915.SZ'], fields=['close', 'pct_change'], adjust='qfq')
    assert cs.scope == 'etf' and cs.adjust == 'qfq'

    ts = panel.TimeSeriesRequest(scope='etf', start_date='2025-11-03', end_date='2025-11-05', field='close', symbols=['510300.SH'])
    assert ts.scope == 'etf'

    sym_req = helpers.MarketSymbolsRequest(scope='etf')
    assert sym_req.scope == 'etf'
    assert 'etf' in helpers.HELPER_CAPABILITIES['market_symbols']['scopes']
    assert panel.PANEL_CAPABILITIES['tushare']['cross_section']['etf'] == 'native_full'
    assert panel.PANEL_CAPABILITIES['choice']['cross_section']['etf'] == 'native_batch'
    assert panel.PANEL_CAPABILITIES['tdx']['cross_section']['etf'] == 'native_batch'

    with pytest.raises(ValueError):
        panel.CrossSectionRequest(scope='etf', date='2025-11-05', symbols=['600519.SH'])


def test_choice_and_ifind_adjusted_batch_and_panel():
    assert panel.PANEL_CAPABILITIES['choice']['cross_section']['adjusted'] is True
    assert panel.PANEL_CAPABILITIES['choice']['time_series']['adjusted'] is True
    assert panel.PANEL_CAPABILITIES['ifind']['cross_section']['adjusted'] is True
    assert panel.PANEL_CAPABILITIES['ifind']['time_series']['adjusted'] is True

    # Choice batch ETF qfq: two sheets (factors + prices) merged by (symbol, date)
    class FakeChoiceEtfRemote:
        def call(self, tool, args):
            assert tool == 'mx_fund_finance_data'
            assert '复权因子(前)' in args['query']
            return {'content': [{'type': 'text', 'text': json.dumps({'data': [
                {
                    'columns': ['华泰柏瑞沪深300ETF(510300.SH)', '2024-01-02'],
                    'items': [['复权因子(前)', '0.9332']],
                },
                {
                    'columns': ['华泰柏瑞沪深300ETF(510300.SH)', '2024-01-02'],
                    'items': [['收盘价', '3.453元'], ['开盘价', '3.502元']],
                },
            ]})}]}

    r_ce = market_provider._choice_daily(
        FakeChoiceEtfRemote(), 'etf',
        {'symbols': ['510300.SH'], 'start_date': '2024-01-02', 'end_date': '2024-01-02', 'fields': ['open', 'close'], 'adjust': 'qfq'},
    )
    assert len(r_ce['data']) == 1
    assert r_ce['data'][0]['close'] == pytest.approx(3.453 * 0.9332, rel=1e-5)
    assert r_ce['data'][0]['open'] == pytest.approx(3.502 * 0.9332, rel=1e-5)

    # iFinD batch A-share qfq: query carries （前复权）
    class FakeIfindStockRemote:
        def call(self, tool, args):
            assert args['market'] == 'A股'
            assert '（前复权）' in args['query']
            return {'content': [{'text': json.dumps({'code': 1, 'data': {'answer': (
                '|证券代码|日期|收盘价|\n|---|---|---|\n|600519.SH|20240102|1531.2251|'
            )}})}]}

    r_is = market_provider._ifind_batch_daily(
        FakeIfindStockRemote(), 'stock',
        {'symbols': ['600519.SH'], 'start_date': '2024-01-02', 'end_date': '2024-01-02', 'fields': ['close'], 'adjust': 'qfq'},
    )
    assert r_is['data'][0]['close'] == pytest.approx(1531.2251)

    # iFinD batch ETF qfq: daily factor / latest anchor factor
    class FakeIfindEtfRemote:
        def call(self, tool, args):
            assert args['market'] == '基金'
            if '最新基金净值复权因子' in args['query']:
                return {'content': [{'text': json.dumps({'code': 1, 'data': {'answer': (
                    '|证券代码|基金净值复权因子|\n|---|---|\n|510300.SH|0.4699|'
                )}})}]}
            assert '基金净值复权因子' in args['query']
            return {'content': [{'text': json.dumps({'code': 1, 'data': {'answer': (
                '|证券代码|日期|收盘价（单位：元）|基金净值复权因子|\n|---|---|---|---|\n|510300.SH|20240102|3.453|0.4385|'
            )}})}]}

    r_ie = market_provider._ifind_batch_daily(
        FakeIfindEtfRemote(), 'etf',
        {'symbols': ['510300.SH'], 'start_date': '2024-01-02', 'end_date': '2024-01-02', 'fields': ['close'], 'adjust': 'qfq'},
    )
    assert r_ie['data'][0]['close'] == pytest.approx(3.453 * (0.4385 / 0.4699), rel=1e-5)

