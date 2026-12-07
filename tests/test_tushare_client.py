import json

import pandas as pd
import pytest
import requests

from gateway.tushare_client import (
    TUSHARE_HTTP_BASE,
    TushareHttpError,
    configure_tushare_client,
    pro_api,
    tushare_http_base,
)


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


def test_pro_api_uses_https_dataapi_base():
    pro = pro_api('test-token-not-real')
    assert tushare_http_base(pro) == TUSHARE_HTTP_BASE
    assert tushare_http_base(pro) == 'https://api.tushare.pro/dataapi'
    assert not tushare_http_base(pro).endswith('/daily')
    assert pro.query is not type(pro).query
    configure_tushare_client(pro)
    assert tushare_http_base(pro) == TUSHARE_HTTP_BASE


def test_http_500_empty_body_raises_not_empty_frame(monkeypatch):
    posted = []

    def fake_post(url, json=None, timeout=None):
        posted.append({'url': url, 'json': json, 'timeout': timeout})
        return FakeResp(500, '')

    monkeypatch.setattr('gateway.tushare_client.requests.post', fake_post)
    pro = pro_api('test-token-not-real')
    with pytest.raises(TushareHttpError, match=r'HTTP 500.*empty body'):
        pro.daily(ts_code='000001.SZ', start_date='20260101', end_date='20260110')
    assert posted[0]['url'] == 'https://api.tushare.pro/dataapi/daily'
    assert posted[0]['json']['api_name'] == 'daily'
    assert posted[0]['json']['token'] == 'test-token-not-real'
    with pytest.raises(TushareHttpError):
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
    monkeypatch.setattr(
        'gateway.tushare_client.requests.post',
        lambda *a, **k: FakeResp(200, _ok_payload([])),
    )
    df = pro_api('test-token-not-real').daily(ts_code='000001.SZ')
    assert isinstance(df, pd.DataFrame)
    assert df.shape == (0, 2)
    assert list(df.columns) == ['ts_code', 'trade_date']


def test_success_rows_and_api_error_code(monkeypatch):
    monkeypatch.setattr(
        'gateway.tushare_client.requests.post',
        lambda *a, **k: FakeResp(200, _ok_payload([['000001.SZ', '20260105']])),
    )
    df = pro_api('test-token-not-real').daily(ts_code='000001.SZ')
    assert df.shape == (1, 2)
    assert df.iloc[0]['ts_code'] == '000001.SZ'

    monkeypatch.setattr(
        'gateway.tushare_client.requests.post',
        lambda *a, **k: FakeResp(200, json.dumps({'code': 40101, 'msg': '请指定正确的接口名'})),
    )
    with pytest.raises(Exception, match='请指定正确的接口名'):
        pro_api('test-token-not-real').query('user')


def test_transport_error_raises(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError('dns fail')

    monkeypatch.setattr('gateway.tushare_client.requests.post', boom)
    with pytest.raises(TushareHttpError, match='请求失败'):
        pro_api('test-token-not-real').daily(ts_code='000001.SZ')


def test_sdk_probe_500_is_error_not_zero_rows(monkeypatch):
    from gateway import providers

    monkeypatch.setattr(
        'gateway.tushare_client.requests.post',
        lambda *a, **k: FakeResp(500, ''),
    )
    with pytest.raises(TushareHttpError, match='HTTP 500'):
        providers._sdk_probe('tushare', {'api_name': 'daily', 'kwargs': {'ts_code': '000001.SZ'}}, 'test-token-not-real')
