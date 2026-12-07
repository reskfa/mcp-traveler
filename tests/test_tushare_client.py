import json

import pandas as pd
import pytest
import requests

from gateway.tushare_client import (
    TUSHARE_HTTP_BASE,
    TUSHARE_HTTP_BASES,
    TushareHttpError,
    configure_tushare_client,
    pro_api,
    tushare_http_base,
    tushare_http_bases,
)

HTTPS_DAILY = 'https://api.tushare.pro/dataapi/daily'
WADITU_DAILY = 'http://api.waditu.com/dataapi/daily'


class FakeResp:
    def __init__(self, status_code=200, text='', ok=None):
        self.status_code = status_code
        self.text = text
        self.ok = (status_code < 400) if ok is None else ok

    def __bool__(self):
        # Mirror requests.Response: 4xx/5xx are falsy. The stock DataApi.query
        # then returns an empty DataFrame; our wrap must raise instead.
        return bool(self.ok)


def _ok_payload(items, fields=('ts_code', 'trade_date')):
    return json.dumps({'code': 0, 'data': {'fields': list(fields), 'items': items}})


def test_pro_api_keeps_both_dataapi_bases():
    pro = pro_api('test-token-not-real')
    assert tushare_http_base(pro) == TUSHARE_HTTP_BASE
    assert tushare_http_base(pro) == 'https://api.tushare.pro/dataapi'
    assert tushare_http_bases(pro) == TUSHARE_HTTP_BASES
    assert tushare_http_bases(pro) == (
        'https://api.tushare.pro/dataapi',
        'http://api.waditu.com/dataapi',
    )
    assert not tushare_http_base(pro).endswith('/daily')
    assert all(base.endswith('/dataapi') for base in tushare_http_bases(pro))
    assert 'https://api.tushare.pro' not in tushare_http_bases(pro)
    assert pro.query is not type(pro).query
    configure_tushare_client(pro)
    assert tushare_http_bases(pro) == TUSHARE_HTTP_BASES


def test_first_base_500_fails_over_to_waditu_success(monkeypatch):
    posted = []

    def fake_post(url, json=None, timeout=None):
        posted.append(url)
        if url.startswith('https://api.tushare.pro/dataapi/'):
            return FakeResp(500, '')
        return FakeResp(200, _ok_payload([['000001.SZ', '20260105']]))

    monkeypatch.setattr('gateway.tushare_client.requests.post', fake_post)
    df = pro_api('test-token-not-real').daily(ts_code='000001.SZ', start_date='20260101', end_date='20260110')
    assert tuple(df.shape) == (1, 2)
    assert df.iloc[0]['ts_code'] == '000001.SZ'
    assert posted == [HTTPS_DAILY, WADITU_DAILY]


def test_first_base_success_does_not_call_second(monkeypatch):
    posted = []

    def fake_post(url, json=None, timeout=None):
        posted.append(url)
        return FakeResp(200, _ok_payload([['000001.SZ', '20260105']]))

    monkeypatch.setattr('gateway.tushare_client.requests.post', fake_post)
    df = pro_api('test-token-not-real').daily(ts_code='000001.SZ')
    assert df.shape == (1, 2)
    assert posted == [HTTPS_DAILY]


def test_both_bases_fail_raises_not_empty_frame(monkeypatch):
    posted = []

    def fake_post(url, json=None, timeout=None):
        posted.append({'url': url, 'json': json, 'timeout': timeout})
        return FakeResp(500, '')

    monkeypatch.setattr('gateway.tushare_client.requests.post', fake_post)
    pro = pro_api('test-token-not-real')
    with pytest.raises(TushareHttpError, match=r'failed on all bases') as ei:
        pro.daily(ts_code='000001.SZ', start_date='20260101', end_date='20260110')
    msg = str(ei.value)
    assert 'https://api.tushare.pro/dataapi' in msg
    assert 'http://api.waditu.com/dataapi' in msg
    assert 'HTTP 500' in msg
    assert 'empty body' in msg
    assert [p['url'] for p in posted] == [HTTPS_DAILY, WADITU_DAILY]
    assert posted[0]['json']['api_name'] == 'daily'
    assert posted[0]['json']['token'] == 'test-token-not-real'
    with pytest.raises(TushareHttpError, match='failed on all bases'):
        pro.query('index_daily', ts_code='000300.SH')


def test_invalid_json_and_missing_envelope_raise(monkeypatch):
    pro = pro_api('test-token-not-real')

    monkeypatch.setattr('gateway.tushare_client.requests.post',
                        lambda *a, **k: FakeResp(200, 'not-json'))
    with pytest.raises(TushareHttpError, match='无效 JSON'):
        pro.stock_basic()

    monkeypatch.setattr('gateway.tushare_client.requests.post',
                        lambda *a, **k: FakeResp(200, '{}'))
    with pytest.raises(TushareHttpError, match='缺少 code'):
        pro.stock_basic()

    monkeypatch.setattr('gateway.tushare_client.requests.post',
                        lambda *a, **k: FakeResp(200, json.dumps({'code': 0})))
    with pytest.raises(TushareHttpError, match='缺少 data'):
        pro.stock_basic()

    monkeypatch.setattr('gateway.tushare_client.requests.post',
                        lambda *a, **k: FakeResp(200, ''))
    with pytest.raises(TushareHttpError, match='empty body'):
        pro.stock_basic()


def test_http_error_message_does_not_echo_token(monkeypatch):
    monkeypatch.setattr('gateway.tushare_client.requests.post',
                        lambda *a, **k: FakeResp(500, ''))
    pro = pro_api('super-secret-tushare-token-value')
    with pytest.raises(TushareHttpError) as ei:
        pro.daily(ts_code='000001.SZ')
    assert 'super-secret-tushare-token-value' not in str(ei.value)


def test_genuine_empty_200_is_empty_frame_not_error(monkeypatch):
    posted = []

    def fake_post(url, json=None, timeout=None):
        posted.append(url)
        return FakeResp(200, _ok_payload([]))

    monkeypatch.setattr('gateway.tushare_client.requests.post', fake_post)
    df = pro_api('test-token-not-real').daily(ts_code='000001.SZ')
    assert isinstance(df, pd.DataFrame)
    assert df.shape == (0, 2)
    assert list(df.columns) == ['ts_code', 'trade_date']
    assert posted == [HTTPS_DAILY]


def test_api_error_code_does_not_failover(monkeypatch):
    posted = []
    payload = json.dumps({'code': 40101, 'msg': '请指定正确的接口名'})

    def fake_post(url, json=None, timeout=None):
        posted.append(url)
        return FakeResp(200, payload)

    monkeypatch.setattr('gateway.tushare_client.requests.post', fake_post)
    with pytest.raises(Exception, match='请指定正确的接口名'):
        pro_api('test-token-not-real').query('user')
    assert posted == ['https://api.tushare.pro/dataapi/user']


def test_transport_error_fails_over_then_reports_both(monkeypatch):
    posted = []

    def boom(url, json=None, timeout=None):
        posted.append(url)
        raise requests.ConnectionError('dns fail')

    monkeypatch.setattr('gateway.tushare_client.requests.post', boom)
    with pytest.raises(TushareHttpError, match='failed on all bases') as ei:
        pro_api('test-token-not-real').daily(ts_code='000001.SZ')
    assert 'https://api.tushare.pro/dataapi' in str(ei.value)
    assert 'http://api.waditu.com/dataapi' in str(ei.value)
    assert posted == [HTTPS_DAILY, WADITU_DAILY]


def test_sdk_probe_both_bases_500_is_error_not_zero_rows(monkeypatch):
    from gateway import providers

    monkeypatch.setattr(
        'gateway.tushare_client.requests.post',
        lambda *a, **k: FakeResp(500, ''),
    )
    with pytest.raises(TushareHttpError, match='HTTP 500'):
        providers._sdk_probe('tushare', {'api_name': 'daily', 'kwargs': {'ts_code': '000001.SZ'}}, 'test-token-not-real')
