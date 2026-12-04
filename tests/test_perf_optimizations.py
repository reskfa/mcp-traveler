"""Tests for HTTP MCP session pooling, Choice parallel batching/caching, HTBR/Efund optimizations, and ETF capabilities."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from gateway import config, core, efund, explorer, generic_data, htbr, mcp_pool, sdk_catalog


def test_mcp_pool_reuses_handshake_and_recovers_expired_session(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    config.write_json(tmp_path / 'config.json', {
        'global_route': ['choice'],
        'routes': {},
        'providers': {
            **{n: {'enabled': False, 'timeout_seconds': 10} for n in config.PROVIDERS},
            'choice': {
                'enabled': True,
                'timeout_seconds': 10,
                'mcp_servers': {'default': {'url': 'https://choice.mock/mcp', 'auth_header': 'apikey', 'auth_prefix': ''}},
            },
        },
    })
    monkeypatch.setattr(config, 'secrets', lambda: {'CHOICE_MX_KEY': 'test_choice_secret'})

    calls: list[tuple[str, str | None]] = []
    expire_once = {'flag': True}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        method = body['method']
        sid = request.headers.get('Mcp-Session-Id')
        calls.append((method, sid))
        if method == 'initialize':
            new_sid = f'sid-{sum(1 for m, _ in calls if m == "initialize")}'
            return httpx.Response(
                200,
                headers={'Mcp-Session-Id': new_sid},
                json={'jsonrpc': '2.0', 'id': body['id'], 'result': {'protocolVersion': '2024-11-05'}},
            )
        if method == 'notifications/initialized':
            return httpx.Response(202, json={})
        if method == 'tools/call':
            # Simulate session expiry on the 3rd tools/call
            tool_calls = sum(1 for m, _ in calls if m == 'tools/call')
            if tool_calls == 3 and expire_once['flag']:
                expire_once['flag'] = False
                return httpx.Response(404, text='session expired')
            return httpx.Response(
                200,
                json={'jsonrpc': '2.0', 'id': body['id'], 'result': {'content': [{'type': 'text', 'text': f'ok:{sid}'}]}},
            )
        raise AssertionError(method)

    transport = httpx.MockTransport(handler)
    orig_client_cls = mcp_pool.httpx.AsyncClient
    monkeypatch.setattr(
        mcp_pool.httpx,
        'AsyncClient',
        lambda **kw: orig_client_cls(transport=transport, **{k: v for k, v in kw.items() if k != 'transport'}),
    )

    async def run():
        r1 = await mcp_pool.invoke_mcp_fast('choice', {'generic_call': {'tool': 'mx_fund_finance_data', 'arguments': {'query': 'a'}}}, 10)
        r2 = await mcp_pool.invoke_mcp_fast('choice', {'generic_call': {'tool': 'mx_fund_finance_data', 'arguments': {'query': 'b'}}}, 10)
        r3 = await mcp_pool.invoke_mcp_fast('choice', {'generic_call': {'tool': 'mx_fund_finance_data', 'arguments': {'query': 'c'}}}, 10)
        await mcp_pool.close_all()
        return r1, r2, r3

    r1, r2, r3 = asyncio.run(run())
    assert r1['content'][0]['text'] == 'ok:sid-1'
    assert r2['content'][0]['text'] == 'ok:sid-1'
    # 3rd call got 404 -> re-handshaked -> succeeded with sid-2
    assert r3['content'][0]['text'] == 'ok:sid-2'
    init_count = sum(1 for m, _ in calls if m == 'initialize')
    assert init_count == 2  # initial handshake + 1 recovery handshake (NOT 3!)


def test_choice_explore_concurrent_and_per_symbol_history_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    config.write_json(tmp_path / 'config.json', {
        'global_route': ['choice'],
        'routes': {},
        'providers': {name: {'enabled': True, 'timeout_seconds': 10} for name in config.PROVIDERS},
        'market': {'panel_route': ['choice']},
    })
    monkeypatch.setattr(core, 'available', lambda *a, **k: True)
    monkeypatch.setattr(core, 'record', lambda *a, **k: None)

    invoked_queries: list[str] = []

    async def fake_invoke(name, query, timeout):
        text = query['generic_call']['arguments']['query']
        invoked_queries.append(text)
        codes = [s for s in ('510300.SH', '159915.SZ', '588000.SH') if s in text]
        sheets = [{
            'columns': [f'基金({c})', '2025-11-03(日)'],
            'items': [['小单净流入资金', '100万元'], ['总市值', '10亿元']],
        } for c in codes]
        return {'content': [{'type': 'text', 'text': json.dumps({'data': sheets})}]}

    async def fake_ensure(provider):
        return ([{
            'name': 'mx_fund_finance_data',
            'description': '基金数据浏览器 ETF',
            'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']},
        }], None)

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(explorer, 'ensure_tools', fake_ensure)

    # First call: 2 historical symbols -> fetched & cached per symbol
    req1 = explorer.ExploreFieldRequest(
        request='小单净流入资金和总市值',
        symbols=['510300.SH', '159915.SZ'],
        start_date='2025-11-03', end_date='2025-11-03',
        providers=['choice'], scope='etf',
    )
    res1 = asyncio.run(explorer.explore_field(req1))
    assert res1['results'][0]['status'] == 'ok'
    assert len(invoked_queries) == 1

    # Second call: [510300.SH, 159915.SZ, 588000.SH] -> first 2 hit disk cache, only 588000.SH hits remote!
    req2 = explorer.ExploreFieldRequest(
        request='小单净流入资金和总市值',
        symbols=['510300.SH', '159915.SZ', '588000.SH'],
        start_date='2025-11-03', end_date='2025-11-03',
        providers=['choice'], scope='etf',
    )
    res2 = asyncio.run(explorer.explore_field(req2))
    r2 = res2['results'][0]
    assert r2['status'] == 'ok'
    assert r2['coverage'].get('cache_hits') == 2
    assert len(invoked_queries) == 2
    assert '588000.SH' in invoked_queries[1]
    assert '510300.SH' not in invoked_queries[1]
    assert '159915.SZ' not in invoked_queries[1]


def test_htbr_persists_inner_code_and_caches_closed_history_and_retries_429(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(htbr, 'MIN_INTERVAL_SECONDS', 0.0)
    monkeypatch.setattr(htbr, '_FORCE_DISK_CACHE', True)
    monkeypatch.setattr(htbr, '_inner_code_loaded_root', '')
    htbr._inner_code_cache.clear()
    htbr._token_cache.update({'token': 'tok', 'expires_at': 9999999999.0, 'api_key_hash': '20:9999'})
    monkeypatch.setattr(config, 'secrets', lambda: {'HTBR_API_KEY': 'secret_htbr_key_9999'})

    api_calls: list[str] = []
    first_flow_429 = {'flag': True}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        api_calls.append(path)
        if 'fund-resolve' in path:
            return httpx.Response(200, json={'success': True, 'data': [{'secuCode': '510300', 'innerCode': 'INNER_300'}]})
        if 'etf-capital-flow' in path:
            if first_flow_429['flag']:
                first_flow_429['flag'] = False
                return httpx.Response(429, text='RATE_LIMITED')
            return httpx.Response(200, json={'success': True, 'data': [{'fundCode': '510300', 'tradingDay': '20251103', 'smallNetBuyValue': 123.4}]})
        raise AssertionError(path)

    transport = httpx.MockTransport(handler)
    orig_cls = htbr._ORIG_ASYNC_CLIENT
    monkeypatch.setattr(
        htbr.httpx,
        'AsyncClient',
        lambda **kw: orig_cls(transport=transport, **{k: v for k, v in kw.items() if k != 'transport'}),
    )

    # 1. Resolve inner code -> persisted to disk
    inner1 = asyncio.run(htbr.resolve_inner_code('510300.SH'))
    assert inner1 == 'INNER_300'
    assert (tmp_path / 'local/cache/htbr_inner_codes.json').exists()

    # Clear memory cache to simulate process restart -> loads from disk without HTTP call
    htbr._inner_code_cache.clear()
    htbr._inner_code_loaded_root = ''
    resolve_calls_before = len(api_calls)
    inner2 = asyncio.run(htbr.resolve_inner_code('510300.SH'))
    assert inner2 == 'INNER_300'
    assert len(api_calls) == resolve_calls_before

    # 2. First historical flow hits 429 -> retries automatically -> succeeds and caches
    res1 = asyncio.run(htbr.query_etf_capital_flow('510300.SH', start_date='2025-11-03', end_date='2025-11-03', report=False))
    assert res1['status'] == 'ok'
    assert res1['row_count'] == 1
    calls_after_first = len(api_calls)

    # 3. Second call for same closed history hits disk cache with 0 HTTP calls
    res2 = asyncio.run(htbr.query_etf_capital_flow('510300.SH', start_date='2025-11-03', end_date='2025-11-03', report=False))
    assert res2['status'] == 'ok'
    assert res2.get('cache_hit') is True
    assert len(api_calls) == calls_after_first


def test_efund_screen_advanced_fetch_all_paginates_and_dedupes(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    monkeypatch.setattr(config, 'secrets', lambda: {'EFUND_API_KEY': 'secret_efund_key_8888'})

    pages_seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        pg = int(body.get('page', 1))
        pages_seen.append(pg)
        if pg == 1:
            rows = [{'trdCode': f'51{i:04d}', 'fundScale': 1e8 + i} for i in range(100)]
        elif pg == 2:
            rows = [{'trdCode': f'51{i:04d}', 'fundScale': 1e8 + i} for i in range(100, 200)]
        else:
            # Include one duplicate from page 2 to verify deduplication
            rows = [{'trdCode': '510199', 'fundScale': 1e8 + 199}] + [
                {'trdCode': f'51{i:04d}', 'fundScale': 1e8 + i} for i in range(200, 235)
            ]
        return httpx.Response(200, json={'success': True, 'code': '0000', 'data': {'totalNum': 235, 'pageNum': pg, 'pageSize': 100, 'data': rows}})

    transport = httpx.MockTransport(handler)
    orig_cls = efund._ORIG_ASYNC_CLIENT
    monkeypatch.setattr(
        efund.httpx,
        'AsyncClient',
        lambda **kw: orig_cls(transport=transport, **{k: v for k, v in kw.items() if k != 'transport'}),
    )

    res = asyncio.run(efund.search_etf_advanced(fetch_all=True))
    assert res['status'] == 'ok'
    assert res['full_row_count'] == 235
    assert sorted(pages_seen) == [1, 2, 3]
    assert res['summary']['fetch_all'] is True
    assert res['summary']['fetched_pages'] == 3
    assert Path(res['csv_path']).exists()


def test_search_capabilities_accepts_etf_and_sdk_filters_macro_fx(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    config.write_json(tmp_path / 'config.json', {
        'global_route': ['choice'],
        'routes': {},
        'providers': {n: {'enabled': False, 'timeout_seconds': 10} for n in config.PROVIDERS},
    })
    res = asyncio.run(generic_data.search_capabilities('ETF小单净流入', market_hint='etf'))
    assert res['query'] == 'ETF小单净流入'

    monkeypatch.setattr(
        sdk_catalog,
        'load_akshare_catalog',
        lambda: [
            {'api_name': 'macro_fx_sentiment', 'title': '外汇情绪市场指标', 'category': 'other', 'description': '全市场净流入情绪指标'},
            {'api_name': 'fund_etf_spot_em', 'title': 'ETF实时行情', 'category': 'etf', 'description': 'ETF成交额最新市值'},
        ],
    )
    cands = sdk_catalog.search_sdk_candidates('akshare', '全市场ETF小单净流入和当前市值', scope='etf', limit=5)
    assert all(c['api_name'] != 'macro_fx_sentiment' for c in cands)
    assert cands[0]['api_name'] == 'fund_etf_spot_em'


def test_normalize_exploration_rows_cleans_dash_placeholders_in_amount_cols():
    from gateway import parsing
    rows = [
        {'证券代码': '510300.SH', '成交额': '24.56亿', '总市值': '2298.35亿'},
        {'证券代码': '513790.SH', '成交额': '-', '总市值': '-(更新于-)'},
        {'证券代码': '562760.SH', '成交额': '--', '总市值': '暂无'},
    ]
    out, units, _ = parsing.normalize_exploration_rows(rows)
    assert units == {'成交额': '元', '总市值': '元'}
    assert out[0]['成交额'] == pytest.approx(2_456_000_000)
    assert out[1]['成交额'] is None
    assert out[1]['总市值'] is None
    assert out[2]['成交额'] is None
    assert out[2]['总市值'] is None

