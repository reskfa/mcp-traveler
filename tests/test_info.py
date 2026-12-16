import asyncio
import csv
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gateway import config, core, generic_data as g, info, parsing
from gateway.app import app


LONG_BODY = '正文' * 2500


@pytest.fixture
def home(tmp_path, monkeypatch):
    original = config.ROOT
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    (tmp_path / 'config.json').write_text((original / 'config.example.json').read_text())
    (tmp_path / '.env').write_text(
        'TUSHARE_TOKEN="tushare-test"\nWIND_API_KEY="wind-test"\n'
        'IFIND_API_KEY="ifind-test"\nTDX_API_KEY="tdx-test"\n'
        'CHOICE_MX_KEY="choice-test"\n'
    )
    monkeypatch.setattr(core, 'available', lambda *a: True)
    monkeypatch.setattr(core, 'record', lambda *a, **k: None)
    return tmp_path


def _choice_payload(items):
    columns = ['标题', '摘要', '发布时间', '来源', '跳转链接', '代码', '信息类型']
    return {
        'content': [{'type': 'text', 'text': json.dumps({'data': [{'columns': columns, 'items': items}]}, ensure_ascii=False)}],
        'isError': False,
    }


def _tdx_payload(rows):
    data = [['标题', '时间', '链接', '来源', '摘要'], *rows]
    return {
        'content': [{'type': 'text', 'text': '资讯'}],
        'structuredContent': {'ok': True, 'data': data},
    }


def test_document_tools_stay_not_runnable():
    schema = {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']}
    ann = {'readOnlyHint': True}
    assert not g.runnable({'name': 'mx_finance_search_news', 'description': '新闻', 'inputSchema': schema, 'annotations': ann})
    assert not g.runnable({'name': 'mx_finance_search_notice', 'description': '公告', 'inputSchema': schema, 'annotations': ann})
    assert not g.runnable({'name': 'wenda_news_query', 'description': '新闻', 'inputSchema': schema, 'annotations': ann})
    assert not g.runnable({'name': 'wenda_notice_query', 'description': '公告', 'inputSchema': schema, 'annotations': ann})
    assert not g.runnable({'name': 'wenda_report_query', 'description': '研报', 'inputSchema': schema, 'annotations': ann})
    assert info.is_document_tool('mx_finance_search_news')
    assert info.is_document_tool('wenda_report_query')
    assert not info.is_document_tool('mx_ashare_finance_data')


def test_fetch_document_rejects_non_document_tools(home):
    with pytest.raises(ValueError, match='资讯'):
        info.fetch_document('choice', {}, '', {'tool': 'mx_ashare_finance_data', 'arguments': {'query': 'x'}})


def test_akshare_pin_stays_below_12046():
    text = (Path(__file__).resolve().parents[1] / 'pyproject.toml').read_text()
    assert 'akshare>=1.17,<1.20.46' in text


def test_request_requires_symbol_or_keyword():
    with pytest.raises(ValueError, match='symbol 或 keyword'):
        info.InfoSearchRequest(kind='news')
    with pytest.raises(ValueError, match='证券代码'):
        info.InfoSearchRequest(kind='news', symbol='000922.CSI')
    req = info.InfoSearchRequest(kind='news', symbol='600519')
    assert req.symbol == '600519.SH'


def test_choice_parse_strips_html_and_ignores_internal_code():
    raw = _choice_payload([[
        '贵州茅台分红公告',
        '<div><p>每股现金红利25.60元</p></div>' + LONG_BODY,
        '2026-12-12 08:00:00',
        '巨潮资讯',
        'https://example.test/notice',
        'CR6685ede6bc898270ecddddca114f9e50_1',
        'NOTICE',
    ]])
    parsed = info._parse_choice_rows(raw)
    row = info._normalize_row(parsed[0], kind='announcement', provider='choice',
                              tool='mx_finance_search_notice', symbol='600519.SH')
    assert row['symbol'] == '600519.SH'
    assert '<' not in row['summary']
    assert '每股现金红利' in row['summary']
    assert len(row['summary']) <= info.SUMMARY_MAX + 1
    assert row['body_truncated'] is True
    assert len(row['body']) <= info.BODY_CSV_MAX + 1
    assert row['published_at'] == '2026-12-12'
    assert '时间' not in row


def test_tdx_parse_uses_published_at_not_time_header():
    raw = _tdx_payload([['茅台新闻', '2026-12-11 23:27:04', 'https://example.test/n', '21世纪', '短摘要']])
    parsed = info._parse_tdx_rows(raw)
    row = info._normalize_row(parsed[0], kind='news', provider='tdx', tool='wenda_news_query', symbol='600519.SH')
    assert row['published_at'] == '2026-12-11'
    assert row['title'] == '茅台新闻'
    assert '时间' not in row


def test_success_preview_has_no_body_or_text_preview(home, monkeypatch):
    rows = [{
        'title': '标题A', 'published_at': '2026-12-11', 'symbol': '600519.SH',
        'source': '证券时报', 'url': 'https://example.test/a', 'summary': '短摘要A',
        'body': LONG_BODY, 'info_type': 'news', 'provider': 'choice',
        'tool': 'mx_finance_search_news', 'rating': None, 'institution': None,
        'body_truncated': True,
    }]

    async def fake_run(name, kind, req):
        return info._source_result(name, status='ok', tool='mx_finance_search_news', rows=rows)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(symbol='600519.SH', provider='choice'))
    assert answer['status'] in {'success', 'partial'}
    assert 'text_preview' not in answer
    assert 'body' not in json.dumps(answer.get('items'), ensure_ascii=False)
    assert LONG_BODY not in json.dumps(answer, ensure_ascii=False)
    csv_path = Path(answer['csv_path'])
    assert csv_path.exists()
    with csv_path.open(encoding='utf-8-sig') as f:
        dumped = list(csv.DictReader(f))
    assert dumped[0]['body']
    assert dumped[0]['title'] == '标题A'
    assert '时间' not in dumped[0]
    assert dumped[0]['published_at'] == '2026-12-11'
    assert answer['row_count'] == 1
    assert answer['kind'] == 'news'
    assert answer['dataset'] == 'info_news'


def test_truncation_is_marked(home, monkeypatch):
    rows = [{
        'title': f'标题{i}', 'published_at': '2026-12-01', 'symbol': '600519.SH',
        'source': '东财', 'url': f'https://example.test/{i}', 'summary': '摘要',
        'body': '正文片段', 'info_type': 'research', 'provider': 'akshare',
        'tool': 'stock_research_report_em', 'rating': '买入', 'institution': '中邮证券',
        'body_truncated': False,
    } for i in range(40)]

    async def fake_run(name, kind, req):
        return info._source_result(name, status='ok', tool='stock_research_report_em',
                                   rows=rows[:req.limit], truncated=True)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_research_reports(symbol='600519.SH', provider='akshare', limit=20))
    assert answer['status'] == 'partial'
    assert answer['complete'] is False
    assert answer['truncated'] is True
    assert answer['incomplete'] is True
    assert answer.get('preview_notice')
    assert '截断' in ' '.join(answer['notes'])
    assert 'text_preview' not in answer
    assert answer['full_row_count'] == 20
    assert answer['preview_row_count'] <= info.INFO_PREVIEW_ROWS
    assert answer['items'][0].get('rating') == '买入'


def test_empty_result_is_not_unavailable(home, monkeypatch):
    async def fake_run(name, kind, req):
        return info._source_result(name, status='empty', tool='mx_finance_search_notice',
                                   reason=None, rows=[])

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_announcements(symbol='600519.SH', provider='choice'))
    assert answer['status'] == 'empty'
    assert answer['complete'] is False
    assert answer['row_count'] == 0
    assert answer['provider'] is None
    assert any('不是源不可用' in n for n in answer['notes'])
    assert answer['sources'][0]['status'] == 'empty'
    assert 'text_preview' not in answer


def test_source_unavailable_is_not_empty(home):
    answer = asyncio.run(info.search_news(symbol='600519.SH', provider='tushare'))
    assert answer['status'] == 'unavailable'
    assert answer['row_count'] == 0
    assert answer['sources'][0]['status'] == 'unavailable'
    assert '专属权限' in (answer['sources'][0]['reason'] or '')
    assert any('不是空结果' in n for n in answer['notes'])
    wind = asyncio.run(info.search_announcements(symbol='600519.SH', provider='wind'))
    assert wind['status'] == 'unavailable'
    assert 'get_stock_events' in (wind['sources'][0]['reason'] or '')
    ifind = asyncio.run(info.search_research_reports(symbol='600519.SH', provider='ifind'))
    assert ifind['status'] == 'unavailable'


def test_auto_keeps_success_when_earlier_source_fails(home, monkeypatch):
    row = {
        'title': '研报标题', 'published_at': '2026-11-19', 'symbol': '600519.SH',
        'source': '中邮证券', 'url': 'https://example.test/pdf', 'summary': '盈利筑底',
        'body': None, 'info_type': 'research', 'provider': 'akshare',
        'tool': 'stock_research_report_em', 'rating': '买入', 'institution': '中邮证券',
        'body_truncated': False,
    }

    async def fake_run(name, kind, req):
        if name == 'akshare':
            return info._source_result('akshare', status='error', reason='TLS handshake failed',
                                       environment_error=True)
        if name == 'tdx':
            return info._source_result('tdx', status='ok', tool='wenda_report_query', rows=[row])
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_research_reports(symbol='600519.SH', provider='auto'))
    assert answer['provider'] == 'tdx'
    assert answer['row_count'] == 1
    assert answer['status'] in {'success', 'partial'}
    assert any(s['status'] == 'error' and s['environment_error'] for s in answer['sources'])
    assert any('TLS' in n or '本环境' in n for n in answer['notes'])
    assert any('部分来源失败' in n for n in answer['notes'])


def test_akshare_keyword_without_symbol_is_unavailable(home):
    answer = asyncio.run(info.search_news(keyword='白酒', provider='akshare'))
    assert answer['status'] == 'unavailable'
    assert '需要证券代码' in (answer['sources'][0]['reason'] or '')


def test_yingmi_not_a_substitute_for_filings(home):
    news = asyncio.run(info.search_announcements(symbol='600519.SH', provider='yingmi'))
    assert news['status'] == 'unavailable'
    assert '不能替代' in (news['sources'][0]['reason'] or '')


def test_info_rows_do_not_go_through_choice_unit_conversion():
    rows = [{
        '标题': '研报', '摘要': '无单位数字 25.6', '发布时间': '2026-12-01',
        '来源': '中邮', '跳转链接': 'https://example.test', '代码': '600519.SH',
    }]
    normalized = info._normalize_row(rows[0], kind='research', provider='choice',
                                     tool='mx_finance_search_news', symbol='600519.SH')
    converted, units, _ = parsing.normalize_exploration_rows(rows)
    assert normalized['summary'] == '无单位数字 25.6'
    assert '成交额' not in (units or {})
    assert converted[0]['代码'] == '600519.SH'


def test_http_endpoints_exist(home, monkeypatch):
    @asynccontextmanager
    async def http_lifespan(app):
        yield
    monkeypatch.setattr(app.router, 'lifespan_context', http_lifespan)

    async def fake_search(request):
        return {'status': 'empty', 'kind': request.kind, 'row_count': 0, 'complete': False}

    monkeypatch.setattr(info, 'search_information', fake_search)
    client = TestClient(app)
    for path, kind in [('/api/info/news', 'news'), ('/api/info/announcements', 'announcement'),
                       ('/api/info/research', 'research')]:
        res = client.post(path, json={'symbol': '600519.SH'})
        assert res.status_code == 200, res.text
        assert res.json()['kind'] == kind
