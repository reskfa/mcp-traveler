import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gateway import config, core, generic_data as g, providers, research
from gateway.app import app


@pytest.fixture
def home(tmp_path, monkeypatch):
    original = config.ROOT
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text((original / 'config.example.json').read_text())
    (tmp_path / '.env').write_text(
        'TUSHARE_TOKEN="tushare-test"\nWIND_API_KEY="wind-test-secret"\n'
        'IFIND_API_KEY="ifind-test-secret"\nTDX_API_KEY="tdx-test-secret"\n'
        'CHOICE_MX_KEY="choice-test-secret"\n'
    )
    monkeypatch.setattr(core, 'available', lambda *a: True)
    monkeypatch.setattr(core, 'record', lambda *a, **k: None)
    return tmp_path


def test_wind_tools_and_ifind_news_edb_routing(home):
    loaded = config.load()
    wind_servers = loaded['providers']['wind']['mcp_servers']
    assert 'wind_tools' in wind_servers
    assert wind_servers['wind_tools']['url'] == 'https://mcp.wind.com.cn/vserver_wind_tools/mcp/'

    srv, tool, args = providers.resolve_mcp_call('wind', wind_servers, 'market_search_tools', {'question': '半导体'})
    assert srv['url'] == 'https://mcp.wind.com.cn/vserver_wind_tools/mcp/'
    assert tool == 'market_search_tools'

    srv2, tool2, _ = providers.resolve_mcp_call('wind', wind_servers, 'get_stock_kline', {'windcode': '600519.SH'})
    assert srv2['url'] == 'https://mcp.wind.com.cn/vserver_stock_data/mcp/'
    assert tool2 == 'get_stock_kline'

    ifind_servers = loaded['providers']['ifind']['mcp_servers']
    assert 'news_data' in ifind_servers and 'edb_data' in ifind_servers
    nsrv, ntool, _ = providers.resolve_mcp_call('ifind', ifind_servers, 'search_news', {'query': '证监会'})
    assert nsrv['url'].endswith('hexin-ifind-ds-news-mcp') and ntool == 'search_news'
    esrv, etool, _ = providers.resolve_mcp_call('ifind', ifind_servers, 'fetch_edb', {'query': 'CPI'})
    assert esrv['url'].endswith('hexin-ifind-ds-edb-mcp') and etool == 'get_edb_data'

    # Aggregated iFinD host preserves search_securities/get_security_indicators without rewriting
    agg_servers = {'stock_data': {'url': 'https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-mcp', 'auth_header': 'Authorization', 'auth_prefix': ''}}
    asrv, atool, aargs = providers.resolve_mcp_call('ifind', agg_servers, 'search_securities', {'market': '股票', 'query': '高股息'})
    assert asrv['url'].endswith('/hexin-ifind-ds-mcp')
    assert atool == 'search_securities' and aargs.get('market') == '股票'


def test_meta_tools_excluded_from_generic_runnable():
    schema = {'type': 'object', 'properties': {'question': {'type': 'string'}}, 'required': ['question']}
    ann = {'readOnlyHint': True}
    assert not g.runnable({'name': 'market_search_tools', 'description': 'search', 'inputSchema': schema, 'annotations': ann})
    assert not g.runnable({'name': 'market_call_tool', 'description': 'call', 'inputSchema': schema, 'annotations': ann})


def test_readonly_native_policy_and_tdx_noise_stripping():
    # All curated Wind catalog tools and stock_data tools must be allowed
    for item in research.WIND_TOOLS_CATALOG:
        research.assert_native_tool_allowed('wind', 'market_call_tool', {'toolName': item['name'], 'arguments': '{}'})
    for t in research.WIND_STOCK_DATA_TOOLS:
        research.assert_native_tool_allowed('wind', t, {})

    # Mutating and UI tools must be blocked
    for bad in ('tdx_add_favorite', 'tdx_present_research_ui', 'tdx_open_data_function_panel', 'delete_user_item', 'place_order'):
        with pytest.raises(ValueError, match='禁止调用'):
            research.assert_native_tool_allowed('tdx', bad, {})
    with pytest.raises(ValueError, match='禁止调用'):
        research.assert_native_tool_allowed('wind', 'market_call_tool', {'toolName': 'create_order', 'arguments': '{}'})

    dirty = '正文内容。\n[MCP App候选元数据][最终呈现要求]{"presentationContextId":"pcid_123"}'
    assert research._strip_tdx_ui_noise(dirty) == '正文内容。'


def test_ask_research_company_brief_aggregates_and_persists(home, monkeypatch):
    calls = []
    long_analysis = '## 宁德时代动态\n\n' + ('深度分析内容。' * 500)

    async def fake_invoke(provider, query, timeout):
        call = query['native_call']
        calls.append((provider, call['tool'], call['arguments']))
        if provider == 'wind':
            inner = call['arguments'].get('toolName')
            if inner == 'stock_get_company_updates':
                return {'content': [{'type': 'text', 'text': json.dumps({'recentEvent': [{'abstract': '龙头稳固', 'content': long_analysis}]}, ensure_ascii=False)}]}
            if inner == 'stock_get_company_earnings_estimate':
                return {'content': [{'type': 'text', 'text': json.dumps({'一致评级': '买入', '一致目标价': 450}, ensure_ascii=False)}]}
            if inner == 'general_search_documents':
                return {'content': [{'type': 'text', 'text': json.dumps({'总数量': 1, '文档列表': [{'文档编号': 'DOC1', '文档标题': '宁德时代三季报点评'}]}, ensure_ascii=False)}]}
        if provider == 'ifind':
            return {'content': [{'type': 'text', 'text': json.dumps({'code': 1, 'data': '# 宁德时代财报摘要\n|ROE|24%|'}, ensure_ascii=False)}]}
        if provider == 'choice':
            return {'content': [{'type': 'text', 'text': json.dumps({'data': [{'columns': ['标题', '摘要', '发布时间', '来源'], 'items': [['大摩维持评级', '下调目标价至345港元', '2026-12-20', '金融界']]}]}, ensure_ascii=False)}]}
        if provider == 'tdx':
            return {'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'data': [['标题', '时间', '链接', '来源', '摘要'], ['固态电池环评公示', '2026-12-16', 'https://x.pdf', '申万宏源', '环评加速']]}, ensure_ascii=False) + '\n[MCP App候选元数据]{"presentationContextId":"abc"}'}]}
        raise RuntimeError('unexpected')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.ask_research(symbol='300750', mode='company_brief'))
    assert res['status'] == 'success'
    assert res['mode'] == 'company_brief'
    assert res['symbol'] == '300750.SZ'
    assert res['succeeded_count'] == 6
    assert res['any_truncated'] is True
    assert 'presentationContextId' not in json.dumps(res, ensure_ascii=False)

    # Evidence kinds are explicitly tagged
    by_mod = {s['module']: s for s in res['sources']}
    assert by_mod['updates']['evidence_kind'] == 'synthesized_brief'
    assert by_mod['updates']['truncated'] is True
    assert by_mod['earnings']['evidence_kind'] == 'research_report'
    assert by_mod['tdx_reports']['evidence_kind'] == 'research_report'

    # Full untruncated content persisted on disk
    md_path = Path(res['markdown_path'])
    json_path = Path(res['result_path'])
    assert md_path.exists() and json_path.exists()
    assert long_analysis in md_path.read_text()


def test_ask_research_topic_and_authoritative_news_and_fallback_qa(home, monkeypatch):
    seen = []

    async def fake_invoke(provider, query, timeout):
        call = query['native_call']
        seen.append((provider, call['tool'], call['arguments']))
        if provider == 'wind':
            inner = call['arguments'].get('toolName')
            if inner == 'stock_get_market_narratives':
                return {'content': [{'type': 'text', 'text': json.dumps({'叙事列表': [{'子叙事ID': 198, '子叙事主题': '具身智能', '叙事起始日期': '2026-12-18', '子叙事摘要': '加速量产', '逻辑链': 'A -> B'}]}, ensure_ascii=False)}]}
            return {'content': [{'type': 'text', 'text': json.dumps({'data': {'data': [{'columns': [{'name': '简称'}], 'rows': [['宁德时代']]}]}}, ensure_ascii=False)}]}
        if provider == 'ifind':
            return {'content': [{'type': 'text', 'text': json.dumps({'code': 1, 'data': json.dumps([{'资讯标题': '主板并购重组公示', '新闻来源': '中国证监会网站', '日期': '2026-12-18', '资讯内容': '证监会公示内容', 'URL': 'https://www.csrc.gov.cn/x'}], ensure_ascii=False)}, ensure_ascii=False)}]}
        if provider == 'choice':
            return {'content': [{'type': 'text', 'text': json.dumps({'data': [{'columns': ['标题', '摘要', '发布时间', '来源'], 'items': [['并购重组推进', '政策利好', '2026-12-18', '证券时报']]}]}, ensure_ascii=False)}]}
        return {'content': [{'type': 'text', 'text': 'ok'}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)

    # 1. Market narratives topic
    nar = asyncio.run(research.ask_research(topic='market_narratives', providers=['wind', 'ifind']))
    assert nar['status'] == 'success'
    assert nar['mode'] == 'topic_brief'
    assert any('具身智能' in s['preview'] for s in nar['sources'])

    # 2. Fallback QA with CSRC regulatory question automatically sets data_source='中国证监会'
    seen.clear()
    csrc = asyncio.run(research.ask_research(question='证监会近期并购重组监管政策与公示', providers=['ifind', 'choice']))
    assert csrc['status'] == 'success'
    ifind_call = next(args for p, t, args in seen if p == 'ifind' and t == 'search_news')
    assert ifind_call['data_source'] == '中国证监会'
    assert next(s for s in csrc['sources'] if s['provider'] == 'ifind')['evidence_kind'] == 'authoritative_news'


def test_screen_securities_cross_source_consensus(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        if provider == 'choice':
            payload = {'data': [{'columns': ['代码', '名称', '股息率(%)'], 'items': [['600066', '宇通客车', '7.65'], ['603444', '吉比特', '4.62']]}]}
            return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]}
        if provider == 'wind':
            payload = {'columnNames': ['Wind代码', '证券简称', '股息率'], 'rows': [['600066.SH', '宇通客车', 7.6], ['600519.SH', '贵州茅台', 3.5]]}
            return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]}
        if provider == 'tdx':
            md = '| 序号 | sec_code | sec_name |\n| --- | --- | --- |\n| 1 | 600066 | 宇通客车 |\n| 2 | 600219 | 南山铝业 |'
            return {'content': [{'type': 'text', 'text': md}]}
        raise RuntimeError('ifind timeout')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.screen_securities(query='股息率大于4%的A股', scope='stock'))
    assert res['status'] == 'success'
    assert res['consensus_symbols'][0]['symbol'] == '600066.SH'
    assert res['consensus_symbols'][0]['count'] == 3
    assert Path(res['csv_path']).exists()
    assert Path(res['result_path']).exists()
    # Error isolation: ifind failed without breaking other sources
    assert any(s['provider'] == 'ifind' and s['status'] == 'error' for s in res['sources'])


def test_mcp_native_invoke_catalog_search_and_wind_autowrap(home, monkeypatch):
    seen = []

    async def fake_invoke(provider, query, timeout):
        call = query['native_call']
        seen.append((provider, call['tool'], call['arguments']))
        if call['tool'] == 'market_search_tools':
            return {'content': [{'type': 'text', 'text': json.dumps({'rows': [['general_get_document', 'vserver_finance_data', '0.9', '读取研报全文', {'type': 'object'}]]}, ensure_ascii=False)}]}
        if call['tool'] == 'market_call_tool':
            return {'content': [{'type': 'text', 'text': json.dumps({'文档标题': '宁德时代季报点评', '发布时间': '2026-11-25', '来源': '太平洋证券', '文档内容': '收入高速增长。'}, ensure_ascii=False)}]}
        raise RuntimeError('unexpected')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    monkeypatch.setattr(research, 'ensure_tools', lambda prov, refresh=False: asyncio.sleep(0, result=([{'name': 'get_stock_kline', 'description': 'K线', 'inputSchema': {'properties': {'windcode': {}}}}], None)))

    cat = asyncio.run(research.mcp_native_invoke(provider='wind', action='catalog'))
    assert cat['status'] == 'success'
    assert cat['wind_tools_configured'] is True
    assert cat['wind_tools_count'] >= 25

    srch = asyncio.run(research.mcp_native_invoke(provider='wind', action='search', query='研报全文'))
    assert srch['count'] == 1
    assert srch['matches'][0]['tool_name'] == 'general_get_document'

    inv = asyncio.run(research.mcp_native_invoke(
        provider='wind', action='invoke', tool_name='general_get_document',
        arguments={'documentType': 'rpp', 'documentId': 'DOC1'},
    ))
    assert inv['status'] == 'success'
    assert '收入高速增长' in inv['preview']
    assert seen[-1][1] == 'market_call_tool'
    assert seen[-1][2]['toolName'] == 'general_get_document'
    assert Path(inv['result_path']).exists()


def test_research_http_endpoints(home, monkeypatch):
    async def fake_ask(req):
        return {'status': 'success', 'mode': req.mode, 'symbol': req.symbol}

    async def fake_screen(req):
        return {'status': 'success', 'query': req.query, 'scope': req.scope}

    async def fake_native(req):
        return {'status': 'success', 'provider': req.provider, 'action': req.action}

    monkeypatch.setattr(research, 'run_ask_research', fake_ask)
    monkeypatch.setattr(research, 'run_screen_securities', fake_screen)
    monkeypatch.setattr(research, 'run_mcp_native_invoke', fake_native)

    client = TestClient(app)
    r1 = client.post('/api/research/ask', json={'symbol': '300750.SZ', 'mode': 'company_brief'})
    assert r1.status_code == 200 and r1.json()['symbol'] == '300750.SZ'
    r2 = client.post('/api/research/screen', json={'query': '高股息A股', 'scope': 'stock'})
    assert r2.status_code == 200 and r2.json()['scope'] == 'stock'
    r3 = client.post('/api/research/native', json={'provider': 'wind', 'action': 'catalog'})
    assert r3.status_code == 200 and r3.json()['action'] == 'catalog'
