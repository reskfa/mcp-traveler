"""Convertible-bond daily mapping, coverage flags, and empty-universe fallback."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, timedelta

import pytest

from gateway import acquisition, config, core, market as m
from gateway.app import app
from gateway.coverage import coverage
from gateway.convertible_bonds import fetch_wind
from gateway.dictionary import DICTIONARY
from gateway.parsing import normalize_column_key, tables, unpivot_choice_sheet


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
        'global_route': ['tushare', 'choice', 'akshare'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'min_request_interval_seconds': 0, 'max_concurrency': 4,
                   'per_provider_concurrency': 2, 'max_elapsed_seconds': 30},
    }
    config.write_json(tmp_path / 'config.json', settings)
    (tmp_path / '.env').write_text('')
    return tmp_path


def _choice_raw(sheets):
    return {'content': [{'type': 'text', 'text': json.dumps({'data': sheets}, ensure_ascii=False)}]}


def _cb_bindings(*names):
    fields = DICTIONARY['datasets']['cb_daily']['fields']
    return {name: fields[name]['sources']['choice'][0] for name in names}


def _wind_bindings(*names):
    fields = DICTIONARY['datasets']['cb_daily']['fields']
    return {name: fields[name]['sources']['wind'][0] for name in names}


def _query(fields, start='2026-06-01', end='2026-12-04', symbol='123157.SZ', provider='auto'):
    return core.Query(dataset='cb_daily', symbol=symbol, start_date=start, end_date=end, fields=list(fields), provider=provider).model_dump()


def test_normalize_column_key_strips_wind_range_prefix():
    assert normalize_column_key('2026年6月1日到2026年12月4日每天的转股价值') == '转股价值'
    assert normalize_column_key('2026年6月1日到2026年12月4日每日的转股价值') == '转股价值'
    assert normalize_column_key('2026年6月1日到2026年12月4日每天的转股溢价率') == '转股溢价率'
    assert normalize_column_key('2025年11月5日未转股余额') == '未转股余额'
    assert normalize_column_key('2024年年报扣除非经常性损益后归母净利润') == '扣除非经常性损益后归母净利润'


def test_choice_cb_daily_unpivot_maps_premium_value_price_outstanding():
    sheet = {
        'sheetName': '科蓝转债(123157.SZ)的转股价格、转股溢价率等',
        'columns': ['科蓝转债(123157.SZ)', '2026-06-01(日)', '2026-06-02(日)', '2026-06-03(日)'],
        'items': [
            ['转股价格', '16.02元', '16.02元', '16.02'],
            ['转股溢价率', '25.3%', '24.1%', '23.0%'],
            ['未转股余额', '2.34亿元', '2.33亿元', '2.32'],
            ['转换价值', '85.2元', '86.1元', '87'],
            ['剩余期限', '3.1', '3.1', '3.09'],
        ],
    }
    rows = unpivot_choice_sheet(sheet)
    assert {r['date'] for r in rows} == {'2026-06-01', '2026-06-02', '2026-06-03'}
    assert all(r.get('frequency') == 'daily' and not r.get('is_intraday') for r in rows)

    class Remote:
        def call(self, tool, args):
            return _choice_raw([sheet])

    recipe = DICTIONARY['recipes']['choice_cb_daily']
    fields = ['close', 'conversion_value', 'conversion_premium', 'outstanding', 'conversion_price']
    data, raw = fetch_wind(recipe, _cb_bindings(*fields), _query(fields), Remote())
    assert len(data) == 3
    day = next(r for r in data if r['date'] == '2026-06-01')
    assert day['conversion_price'] == 16.02
    assert day['conversion_premium'] == 25.3
    assert day['conversion_value'] == 85.2
    assert day['outstanding'] == 234000000
    assert day['close'] is None
    unitless = next(r for r in data if r['date'] == '2026-06-03')
    assert unitless['conversion_price'] == 16.02
    assert unitless['conversion_value'] == 87
    assert unitless['outstanding'] == 2.32
    assert any(isinstance(item, dict) and item.get('_coverage_hints') for item in raw)


def test_choice_cb_daily_isolates_monthly_and_intraday_from_daily_close():
    daily = {
        'sheetName': '科蓝转债(123157.SZ)的转股溢价率',
        'columns': ['科蓝转债(123157.SZ)', '2026-06-01(日)', '2026-06-02(日)'],
        'items': [['转股溢价率', '10%', '11%'], ['转换价值', '80元', '81元']],
    }
    monthly = {
        'sheetName': '科蓝转债(123157.SZ)的开盘价',
        'columns': ['科蓝转债(123157.SZ)', '2026-06-30(日)', '2026-07-31(日)', '2026-08-31(日)'],
        'items': [
            ['开盘价', '108元', '109元', '110元'],
            ['最高价', '112元', '113元', '114元'],
            ['最低价', '100元', '101元', '102元'],
            ['涨跌幅', '1%', '2%', '3%'],
        ],
    }
    intraday = {
        'sheetName': '科蓝转债(123157.SZ)的盘中',
        'columns': ['科蓝转债(123157.SZ)', '2026-12-04 10:53'],
        'items': [['开盘价', '107元'], ['最高价', '108元'], ['涨跌幅', '-2.07%']],
    }
    rows = [r for r, _ in tables(_choice_raw([daily, monthly, intraday]))]
    assert {r['date'] for r in rows if r.get('frequency') == 'monthly'} == {'2026-06-30', '2026-07-31', '2026-08-31'}
    assert any(r.get('is_intraday') for r in rows)

    class Remote:
        def call(self, tool, args):
            return _choice_raw([daily, monthly, intraday])

    fields = ['open', 'high', 'low', 'close', 'conversion_value', 'conversion_premium']
    data, raw = fetch_wind(DICTIONARY['recipes']['choice_cb_daily'], _cb_bindings(*fields), _query(fields), Remote())
    assert {r['date'] for r in data} == {'2026-06-01', '2026-06-02'}
    assert all(r.get('open') is None and r.get('high') is None and r.get('close') is None for r in data)
    assert all(r['conversion_premium'] is not None and r['conversion_value'] is not None for r in data)
    hints = next(item['_coverage_hints'] for item in raw if isinstance(item, dict) and '_coverage_hints' in item)
    kinds = {block['frequency'] for block in hints['auxiliary_blocks']}
    assert kinds == {'monthly', 'intraday'}
    cov = coverage(raw, data, query=_query(fields))
    assert cov['auxiliary_blocks']
    assert 'close' in cov['empty_requested_fields']
    assert 'conversion_premium' not in cov['empty_requested_fields']
    assert '月度或盘中' in cov['note']


def test_missing_fields_ignores_sparse_nulls():
    rows = [
        {'symbol': '123157.SZ', 'date': '2026-06-01', 'conversion_premium': 10.0, 'close': None},
        {'symbol': '123157.SZ', 'date': '2026-06-02', 'conversion_premium': None, 'close': None},
    ]
    assert core.missing_fields(['close', 'conversion_premium'], rows) == ['close']
    assert core.missing_fields(['close', 'conversion_premium'], [], 'cb_daily') == ['close', 'conversion_premium']
    assert core.missing_fields(['close'], [], 'daily_prices') == []


def test_wind_range_prefix_maps_conversion_fields():
    payload = {
        'columns': [
            {'name': 'Wind代码'},
            {'name': '日期'},
            {'name': '2026年6月1日到2026年12月4日每日的转股价值', 'unit': '元'},
            {'name': '2026年6月1日到2026年12月4日每天的转股溢价率', 'unit': '%'},
            {'name': '2026年6月1日到2026年12月4日每日的纯债价值', 'unit': '元'},
            {'name': '2026年6月1日到2026年12月4日每天的未转股余额', 'unit': '亿元'},
        ],
        'rows': [
            ['123157.SZ', '2026-06-01', 85.2, 25.3, 70.1, 2.34],
            ['123157.SZ', '2026-06-02', 86.1, 24.1, 70.2, 2.33],
        ],
    }

    class Remote:
        def call(self, tool, args):
            return payload

    fields = ['conversion_value', 'conversion_premium', 'bond_floor', 'outstanding']
    data, _ = fetch_wind(DICTIONARY['recipes']['wind_cb_daily'], _wind_bindings(*fields), _query(fields), Remote())
    assert len(data) == 2
    assert data[0]['conversion_value'] == 85.2
    assert data[0]['conversion_premium'] == 25.3
    assert data[0]['bond_floor'] == 70.1
    assert data[0]['outstanding'] == 234000000
    assert data[0]['date'] == '2026-06-01'


def test_wind_month_split_and_truncation_flags():
    calls = []

    def _rows(start, end, n):
        day = date.fromisoformat(start)
        last = date.fromisoformat(end)
        out = []
        while day <= last and len(out) < n:
            if day.weekday() < 5:
                out.append(['123157.SZ', day.isoformat(), 80 + len(out), 10.0, 1.0])
            day += timedelta(days=1)
        return out

    class Remote:
        def call(self, tool, args):
            question = args.get('question') or ''
            calls.append(question)
            if '2026年6月1日至2026年12月4日' in question.replace('-', '') or '2026-06-01至2026-12-04' in question:
                rows = _rows('2026-06-01', '2026-12-04', 100)
            elif '2026-11-01' in question or '2026年11月' in question:
                rows = _rows('2026-11-01', '2026-11-30', 20)
            elif '2026-12-01' in question or '2026年12月' in question:
                rows = _rows('2026-12-01', '2026-12-04', 4)
            else:
                rows = _rows('2026-06-01', '2026-06-30', 22)
            return {
                'columns': [
                    {'name': 'Wind代码'}, {'name': '日期'},
                    {'name': '2026年6月1日到2026年12月4日每天的转股价值', 'unit': '元'},
                    {'name': '2026年6月1日到2026年12月4日每天的转股溢价率', 'unit': '%'},
                    {'name': '2026年6月1日到2026年12月4日每天的未转股余额', 'unit': '亿元'},
                ],
                'rows': rows,
            }

    fields = ['conversion_value', 'conversion_premium', 'outstanding']
    q = _query(fields, provider='wind')
    data, raw = fetch_wind(DICTIONARY['recipes']['wind_cb_daily'], _wind_bindings(*fields), q, Remote())
    assert len(calls) > 1
    assert len(data) > 100
    last = max(r['date'] for r in data)
    assert last >= '2026-11-01'
    cov = coverage(raw, data, query=q)
    assert cov['requested_range'] == {'start_date': '2026-06-01', 'end_date': '2026-12-04'}
    assert cov['actual_range']['start_date'] == min(r['date'] for r in data)
    assert cov['actual_range']['end_date'] == last
    if last < q['end_date']:
        assert cov.get('truncated') is True
        if cov.get('failed_windows'):
            assert cov.get('upstream_row_limit') is None
        else:
            assert cov.get('upstream_row_limit') == 100
    else:
        assert cov.get('upstream_row_limit') is None


def _wind_payload(rows):
    return {
        'columns': [
            {'name': 'Wind代码'}, {'name': '日期'},
            {'name': '2026年6月1日到2026年12月4日每天的转股价值', 'unit': '元'},
            {'name': '2026年6月1日到2026年12月4日每天的转股溢价率', 'unit': '%'},
            {'name': '2026年6月1日到2026年12月4日每天的未转股余额', 'unit': '亿元'},
        ],
        'rows': rows,
    }


def test_wind_failed_month_is_recorded_without_row_cap():
    calls = []

    def _rows(start, end, n):
        day = date.fromisoformat(start)
        last = date.fromisoformat(end)
        out = []
        while day <= last and len(out) < n:
            if day.weekday() < 5:
                out.append(['123157.SZ', day.isoformat(), 80 + len(out), 10.0, 1.0])
            day += timedelta(days=1)
        return out

    class Remote:
        def call(self, tool, args):
            question = args.get('question') or ''
            calls.append(question)
            if '2026-06-01至2026-12-04' in question:
                return _wind_payload(_rows('2026-06-01', '2026-12-04', 100))
            if '2026-12-01' in question or '2026年12月' in question:
                raise RuntimeError('Wind December window timed out')
            if '2026-11-01' in question or '2026年11月' in question:
                return _wind_payload(_rows('2026-11-01', '2026-11-30', 20))
            return _wind_payload(_rows('2026-06-01', '2026-06-30', 22))

    fields = ['conversion_value', 'conversion_premium', 'outstanding']
    q = _query(fields, provider='wind')
    data, raw = fetch_wind(DICTIONARY['recipes']['wind_cb_daily'], _wind_bindings(*fields), q, Remote())
    assert any('2026-12-01' in c or '2026年12月' in c for c in calls)
    cov = coverage(raw, data, query=q)
    assert cov.get('failed_windows')
    failed = next(w for w in cov['failed_windows'] if w['start_date'] == '2026-12-01')
    assert failed['provider'] == 'wind'
    assert failed['end_date'] == '2026-12-04'
    assert 'timed out' in failed['error']
    assert cov.get('truncated') is True
    assert cov.get('upstream_row_limit') is None
    assert cov['range_mismatch'] is True
    assert '拆分窗口取数失败' in cov['note']
    assert max(r['date'] for r in data) < '2026-12-01'


def test_wind_empty_month_keeps_truncation_and_cap_only_if_hit():
    calls = []

    def _rows(start, end, n):
        day = date.fromisoformat(start)
        last = date.fromisoformat(end)
        out = []
        while day <= last and len(out) < n:
            if day.weekday() < 5:
                out.append(['123157.SZ', day.isoformat(), 80 + len(out), 10.0, 1.0])
            day += timedelta(days=1)
        return out

    class Remote:
        def call(self, tool, args):
            question = args.get('question') or ''
            calls.append(question)
            if '2026-06-01至2026-12-04' in question:
                return _wind_payload(_rows('2026-06-01', '2026-12-04', 100))
            if '2026-12-01' in question or '2026年12月' in question:
                return _wind_payload([])
            if '2026-11-01' in question or '2026年11月' in question:
                return _wind_payload(_rows('2026-11-01', '2026-11-30', 20))
            return _wind_payload(_rows('2026-06-01', '2026-06-30', 22))

    fields = ['conversion_value', 'conversion_premium', 'outstanding']
    q = _query(fields, provider='wind')
    data, raw = fetch_wind(DICTIONARY['recipes']['wind_cb_daily'], _wind_bindings(*fields), q, Remote())
    assert any('2026-12-01' in c or '2026年12月' in c for c in calls)
    cov = coverage(raw, data, query=q)
    assert not cov.get('failed_windows')
    assert cov.get('empty_windows')
    empty = next(w for w in cov['empty_windows'] if w['start_date'] == '2026-12-01')
    assert empty['status'] == 'empty'
    assert empty['row_count'] == 0
    assert cov.get('truncated') is True
    assert cov.get('upstream_row_limit') == 100
    assert max(r['date'] for r in data) < '2026-12-01'


def test_choice_long_window_year_split_and_requested_vs_actual():
    calls = []

    class Remote:
        def call(self, tool, args):
            question = args.get('query') or args.get('question') or ''
            calls.append(question)
            if '2022-09-01至2026-12-04' in question:
                start, end = '2023-12-04', '2026-12-03'
            elif '2022-09-01至2022-12-31' in question:
                start, end = '2022-09-01', '2022-12-30'
            else:
                start, end = '2023-12-04', '2023-12-29'
            cols = ['科蓝转债(123157.SZ)', f'{start}(日)', f'{end}(日)']
            return _choice_raw([{
                'sheetName': '科蓝转债(123157.SZ)的转股溢价率',
                'columns': cols,
                'items': [['转股溢价率', '10%', '11%'], ['转换价值', '80元', '81元']],
            }])

    fields = ['close', 'conversion_premium', 'conversion_value']
    q = _query(fields, start='2022-09-01', end='2026-12-04', provider='choice')
    data, raw = fetch_wind(DICTIONARY['recipes']['choice_cb_daily'], _cb_bindings(*fields), q, Remote())
    assert len(calls) > 1
    dates = {r['date'] for r in data}
    assert '2022-09-01' in dates
    cov = coverage(raw, data, query=q)
    assert cov['requested_range']['start_date'] == '2022-09-01'
    assert cov['actual_range']['start_date'] in dates
    assert 'conversion_premium' not in cov['empty_requested_fields']
    assert 'close' in cov['empty_requested_fields']
    assert cov.get('upstream_row_limit') is None
    assert cov.get('truncated') is not True
    assert not cov.get('failed_windows')


def test_choice_long_series_does_not_inherit_wind_row_cap():
    q = _query(['conversion_premium', 'close'], start='2022-09-01', end='2026-12-04', provider='choice')
    data = [{'symbol': '123157.SZ', 'date': (date(2023, 1, 2) + timedelta(days=i)).isoformat(),
             'conversion_premium': 10.0, 'close': None} for i in range(120)]
    data[-1]['date'] = '2026-11-20'
    cov = coverage([{'_coverage_hints': {'truncated': False, 'upstream_row_limit': None}}], data, query=q)
    assert cov['range_mismatch'] is True
    assert cov.get('truncated') is not True
    assert cov.get('upstream_row_limit') is None
    assert 'close' in cov['empty_requested_fields']
    assert 'conversion_premium' not in cov['empty_requested_fields']


def test_empty_tushare_cb_universe_falls_back_to_choice(home, monkeypatch):
    calls = []

    async def invoke(name, query, timeout):
        call = query['market_call']
        calls.append((name, call['operation']))
        if call['operation'] != 'universe':
            raise AssertionError(call)
        if name == 'tushare':
            return {'data': [], 'raw': [], 'strategy': 'native_full', 'complete': True,
                    'universe_complete': True, 'conflicts': [], 'notes': []}
        if name == 'choice':
            return {'data': [
                {'symbol': '123157.SZ', 'name': '科蓝转债', 'list_date': '2022-09-08', 'delist_date': None},
                {'symbol': '113050.SH', 'name': '南银转债', 'list_date': '2021-07-01', 'delist_date': None},
            ], 'raw': [], 'strategy': 'native_full', 'complete': True, 'universe_complete': True,
               'conflicts': [], 'notes': []}
        raise AssertionError(name)

    monkeypatch.setattr(core, 'invoke', invoke)
    monkeypatch.setattr(core, 'available', lambda name, p: name in {'tushare', 'choice'})
    response = asyncio.run(m.query_market_universe(m.MarketUniverseRequest(
        scope='convertible_bond', as_of_date='2026-12-04', provider='auto')))
    assert [name for name, _ in calls] == ['tushare', 'choice']
    assert response['row_count'] == 2
    assert response['complete'] is True
    assert any(a['provider'] == 'tushare' and a['status'] == 'empty' for a in response['attempts'])
    assert response['coverage']['complete'] is True
    assert response['coverage']['status'] == 'complete'


def test_choice_cb_basic_maps_initial_price_and_reset_clause():
    raw = _choice_raw([{
        'sheetName': '科蓝转债(123157.SZ)的初始转股价格',
        'columns': ['科蓝转债(123157.SZ)', '值'],
        'items': [
            ['初始转股价格', '16.02元'],
            ['特别向下修正条款说明', '当正股连续三十个交易日中至少十五日低于转股价80%时董事会有权提出下修。'],
        ],
    }])

    class Remote:
        def call(self, tool, args):
            return raw

    q = core.Query(dataset='cb_basic', symbol='123157.SZ', fields=['initial_conversion_price', 'reset_clause']).model_dump()
    result = acquisition.acquire('choice', q, remote=Remote())
    row = result['data'][0]
    assert row['initial_conversion_price'] == 16.02
    assert '80%' in (row['reset_clause'] or '')
