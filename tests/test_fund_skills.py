from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway import app as app_mod
from gateway import config, efund, fund_skills, htbr, yingmi


@pytest.fixture
def home(tmp_path, monkeypatch):
    original = config.ROOT
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text((original / 'config.example.json').read_text())
    (tmp_path / '.env').write_text(
        'TUSHARE_TOKEN="tushare-test"\nWIND_API_KEY="wind-test"\n'
        'IFIND_API_KEY="ifind-test"\nTDX_API_KEY="tdx-test"\n'
        'CHOICE_MX_KEY="choice-test"\nHTBR_API_KEY="htbr-test"\n'
        'EFUND_API_KEY="efund-test"\nYINGMI_API_KEY="yingmi-test"\n'
    )
    return tmp_path


class _FakeAsyncClient:
    """Minimal httpx.AsyncClient drop-in for deterministic unit tests."""

    def __init__(self, handler, *args, **kwargs):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, headers=None, params=None):
        return self._handler('GET', url, headers=headers, params=params, json_body=None)

    async def post(self, url, headers=None, params=None, json=None):
        return self._handler('POST', url, headers=headers, params=params, json_body=json)


def _resp(status_code: int, payload: dict) -> httpx.Response:
    return httpx.Response(status_code, json=payload, request=httpx.Request('POST', 'https://mock.local'))


def test_htbr_token_cache_and_401_retry(monkeypatch):
    monkeypatch.setattr(htbr, 'MIN_INTERVAL_SECONDS', 0.0)
    htbr._token_cache.update({'token': None, 'expires_at': 0.0, 'api_key_hash': ''})
    htbr._inner_code_cache.clear()
    monkeypatch.setattr(config, 'secrets', lambda: {'HTBR_API_KEY': 'secret_htbr_key_9999'})

    calls = []

    def handler(method, url, headers, params, json_body):
        calls.append((method, url, headers, json_body))
        if url.endswith('/auth/token'):
            n = sum(1 for c in calls if c[1].endswith('/auth/token'))
            return _resp(200, {'data': {'accessToken': f'tok_{n}', 'expiresIn': 86400}})
        if url.endswith('/business/etf-active-list:invoke'):
            if headers.get('Authorization') == 'Bearer tok_1':
                return _resp(401, {'message': 'expired'})
            return _resp(200, {'success': True, 'dataSource': 'gildata-jydb', 'data': [{'secuCode': '510300'}]})
        raise AssertionError(f'unexpected url {url}')

    monkeypatch.setattr(htbr.httpx, 'AsyncClient', lambda *a, **kw: _FakeAsyncClient(handler))
    res = asyncio.run(htbr.invoke('etf-active-list', {}))
    assert res['status'] == 'ok'
    assert res['row_count'] == 1
    assert res['data'][0]['secuCode'] == '510300'
    # Should have fetched token twice (initial + 401 refresh)
    assert sum(1 for c in calls if c[1].endswith('/auth/token')) == 2


def test_htbr_high_level_wrappers_and_inner_code_resolution(monkeypatch):
    monkeypatch.setattr(htbr, 'MIN_INTERVAL_SECONDS', 0.0)
    htbr._token_cache.update({'token': 'cached_tok', 'expires_at': 9999999999.0, 'api_key_hash': '20:9999'})
    htbr._inner_code_cache.clear()
    monkeypatch.setattr(config, 'secrets', lambda: {'HTBR_API_KEY': 'secret_htbr_key_9999'})

    captured = []

    def handler(method, url, headers, params, json_body):
        captured.append((url, json_body))
        if url.endswith('/business/fund-resolve:invoke'):
            return _resp(200, {'data': {'candidates': [{'innerCode': '4848', 'secuCode': '510300', 'gilCode': '510300.OF'}]}})
        if url.endswith('/business/etf-pr-components:invoke'):
            return _resp(200, {'data': {'records': [{'secuCode': '600519', 'weight': 5.2}]}})
        if url.endswith('/business/etf-capital-flow:invoke'):
            return _resp(200, {'data': {'records': [{'tradingDay': '2026-11-20', 'netInflow': 1234.5}]}})
        if url.endswith('/business/etf-margin:invoke'):
            return _resp(200, {'data': {'records': [{'endDate': '2026-11-20', 'financeBalance': 9876.0}]}})
        if url.endswith('/business/fund-return-risk:invoke'):
            return _resp(200, {'data': {'records': [{'secuCode': '510300', 'indexName': 'Sharpe', 'value': 1.25}]}})
        raise AssertionError(f'unexpected url {url}')

    monkeypatch.setattr(htbr.httpx, 'AsyncClient', lambda *a, **kw: _FakeAsyncClient(handler))

    pcf = asyncio.run(htbr.query_etf_pcf('510300.SH', mode='latest'))
    assert pcf['inner_code'] == '4848'
    assert pcf['data'][0]['secuCode'] == '600519'

    flow = asyncio.run(htbr.query_etf_capital_flow('510300.SH', start_date='2026-11-01', end_date='2026-11-20'))
    assert flow['row_count'] == 1
    flow_req = next(b for u, b in captured if u.endswith('/business/etf-capital-flow:invoke'))
    assert flow_req == {'fundCode': '510300.OF', 'beginDate': '20261101', 'endDate': '20261120'}

    margin = asyncio.run(htbr.query_etf_margin('510300', start_date='2026-11-01', end_date='2026-11-20'))
    assert margin['inner_code'] == '4848'
    # fund-resolve should have been called only once thanks to _inner_code_cache
    assert sum(1 for u, _ in captured if u.endswith('/business/fund-resolve:invoke')) == 1

    rr = asyncio.run(htbr.query_fund_return_risk(['510300.SH'], indices=['Sharpe']))
    assert rr['symbols'] == ['510300']
    assert rr['data'][0]['value'] == 1.25


def test_htbr_rejects_unknown_api_id():
    with pytest.raises(ValueError, match='不支持的华泰柏瑞接口'):
        asyncio.run(htbr.invoke('not-a-real-api', {}))


def test_efund_wrappers_whitelist_and_csv_truncation(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'secrets', lambda: {'EFUND_API_KEY': 'secret_efund_key_8888'})
    monkeypatch.setattr(config, 'ROOT', tmp_path)

    captured = []

    def handler(method, url, headers, params, json_body):
        captured.append((method, url, headers, params, json_body))
        assert headers['Authorization'] == 'Bearer secret_efund_key_8888'
        assert headers['X-Caller-Type'] == 'external'
        if url.endswith('/skill/v3/search/etf-by-stock'):
            rows = [{'trdCode': f'51{i:04d}', 'fundName': f'ETF{i}', 'holdRatio': round(10.0 - i * 0.1, 2)} for i in range(60)]
            return _resp(200, {'success': True, 'code': '0000', 'data': {'totalCount': 60, 'list': rows}})
        if url.endswith('/skill/v3/etf/detail'):
            assert params == {'fundCodes': '510300,159915'}
            return _resp(200, {'success': True, 'code': '0000', 'data': {'serverTime': 123, 'data': [{'fundCode': '510300', 'fundScale': 30000000}]}})
        if url.endswith('/skill/v3/index/dividend-ratio/000300'):
            return _resp(200, {'success': True, 'code': '0000', 'data': {'indexCode': '000300', 'dividendRatio': 2.85}})
        raise AssertionError(f'unexpected url {url}')

    monkeypatch.setattr(efund.httpx, 'AsyncClient', lambda *a, **kw: _FakeAsyncClient(handler))

    by_stock = asyncio.run(efund.search_etf_by_stock(['600519.SH'], page_size=60))
    assert by_stock['row_count'] == 60
    assert by_stock['truncated'] is True
    assert len(by_stock['data']) == 50
    assert Path(by_stock['csv_path']).exists()
    assert 'secret_efund_key_8888' not in json.dumps(by_stock)

    detail = asyncio.run(efund.query_etf_detail(['510300.SH', '159915.SZ']))
    assert detail['row_count'] == 1
    assert '万元' in detail['unit_note']

    div = asyncio.run(efund.invoke('GET', '/skill/v3/index/dividend-ratio/000300'))
    assert div['data']['dividendRatio'] == 2.85

    with pytest.raises(ValueError, match='不支持的易方达接口路径'):
        asyncio.run(efund.invoke('GET', '/skill/v3/evil/path'))


def test_fund_skills_rest_endpoints(home, monkeypatch):
    client = TestClient(app_mod.app, raise_server_exceptions=True)

    r_cat = client.get('/api/fund-skills/catalog')
    assert r_cat.status_code == 200
    body = r_cat.json()
    assert body['extensions']['htbr']['count'] == 67
    assert body['extensions']['efund']['count'] >= 40

    r_cfg = client.get('/api/config')
    assert r_cfg.status_code == 200
    assert 'htbr' in r_cfg.json()['extensions']
    assert 'efund' in r_cfg.json()['extensions']
    assert 'yingmi' in r_cfg.json()['extensions']

    async def fake_probe(name):
        return {'provider': name, 'ok': True, 'latency_ms': 12, 'message': 'ok'}

    monkeypatch.setattr(fund_skills, 'probe_extension', fake_probe)
    r_test = client.post('/api/extensions/efund/test', json={})
    assert r_test.status_code == 200
    assert r_test.json()['ok'] is True

    r_ym_test = client.post('/api/extensions/yingmi/test', json={})
    assert r_ym_test.status_code == 200
    assert r_ym_test.json()['ok'] is True


def test_yingmi_rpc_wrappers_and_sse_parsing(monkeypatch):
    monkeypatch.setattr(config, 'secrets', lambda: {'YINGMI_API_KEY': 'secret_ym_key_7777'})
    yingmi._tools_cache.update({'fetched_at': 0.0, 'tools': []})

    captured = []

    def handler(method, url, headers, params, json_body):
        assert headers['x-api-key'] == 'secret_ym_key_7777'
        captured.append(json_body)
        rpc_method = json_body['method']
        if rpc_method == 'tools/list':
            return _resp(200, {'jsonrpc': '2.0', 'id': json_body['id'], 'result': {'tools': [
                {'name': 'GetLatestQuotations', 'description': '市场温度计', 'inputSchema': {'properties': {'calDate': {}}, 'required': []}},
            ]}})
        tname = json_body['params']['name']
        if tname == 'GetLatestQuotations':
            sse = 'event: message\ndata: ' + json.dumps({
                'jsonrpc': '2.0', 'id': json_body['id'],
                'result': {'content': [{'type': 'text', 'text': json.dumps({'calDate': '2026-11-30', 'temperatureList': [{'indexName': '沪深300', 'temperature': 7.36}]})}]},
            }) + '\n\n'
            return httpx.Response(200, content=sse.encode('utf-8'), headers={'content-type': 'text/event-stream'}, request=httpx.Request('POST', url))
        if tname == 'GetFundDiagnosis':
            return _resp(200, {'jsonrpc': '2.0', 'id': json_body['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps({'fundSummary': {'name': '沪深300ETF'}})}]}})
        if tname == 'getFundBrinsonIndicator':
            return _resp(200, {'jsonrpc': '2.0', 'id': json_body['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps({'allocation': 0.02, 'selection': 0.03})}]}})
        if tname == 'DiagnoseFundPortfolio':
            return _resp(200, {'jsonrpc': '2.0', 'id': json_body['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps({'score': 4.5})}]}})
        if tname == 'GetFundsCorrelation':
            return _resp(200, {'jsonrpc': '2.0', 'id': json_body['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps({'matrix': [[1.0, 0.3], [0.3, 1.0]]})}]}})
        if tname == 'SearchManagerViewpoint':
            return _resp(200, {'jsonrpc': '2.0', 'id': json_body['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps({'list': [{'title': 'AI 行业观点'}]})}]}})
        raise AssertionError(f'unexpected tool {tname}')

    monkeypatch.setattr(yingmi.httpx, 'AsyncClient', lambda *a, **kw: _FakeAsyncClient(handler))

    tools = asyncio.run(yingmi.list_tools())
    assert len(tools) == 1 and tools[0]['name'] == 'GetLatestQuotations'

    temp = asyncio.run(yingmi.query_market_temperature('2026-11-30'))
    assert temp['status'] == 'ok'
    assert temp['data'][0]['temperature'] == 7.36

    diag = asyncio.run(yingmi.diagnose_fund('510300.SH', include_attribution=True))
    assert diag['fund_code'] == '510300'
    assert diag['attribution_type'] == 'brinson'
    assert diag['attribution']['selection'] == 0.03

    port = asyncio.run(yingmi.diagnose_portfolio([{'symbol': '510300.SH', 'amount': 50000}, {'fundCode': '511010', 'amount': 50000}], include_correlation=True))
    assert port['diagnosis']['score'] == 4.5
    assert port['correlation']['matrix'][0][1] == 0.3

    vp = asyncio.run(yingmi.search_research_content(keyword='AI', kind='viewpoint'))
    assert vp['row_count'] == 1
    assert 'secret_ym_key_7777' not in json.dumps(vp)
