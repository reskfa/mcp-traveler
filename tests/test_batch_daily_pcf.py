import asyncio

import httpx
import pandas as pd
import pytest

from gateway import config, core, htbr, market as m, market_provider as mp, panel


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(core, 'available', lambda *args: True)
    monkeypatch.setattr(core, 'record', lambda *args: None)
    settings = {
        'global_route': ['tushare', 'choice', 'akshare'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {
            'min_request_interval_seconds': 0, 'max_concurrency': 4,
            'per_provider_concurrency': 2, 'max_elapsed_seconds': 30,
            'explicit_symbols_max_elapsed_seconds': 90,
        },
    }
    config.write_json(tmp_path / 'config.json', settings)
    (tmp_path / '.env').write_text('')
    return tmp_path


def result(rows, complete=True, **extra):
    return {'data': rows, 'raw': rows, 'strategy': extra.pop('strategy', 'native_full'),
            'complete': complete, 'source_reported_rows': len(rows), 'notes': [], **extra}


def _days(n):
    return [f'2026-01-{i:02d}' for i in range(2, 2 + n)]


def test_query_deadline_caps_explicit_symbols_only():
    settings = {'max_elapsed_seconds': 900, 'explicit_symbols_max_elapsed_seconds': 90}
    assert m._query_deadline(1000.0, settings, ['600519.SH']) == 1090.0
    assert m._query_deadline(1000.0, settings, None) == 1900.0


def test_long_window_few_symbols_packs_one_range_task():
    days = _days(12)
    symbols = ['600519.SH', '000001.SZ']
    request = m.MarketDailyRequest(
        scope='stock', symbols=symbols, start_date=days[0], end_date=days[-1], fields=['close'])
    tasks = m._daily_tasks('tushare', request, symbols, days, {'timeout_seconds': 60}, m.MARKET_DEFAULTS)
    assert len(tasks) == 1
    assert tasks[0]['strategy'] == 'native_range'
    assert tasks[0]['call']['trade_dates'] == days
    assert tasks[0]['call']['symbols'] == symbols

    panel_tasks, mode = panel._build_panel_tasks(
        'tushare', 'stock', 'time_series', symbols, days[0], days[-1], days, ['close'],
        'none', {'timeout_seconds': 60}, m.MARKET_DEFAULTS)
    assert mode == 'native_range' and len(panel_tasks) == 1
    assert panel_tasks[0]['call']['trade_dates'] == days


def test_single_day_and_full_market_stay_on_native_full():
    day = ['2026-11-20']
    request = m.MarketDailyRequest(
        scope='stock', symbols=['600519.SH'], start_date=day[0], end_date=day[0], fields=['close'])
    tasks = m._daily_tasks('tushare', request, ['600519.SH'], day, {'timeout_seconds': 60}, m.MARKET_DEFAULTS)
    assert [t['strategy'] for t in tasks] == ['native_full']
    assert tasks[0]['call']['trade_dates'] == day

    full = m.MarketDailyRequest(scope='stock', start_date=day[0], end_date=day[0], fields=['close'])
    many_days = _days(12)
    full_tasks = m._daily_tasks(
        'tushare', full, ['000001.SZ'] * 90, many_days, {'timeout_seconds': 60}, m.MARKET_DEFAULTS)
    assert len(full_tasks) == 12
    assert {t['strategy'] for t in full_tasks} == {'native_full'}


def test_tushare_symbol_range_uses_ts_code_not_trade_date():
    days = _days(10)
    seen = []

    class SDK:
        def daily(self, **kwargs):
            seen.append(kwargs)
            assert 'trade_date' not in kwargs
            code = kwargs['ts_code']
            start, end = kwargs['start_date'], kwargs['end_date']
            assert start == days[0].replace('-', '') and end == days[-1].replace('-', '')
            return pd.DataFrame([
                {'ts_code': code, 'trade_date': d.replace('-', ''), 'close': 10.0 + i, 'pre_close': 10.0}
                for i, d in enumerate(days)
            ])

    call = {
        'scope': 'stock', 'start_date': days[0], 'end_date': days[-1],
        'trade_dates': days, 'fields': ['close'], 'adjust': 'none',
        'symbols': ['600519.SH', '000001.SZ'],
    }
    response = mp._tushare_daily(SDK(), 'stock', call)
    assert response['strategy'] == 'native_range'
    assert response['complete'] is True
    assert 'text_preview' not in response
    assert {row['symbol'] for row in response['data']} == {'600519.SH', '000001.SZ'}
    assert len(response['data']) == 20
    assert {kw['ts_code'] for kw in seen} == {'600519.SH', '000001.SZ'}


def test_tushare_symbol_range_keeps_success_when_one_symbol_fails():
    days = _days(10)

    class SDK:
        def daily(self, **kwargs):
            code = kwargs['ts_code']
            if code == '000002.SZ':
                raise RuntimeError('upstream boom')
            return pd.DataFrame([
                {'ts_code': code, 'trade_date': d.replace('-', ''), 'close': 11.0}
                for d in days
            ])

    call = {
        'start_date': days[0], 'end_date': days[-1], 'trade_dates': days,
        'fields': ['close'], 'adjust': 'none', 'symbols': ['600519.SH', '000002.SZ'],
    }
    response = mp._tushare_daily(SDK(), 'stock', call)
    assert response['complete'] is False
    assert response['missing_symbols'] == ['000002.SZ']
    assert {row['symbol'] for row in response['data']} == {'600519.SH'}
    assert len(response['data']) == 10
    assert 'text_preview' not in response


def test_partial_batch_daily_keeps_successful_symbols(home, monkeypatch):
    days = _days(10)
    calls = []

    async def invoke(name, query, timeout):
        call = query['market_call']
        if call['operation'] == 'calendar':
            return {'dates': days, 'raw': days, 'complete': True, 'strategy': 'native_full'}
        calls.append(call)
        rows = [{'symbol': '600519.SH', 'date': d, 'close': 10, 'pct_change': 0} for d in call['trade_dates']]
        return result(rows, complete=False, missing_symbols=['000001.SZ'], strategy='native_range')

    monkeypatch.setattr(core, 'invoke', invoke)
    response = asyncio.run(m.query_market_daily(m.MarketDailyRequest(
        scope='stock', symbols=['600519.SH', '000001.SZ'], start_date=days[0],
        end_date=days[-1], provider='tushare', fields=['close', 'pct_change'])))
    assert [call['trade_dates'] for call in calls] == [days]
    assert response['status'] == 'partial'
    assert response['complete'] is False
    assert {row['symbol'] for row in response['data']} == {'600519.SH'}
    assert len(response['data']) == 10
    assert response['coverage']['symbols']['000001.SZ']['status'] in {'missing', 'partial', 'failed'}
    assert 'text_preview' not in response


def test_deadline_keeps_partial_rows_and_marks_incomplete(home, monkeypatch):
    config.write_json(home / 'config.json', {
        'global_route': ['akshare'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {
            'min_request_interval_seconds': 0, 'max_concurrency': 1,
            'per_provider_concurrency': 1, 'max_elapsed_seconds': 30,
            'explicit_symbols_max_elapsed_seconds': 90,
        },
    })
    dates = ['2026-11-20']
    symbols = ['000001.SZ', '000002.SZ', '000003.SZ', '000004.SZ']
    daily_n = {'n': 0}

    async def invoke(name, query, timeout):
        call = query['market_call']
        if call['operation'] == 'calendar':
            return {'dates': dates, 'raw': dates, 'complete': True, 'strategy': 'native_full'}
        if call['operation'] == 'universe':
            return result([{'symbol': s, 'name': s, 'list_date': '2020-01-01', 'delist_date': None} for s in symbols],
                          universe_complete=True, conflicts=[])
        daily_n['n'] += 1
        if daily_n['n'] == 1:
            return result([{'symbol': call['symbols'][0], 'date': dates[0], 'close': 1, 'pct_change': 0}],
                          strategy='scalar')
        raise TimeoutError('市场查询达到总时限')

    monkeypatch.setattr(core, 'invoke', invoke)
    response = asyncio.run(m.query_market_daily(m.MarketDailyRequest(
        scope='stock', symbols=symbols, start_date=dates[0], end_date=dates[0],
        provider='akshare', fields=['close', 'pct_change'])))
    assert response['data']
    assert response['complete'] is False
    assert response['status'] == 'partial'
    assert {row['symbol'] for row in response['data']} == {'000001.SZ'}
    assert any('时限' in (note or '') for note in response.get('notes') or [])


def test_htbr_pcf_connect_error_is_structured_not_raised(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(htbr, 'MIN_INTERVAL_SECONDS', 0.0)
    htbr._token_cache.update({'token': None, 'expires_at': 0.0, 'api_key_hash': ''})
    htbr._inner_code_cache.clear()
    monkeypatch.setattr(config, 'secrets', lambda: {'HTBR_API_KEY': 'secret_htbr_key_9999'})

    async def boom(url, *, headers=None, json_body=None):
        err = httpx.ConnectError('ConnectError')
        err.__cause__ = OSError('unexpected eof while reading')
        raise err

    monkeypatch.setattr(htbr, '_post_json', boom)
    res = asyncio.run(htbr.query_etf_pcf('588000.SH'))
    assert res['status'] == 'error'
    assert res['complete'] is False
    assert 'text_preview' not in res
    assert 'secret_htbr_key_9999' not in str(res)
    err = res['error']
    assert 'fund-resolve' in err
    assert 'ConnectError' in err or 'unexpected eof' in err.lower()
    assert '不能把其他来源' in err
    assert res.get('code_fixable') is False
