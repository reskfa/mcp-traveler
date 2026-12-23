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


def test_screen_securities_historical_date_is_unverified(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        if provider == 'choice':
            payload = {'data': [{'columns': ['代码', '名称', '最新价'], 'items': [['600000', '浦发银行', '1.15'], ['000001', '平安银行', '1.18']]}]}
            return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]}
        if provider == 'tdx':
            md = '| 序号 | sec_code | sec_name |\n| --- | --- | --- |\n| 1 | 600000 | 浦发银行 |\n| 2 | 000001 | 平安银行 |'
            return {'content': [{'type': 'text', 'text': md}]}
        raise RuntimeError('筛选调用超时')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.screen_securities(
        query='2023年6月30日收盘价小于等于1.2元的A股',
        scope='stock',
        providers=['choice', 'ifind', 'tdx'],
    ))
    assert res['status'] == 'unverified'
    assert res['status'] != 'success'
    assert res['full_row_count'] >= 2
    by_provider = {s['provider']: s for s in res['sources']}
    assert by_provider['choice']['status'] == 'ok'
    assert by_provider['tdx']['status'] == 'ok'
    assert by_provider['ifind']['status'] == 'error'
    assert '历史日期' in '\n'.join(res['notes'])
    assert '未被网关核验' in '\n'.join(res['notes'])
    assert '历史日期' in (by_provider['choice'].get('note') or '')
    assert Path(res['csv_path']).exists()


def test_screen_query_dates_ignore_price_numbers():
    assert research._screen_has_unverified_historical_date('股息率大于4%的A股') is False
    assert research._screen_has_unverified_historical_date('收盘价小于等于1.2元的A股') is False
    assert research._screen_has_unverified_historical_date('2023年6月30日收盘价小于等于1.2元的A股') is True
    assert research._screen_has_unverified_historical_date('2023-06-30收盘价<=1.2') is True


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


SAVED_WIND_EMPTY = '没找到数据'
SAVED_IFIND_EMPTY = {
    'code': 1,
    'msg': 'success',
    'data': {'answer': '查询结果为空'},
}
SAVED_TDX_ENTITY_ERROR = 'HTTP error 400\nResponse: {"detail":"未找到相关的实体"}'
SAVED_CHOICE_CSI2000_SUBSTITUTE = {
    'data': [
        {
            'columns': ['中证2000(932000.CSI)', '2026-12-18'],
            'items': [
                ['市净率PB(LF)', '1.85'],
                ['市销率PS(TTM)', '1.42'],
                ['市盈率PE(TTM)', '28.6'],
            ],
            'sheetName': '中证2000估值',
        },
        {
            'columns': ['指标', '2026-11-23至2026-12-21'],
            'items': [['市净率PB(LF)百分位', '42.1%']],
            'sheetName': '估值分位',
        },
        {
            'columns': ['基金类型', '数量', '占比'],
            'items': [['股票型', '1234', '12%'], ['混合型', '2345', '23%']],
            'sheetName': '基金分类汇总',
        },
    ],
}
SAVED_WIND_INDEX_FUNDAMENTALS = {
    'data': [
        {
            'columns': ['指标', '2026-12-18'],
            'items': [
                ['市净率PB', '1.7928'],
                ['市销率PS', '1.6082'],
                ['股息率', '0.7291%'],
                ['市盈率PE', None],
            ],
        },
        {
            'columns': ['日期', '指标', '分位数', '市盈率', '序号', '最大序号', '发布日'],
            'items': [[
                '2022-04-14', '最新市盈率在发布以来的分位数', '55.5556%',
                '1963.0184', 16, 28, '2021-03-08',
            ]],
        },
    ],
}
# Saved Choice ask_research payload b7639d605c5d41bc92a6109c0eee0547:
# nine identical identity columns plus a fund-classification sidecar.
SAVED_CHOICE_CSI2000_NINE_COLS = {
    'data': [
        {
            'columns': ['中证2000(932000.CSI)(指数)'] * 9,
            'items': [
                ['市净率PB(LF)', '1.85', '', '', '', '', '', '', ''],
                ['市销率PS(TTM)', '1.42', '', '', '', '', '', '', ''],
                ['市盈率PE(TTM)', '28.6', '', '', '', '', '', '', ''],
            ],
            'sheetName': '中证2000估值',
        },
        {
            'columns': ['指标', '2026-11-23至2026-12-21'],
            'items': [['市净率PB(LF)百分位', '42.1%']],
            'sheetName': '估值分位',
        },
        {
            'columns': ['东财一级分类', '基金分类只数'],
            'items': [['股票型', '1203'], ['混合型', '3456']],
            'sheetName': '基金分类',
        },
    ],
}
# Saved Wind get_index_fundamentals wide table: current metrics in dated column
# names, PE null, listing date 2021-03-08; percentile table dated 2022-04-14.
SAVED_WIND_INDEX_FUNDAMENTALS_WIDE = {
    'data': [
        {
            'columns': [
                '2026年12月18日市盈率',
                '2026年12月18日市净率',
                '2026年12月18日市销率',
                '2026年12月18日股息率',
                '发布日期',
            ],
            'items': [[None, '1.7928', '1.6082', '0.7291%', '2021-03-08']],
        },
        {
            'columns': ['日期', '最新市盈率在发布以来的分位数', '市盈率', '序号', '最大序号'],
            'items': [['2022-04-14', '55.5556%', '1963.0184', 16, 28]],
        },
    ],
}
INDEX_QA = '万得微盘股指数868008.WI的PE、PB、PS、股息率及上市以来近5年近3年分位，加权方式'


def test_empty_vendor_phrases_are_exact_not_substring():
    assert research._is_empty_vendor_text('没找到数据', None) is True
    assert research._is_empty_vendor_text('  查询结果为空  ', None) is True
    ifind = json.dumps(SAVED_IFIND_EMPTY, ensure_ascii=False)
    assert research._is_empty_vendor_text(ifind, SAVED_IFIND_EMPTY) is True
    mixed = '指数估值如下：\n| 市净率 | 1.79 |\n部分字段没找到数据，其余见上表。'
    assert research._is_empty_vendor_text(mixed, None) is False
    news = json.dumps({
        'code': 1,
        'data': json.dumps([{
            '资讯标题': '监管提示今日没有找到更多公告',
            '新闻来源': '证券时报',
            '日期': '2026-12-18',
            '资讯内容': '交易所说明查询结果为空是误读，实际已披露。',
        }], ensure_ascii=False),
    }, ensure_ascii=False)
    parsed = json.loads(news)
    inner = json.loads(parsed['data'])
    parsed['data'] = json.dumps(inner, ensure_ascii=False)
    assert research._is_empty_vendor_text(news, parsed) is False
    assert research._is_empty_vendor_text(SAVED_TDX_ENTITY_ERROR, None) is True


def test_ask_research_marks_saved_empty_phrases_not_success(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        if provider == 'wind':
            return {'content': [{'type': 'text', 'text': SAVED_WIND_EMPTY}]}
        if provider == 'ifind':
            return {'content': [{'type': 'text', 'text': json.dumps(SAVED_IFIND_EMPTY, ensure_ascii=False)}]}
        raise RuntimeError('unexpected')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.ask_research(
        question=INDEX_QA, symbol='868008.WI', mode='fallback_qa', providers=['wind', 'ifind'],
    ))
    assert res['status'] == 'empty'
    assert res['succeeded_count'] == 0
    by_p = {s['provider']: s for s in res['sources']}
    assert by_p['wind']['status'] == 'empty'
    assert '没找到数据' in by_p['wind']['preview']
    assert by_p['ifind']['status'] == 'empty'
    assert '查询结果为空' in by_p['ifind']['preview']
    md = Path(res['markdown_path']).read_text()
    assert '没找到数据' in md and '查询结果为空' in md
    assert md.count('无返回内容') == 0
    assert 'text_preview' not in res


def test_mcp_native_invoke_saved_empty_followup_is_empty(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        return {'content': [{'type': 'text', 'text': SAVED_WIND_EMPTY}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    inv = asyncio.run(research.mcp_native_invoke(
        provider='wind', action='invoke', tool_name='get_financial_data',
        arguments={'question': INDEX_QA},
    ))
    assert inv['status'] == 'empty'
    assert inv['preview'] == SAVED_WIND_EMPTY
    assert 'text_preview' not in inv


def test_index_qa_routes_choice_index_tool_and_tdx_zs_not_stock():
    index_req = research.AskResearchRequest(
        question=INDEX_QA, symbol='868008.WI', providers=['choice', 'tdx'], mode='fallback_qa',
    )
    assert index_req.symbol == '868008.WI'
    assert research._classify_question(INDEX_QA, '868008.WI') == 'analytics'
    tasks = research._plan_fallback_qa(index_req, ['choice', 'tdx'])
    choice = next(t for t in tasks if t['provider'] == 'choice')
    tdx = next(t for t in tasks if t['provider'] == 'tdx')
    assert choice['tool'] == 'mx_index_block_finance_data'
    assert tdx['tool'] == 'tdx_indicator_select'
    assert tdx['arguments']['rang'] == 'ZS'

    stock_q = '贵州茅台加权ROE对比五粮液，近三年平均'
    stock_req = research.AskResearchRequest(
        question=stock_q, symbol='600519.SH', providers=['choice', 'tdx'], mode='fallback_qa',
    )
    assert research._classify_question(stock_q, '600519.SH') == 'analytics'
    stock_tasks = research._plan_fallback_qa(stock_req, ['choice', 'tdx'])
    assert next(t for t in stock_tasks if t['provider'] == 'choice')['tool'] == 'mx_ashare_finance_data'
    assert next(t for t in stock_tasks if t['provider'] == 'tdx')['arguments']['rang'] == 'AG'

    named = research.AskResearchRequest(
        question='中证2000市净率百分位', providers=['choice'], mode='fallback_qa',
    )
    assert next(t['tool'] for t in research._plan_fallback_qa(named, ['choice'])) == 'mx_index_block_finance_data'
    constituents = research.AskResearchRequest(
        question='中证2000成分股估值加权平均', providers=['choice'], mode='fallback_qa',
    )
    assert next(t['tool'] for t in research._plan_fallback_qa(constituents, ['choice'])) == 'mx_ashare_finance_data'


def test_choice_index_substitute_is_marked_not_dropped(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        assert query['native_call']['tool'] == 'mx_index_block_finance_data'
        return {'content': [{'type': 'text', 'text': json.dumps(SAVED_CHOICE_CSI2000_SUBSTITUTE, ensure_ascii=False)}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.ask_research(
        question=INDEX_QA, symbol='868008.WI', mode='fallback_qa', providers=['choice'],
    ))
    assert res['status'] == 'success'
    src = res['sources'][0]
    assert src['status'] == 'ok'
    assert src['object_mismatch']['requested'] == ['868008.WI']
    assert src['object_mismatch']['returned_codes'] == ['932000.CSI']
    assert src['object_mismatch']['returned_names'].count('中证2000') == 1
    assert src['object_mismatch']['note'].count('中证2000（932000.CSI）') == 1
    assert '对象不一致' in src['preview']
    windows = src['percentile_windows']
    assert any(w['window'] == '2026-11-23至2026-12-21' and '市净率PB(LF)百分位' in w['metric'] for w in windows)
    assert all(w['sample_size'] == '未提供' and w['algorithm'] == '未提供' for w in windows)
    assert src['unrelated_content'][0]['kind'] == 'fund_classification'
    persisted = json.loads(Path(res['result_path']).read_text())
    full = persisted['sources'][0]['full_text']
    assert '中证2000' in full and '932000.CSI' in full
    assert '基金类型' in full
    md = Path(res['markdown_path']).read_text()
    assert '对象不一致' in md and '基金分类' in md
    assert 'text_preview' not in res
    assert 'text_preview' not in src


def test_choice_real_nine_col_identity_is_deduped_in_object_mismatch(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        return {'content': [{'type': 'text', 'text': json.dumps(SAVED_CHOICE_CSI2000_NINE_COLS, ensure_ascii=False)}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.ask_research(
        question=INDEX_QA, symbol='868008.WI', mode='fallback_qa', providers=['choice'],
    ))
    src = res['sources'][0]
    assert src['status'] == 'ok'
    mismatch = src['object_mismatch']
    assert mismatch['requested'] == ['868008.WI']
    assert mismatch['returned_codes'] == ['932000.CSI']
    assert mismatch['returned_names'] == ['中证2000']
    assert mismatch['note'].count('中证2000（932000.CSI）') == 1
    assert mismatch['note'].count('932000.CSI') == 1
    persisted = json.loads(Path(res['result_path']).read_text())
    full = persisted['sources'][0]['full_text']
    assert '中证2000(932000.CSI)(指数)' in full
    assert '东财一级分类' in full and '基金分类只数' in full
    assert src['unrelated_content'][0]['kind'] == 'fund_classification'


def test_tdx_empty_keeps_upstream_error_in_preview_and_markdown(home, monkeypatch):
    seen = []

    async def fake_invoke(provider, query, timeout):
        seen.append(query['native_call']['arguments'])
        return {'content': [{'type': 'text', 'text': SAVED_TDX_ENTITY_ERROR}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.ask_research(
        question=INDEX_QA, symbol='868008.WI', mode='fallback_qa', providers=['tdx'],
    ))
    assert seen[0]['rang'] == 'ZS'
    src = res['sources'][0]
    assert src['status'] == 'empty'
    assert '未找到相关的实体' in src['preview']
    assert src['preview'] != ''
    md = Path(res['markdown_path']).read_text()
    assert '未找到相关的实体' in md
    assert '无返回内容' not in md


def test_wind_index_fundamentals_percentile_mismatch_keeps_values(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        inner = query['native_call']['arguments']
        assert inner['toolName'] == 'get_index_fundamentals'
        return {'content': [{'type': 'text', 'text': json.dumps(SAVED_WIND_INDEX_FUNDAMENTALS, ensure_ascii=False)}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    inv = asyncio.run(research.mcp_native_invoke(
        provider='wind', action='invoke', tool_name='get_index_fundamentals',
        arguments={'windCode': '868008.WI', 'date': '2026-12-18'},
    ))
    assert inv['status'] == 'success'
    assert '1.7928' in inv['preview']
    assert '1.6082' in inv['preview']
    assert '0.7291%' in inv['preview']
    assert '55.5556%' in inv['preview']
    notes = inv['percentile_mismatch']
    assert notes
    assert any('2022-04-14' in n['note'] and '最新市盈率在发布以来的分位数' in n['note'] for n in notes)
    assert any('为空' in n['note'] for n in notes)
    persisted = json.loads(Path(inv['result_path']).read_text())
    assert persisted['parsed']['data'][0]['items'][3][1] is None
    assert persisted['parsed']['data'][0]['items'][0][1] == '1.7928'
    assert 'text_preview' not in inv


def test_wind_index_fundamentals_wide_table_percentile_mismatch(home, monkeypatch):
    async def fake_invoke(provider, query, timeout):
        inner = query['native_call']['arguments']
        assert inner['toolName'] == 'get_index_fundamentals'
        return {'content': [{'type': 'text', 'text': json.dumps(SAVED_WIND_INDEX_FUNDAMENTALS_WIDE, ensure_ascii=False)}]}

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    inv = asyncio.run(research.mcp_native_invoke(
        provider='wind', action='invoke', tool_name='get_index_fundamentals',
        arguments={'windCode': '868008.WI', 'date': '2026-12-18'},
    ))
    assert inv['status'] == 'success'
    assert '1.7928' in inv['preview']
    assert '1.6082' in inv['preview']
    assert '0.7291%' in inv['preview']
    assert '55.5556%' in inv['preview']
    notes = inv['percentile_mismatch']
    assert notes
    assert any('2022-04-14' in n['note'] and '最新市盈率在发布以来的分位数' in n['note'] for n in notes)
    assert any('为空' in n['note'] for n in notes)
    persisted = json.loads(Path(inv['result_path']).read_text())
    first_row = persisted['parsed']['data'][0]['items'][0]
    assert first_row[0] is None
    assert first_row[1:] == ['1.7928', '1.6082', '0.7291%', '2021-03-08']
    assert persisted['parsed']['data'][0]['columns'][0] == '2026年12月18日市盈率'
    assert 'text_preview' not in inv


def test_partial_success_and_time_header_preserved(home, monkeypatch):
    payload = {
        'data': [{
            'columns': ['时间', '市净率PB(LF)'],
            'items': [['2026-12-18', '1.79']],
            'sheetName': '估值',
        }],
    }

    async def fake_invoke(provider, query, timeout):
        if provider == 'wind':
            return {'content': [{'type': 'text', 'text': SAVED_WIND_EMPTY}]}
        if provider == 'choice':
            return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]}
        raise RuntimeError('unexpected')

    monkeypatch.setattr(core, 'invoke', fake_invoke)
    res = asyncio.run(research.ask_research(
        question='600519.SH 市净率', symbol='600519.SH', mode='fallback_qa', providers=['wind', 'choice'],
    ))
    assert res['status'] == 'success'
    assert res['succeeded_count'] == 1
    by_p = {s['provider']: s for s in res['sources']}
    assert by_p['wind']['status'] == 'empty'
    assert by_p['choice']['status'] == 'ok'
    readable = research._format_choice_table(payload['data'])
    assert '| 时间 |' in readable
    assert '时间' in Path(res['markdown_path']).read_text()
    assert 'text_preview' not in res


def test_quota_exhaustion_is_error_not_ok():
    text = '当前账户MCP请求用量已耗尽，请明日再试。'
    assert research._vendor_quota_error(text, None)
    assert research._vendor_quota_error('宁德时代提升银行授信额度与限额，不影响经营。', None) is None
    assert research._vendor_quota_error('公司讨论配额管理制度与429专项债发行。', None) is None


def test_run_research_task_marks_quota_error(home, monkeypatch):
    recorded = []
    monkeypatch.setattr(core, 'record', lambda *args: recorded.append(args))

    async def fake_call(provider, tool, arguments, timeout):
        return {'content': [{'type': 'text', 'text': '当前账户MCP请求用量已耗尽，请升级套餐。'}]}

    monkeypatch.setattr(research, '_call_native', fake_call)
    monkeypatch.setattr(research, '_provider_available', lambda *a, **k: (True, None))
    meta, _full = asyncio.run(research._run_research_task(
        {}, {'provider': 'ifind', 'module': 'qa', 'tool': 'get_security_indicators',
             'arguments': {'query': 'x'}, 'evidence_kind': 'computed_query'},
        5, None,
    ))
    assert meta['status'] == 'error'
    assert '用量已耗尽' in meta['error']
    assert recorded and recorded[-1][1] is False


def test_wind_updates_announcement_only_is_not_empty():
    parsed = {'recentEvent': [], 'announcement': [
        {'title': '关于召开股东大会的公告', 'content': '会议将于下月举行'},
    ]}
    text = json.dumps(parsed, ensure_ascii=False)
    assert research._is_empty_vendor_text(text, parsed) is False
    empty = {'recentEvent': [], 'announcement': [], 'news': []}
    assert research._is_empty_vendor_text(json.dumps(empty, ensure_ascii=False), empty) is True
    readable = research._render_readable_text('wind', 'stock_get_company_updates', text, parsed)
    assert '股东大会' in readable
