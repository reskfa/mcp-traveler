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
    with pytest.raises(ValueError, match='symbol、keyword 或 topic'):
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
    assert row['symbol'] is None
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
    assert answer['status'] == 'success'
    assert answer['complete'] is True
    assert answer['truncated'] is False
    assert answer['incomplete'] is False
    assert answer['preview_omitted'] is False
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
    assert answer['preview_omitted'] is True


def test_preview_omission_is_not_source_truncation(home, monkeypatch):
    rows = [{
        'title': f'新闻{i}', 'published_at': '2026-12-11', 'symbol': '600519.SH',
        'source': '证券时报', 'url': f'https://finance.eastmoney.com/a/{i}.html',
        'summary': '短摘要', 'body': None, 'info_type': 'news', 'provider': 'akshare',
        'tool': 'stock_news_em', 'rating': None, 'institution': None, 'body_truncated': False,
    } for i in range(10)]

    async def fake_run(name, kind, req):
        return info._source_result(name, status='ok', tool='stock_news_em', rows=rows, truncated=False)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(symbol='600519.SH', provider='akshare', limit=10))
    assert answer['row_count'] == 10
    assert answer['preview_row_count'] == info.INFO_PREVIEW_ROWS
    assert answer['preview_omitted'] is True
    assert answer['truncated'] is False
    assert answer['incomplete'] is False
    assert answer['complete'] is True
    assert answer['status'] == 'success'
    assert answer.get('preview_notice')
    assert '预览缩短不等于检索不完整' in ' '.join(answer['notes'])
    assert 'text_preview' not in answer
    with Path(answer['csv_path']).open(encoding='utf-8-sig') as f:
        assert len(list(csv.DictReader(f))) == 10


def test_news_quality_rejects_reports_attachments_and_seo():
    keep = {
        'title': '10派256元！600519，分红320亿元，下周四登记！',
        'source': '证券时报',
        'url': 'http://finance.eastmoney.com/a/202612113953596480.html',
        'summary': '贵州茅台实施中期权益分派',
    }
    assert info._is_usable_news(keep)
    assert not info._is_usable_news({
        'title': '贵州茅台更新报告：市场化改革破局，真实需求重估',
        'source': '浙商证券',
        'url': 'https://ai.eastmoney.com/report/detail?infoCode=AP202604041821024050',
    })
    assert not info._is_usable_news({
        'title': '【开源食饮】贵州茅台:提振行业信心——公司信息更新报告',
        'source': '开源证券',
        'url': 'https://ai.eastmoney.com/report/detail?infoCode=1',
    })
    assert not info._is_usable_news({
        'title': '1.2026年第十批茅台酒处置（724瓶酒、37条烟）.xlsx',
        'source': '贵州省公共资源交易云',
        'url': 'http://www.prechina.net/websiteAttach/1588/313598_1.xlsx',
    })
    assert not info._is_usable_news({
        'title': '贵州茅台上市股价实时查询，揭秘涨跌背后的投资秘密 - 智慧股仓网',
        'source': '智慧谷仓网',
        'url': 'https://www.hkyyi.com/html/gui-zhou-mao-tai.html',
    })
    assert not info._is_usable_news({
        'title': '股票个股行情查询,一、股票市场概述|东方财富|金融市场|贵州茅台|投资者|投资策略_新浪新闻',
        'source': '新浪网',
        'url': 'https://k.sina.com.cn/article_1.html',
    })
    assert not info._is_usable_news({'title': '动态', 'source': '初善君', 'url': 'https://example.test/a'})
    assert not info._is_usable_news({
        'title': '要不茅台搞个特别分红吧，支持贵州省发展',
        'source': '二马由之',
        'url': 'https://example.test/b',
    })
    assert not info._is_usable_news(
        {'title': '证券时报电子报实时通过手机APP、网站免费阅读重大财经新闻资讯及上市公司公告',
         'source': '证券时报网', 'url': 'https://example.test/c', 'summary': ''},
        keyword='贵州茅台', require_keyword=True,
    )


def test_choice_non_news_is_empty_not_success(home, monkeypatch):
    junk = [{
        'title': '贵州茅台更新报告：市场化改革破局',
        'source': '浙商证券',
        'url': 'https://ai.eastmoney.com/report/detail?infoCode=1',
        'summary': '投资要点', 'published_at': '2026-04-04',
    }]
    parsed = [info._normalize_row(r, kind='news', provider='choice',
                                  tool='mx_finance_search_news', symbol='600519.SH') for r in junk]
    result = info._finish_news('choice', 'mx_finance_search_news', parsed,
                              info.InfoSearchRequest(kind='news', symbol='600519.SH'), elapsed=0)
    assert result['status'] == 'empty'
    assert result['row_count'] == 0
    assert result['rejected_non_news'] == 1
    assert '不当作成功新闻' in (result['reason'] or '')


def test_auto_news_uses_akshare_not_choice_junk(home, monkeypatch):
    news = [{
        'title': f'10派256元！600519，分红320亿元，登记{i}！',
        'published_at': '2026-12-11', 'symbol': '600519.SH',
        'source': '证券时报', 'url': f'http://finance.eastmoney.com/a/{i}.html',
        'summary': '中期分红', 'body': None, 'info_type': 'news', 'provider': 'akshare',
        'tool': 'stock_news_em', 'rating': None, 'institution': None, 'body_truncated': False,
    } for i in range(10)]
    called = []

    async def fake_run(name, kind, req):
        called.append(name)
        if name == 'akshare':
            return info._source_result(name, status='ok', tool='stock_news_em', rows=news)
        raise AssertionError(f'auto should stop at akshare, got {name}')

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(symbol='600519.SH', provider='auto', limit=10))
    assert called == ['akshare']
    assert answer['provider'] == 'akshare'
    assert answer['items'][0]['title'].startswith('10派256元')
    assert answer['status'] == 'success'


def _news_row(title, url, provider, published_at='2026-12-11'):
    return {
        'title': title, 'published_at': published_at, 'symbol': None,
        'source': '证券时报', 'url': url, 'summary': '贵州茅台',
        'body': None, 'info_type': 'news', 'provider': provider,
        'tool': 'wenda_news_query' if provider == 'tdx' else 'mx_finance_search_news',
        'rating': None, 'institution': None, 'body_truncated': False,
    }


def test_auto_keyword_continues_and_merges_when_tdx_has_one_row(home, monkeypatch):
    called = []
    tdx = [_news_row('贵州茅台捐款1000万元支持甘肃会宁抗震救灾',
                     'https://www.stcn.com/article/detail/4381576.html', 'tdx', '2026-12-15')]
    choice = [
        _news_row(f'贵州茅台中期分红新闻{i:02d}详情', f'https://example.test/c{i}', 'choice')
        for i in range(8)
    ]

    async def fake_run(name, kind, req):
        called.append(name)
        if name == 'akshare':
            return info._source_result(name, status='unavailable',
                                       reason='AKShare 需要证券代码', tool='stock_news_em')
        if name == 'tdx':
            return info._source_result(name, status='ok', tool='wenda_news_query',
                                       rows=tdx, truncated=False)
        if name == 'yingmi':
            return info._source_result(name, status='empty', tool='SearchFinancialNews')
        if name == 'choice':
            return info._source_result(name, status='ok', tool='mx_finance_search_news',
                                       rows=choice, truncated=True)
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(keyword='贵州茅台', provider='auto', limit=10))
    assert called == ['akshare', 'tdx', 'yingmi', 'choice']
    assert answer['row_count'] == 9
    assert answer['complete'] is False
    assert answer['truncated'] is True
    assert answer['status'] == 'partial'
    assert answer['providers'] == ['tdx', 'choice']
    titles = [item['title'] for item in answer['items']]
    assert '捐款' in titles[0]
    assert any('中期分红新闻' in t for t in titles)
    with Path(answer['csv_path']).open(encoding='utf-8-sig') as f:
        dumped = list(csv.DictReader(f))
    assert [row['provider'] for row in dumped] == ['tdx'] + ['choice'] * 8
    assert 'text_preview' not in answer


def test_auto_keyword_incomplete_when_later_source_unproven(home, monkeypatch):
    async def fake_run(name, kind, req):
        if name == 'akshare':
            return info._source_result(name, status='unavailable', tool='stock_news_em')
        if name == 'tdx':
            return info._source_result(
                name, status='ok', tool='wenda_news_query', truncated=False,
                rows=[_news_row('贵州茅台捐款1000万元支持甘肃会宁抗震救灾',
                                'https://www.stcn.com/a.html', 'tdx')],
            )
        if name == 'yingmi':
            return info._source_result(name, status='error', reason='TLS handshake failed',
                                       environment_error=True, tool='SearchFinancialNews')
        if name == 'choice':
            return info._source_result(
                name, status='ok', tool='mx_finance_search_news', truncated=True,
                rows=[_news_row('贵州茅台中期分红新闻00详情', 'https://example.test/c0', 'choice')],
            )
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(keyword='贵州茅台', provider='auto', limit=10))
    assert answer['row_count'] == 2
    assert answer['complete'] is False
    assert answer['truncated'] is True
    assert any('部分来源失败' in n for n in answer['notes'])
    assert answer['providers'] == ['tdx', 'choice']


def test_explicit_news_provider_does_not_continue(home, monkeypatch):
    called = []

    async def fake_run(name, kind, req):
        called.append(name)
        if name != 'tdx':
            raise AssertionError(f'explicit provider should not call {name}')
        return info._source_result(
            name, status='ok', tool='wenda_news_query', truncated=False,
            rows=[_news_row('贵州茅台捐款1000万元支持甘肃会宁抗震救灾',
                            'https://www.stcn.com/a.html', 'tdx')],
        )

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(keyword='贵州茅台', provider='tdx', limit=10))
    assert called == ['tdx']
    assert answer['row_count'] == 1
    assert answer['provider'] == 'tdx'
    assert answer['complete'] is True
    assert answer['truncated'] is False


def test_keyword_news_without_dates_rejects_out_of_window_old_items(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='tdx', tool='wenda_news_query', symbol=None)
        for r in [
            {'title': '贵州茅台总经理王莉回归工作,股价升近1%', 'published_at': '2026-05-07',
             'source': '经济通', 'url': 'https://example.test/1', 'summary': '贵州茅台'},
            {'title': '贵州茅台微升,每瓶1.1万元茅台酒新品开售首日秒光', 'published_at': '2025-12-08',
             'source': '经济通', 'url': 'https://example.test/2', 'summary': '贵州茅台'},
            {'title': '茅台收涨3.5%,茅台1935暂停投放相关报道', 'published_at': '2024-07-02',
             'source': '经济通', 'url': 'https://example.test/3', 'summary': '茅台'},
        ]
    ]
    result = info._finish_news(
        'tdx', 'wenda_news_query', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台'), elapsed=0,
    )
    assert result['status'] == 'empty'
    assert result['row_count'] == 0
    assert '窗口内没有可用新闻' in (result['reason'] or '')
    assert '不当作成功结果' in (result['reason'] or '')

    async def fake_run(name, kind, req):
        if name == 'akshare':
            return info._source_result(name, status='unavailable', reason='AKShare 需要证券代码', tool='stock_news_em')
        if name == 'tdx':
            return result
        if name == 'yingmi':
            return info._source_result(name, status='empty', tool='SearchFinancialNews')
        if name == 'choice':
            return info._source_result(name, status='empty', tool='mx_finance_search_news')
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(keyword='贵州茅台', provider='auto', limit=10))
    assert answer['status'] != 'success'
    assert answer['complete'] is False
    assert answer['row_count'] == 0
    assert answer['provider'] is None


def test_keyword_news_keeps_only_in_window_items(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='tdx', tool='wenda_news_query', symbol=None)
        for r in [
            {'title': '贵州茅台总经理王莉回归工作,股价升近1%', 'published_at': '2026-05-07',
             'source': '经济通', 'url': 'https://example.test/1', 'summary': '贵州茅台'},
            {'title': '贵州茅台中期分红320亿元将于下周登记', 'published_at': '2026-12-11',
             'source': '经济通', 'url': 'https://example.test/2', 'summary': '贵州茅台'},
            {'title': '茅台收涨3.5%,茅台1935暂停投放相关报道', 'published_at': '2024-07-02',
             'source': '经济通', 'url': 'https://example.test/3', 'summary': '茅台'},
        ]
    ]
    result = info._finish_news(
        'tdx', 'wenda_news_query', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台'), elapsed=0,
    )
    assert result['status'] == 'ok'
    assert result['row_count'] == 1
    assert result['rows'][0]['published_at'] == '2026-12-11'
    assert '分红' in result['rows'][0]['title']


def test_explicit_news_date_window_is_not_forced_to_30_days(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='tdx', tool='wenda_news_query', symbol=None)
        for r in [
            {'title': '贵州茅台总经理王莉回归工作,股价升近1%', 'published_at': '2026-05-07',
             'source': '经济通', 'url': 'https://example.test/1', 'summary': '贵州茅台'},
            {'title': '茅台收涨3.5%,茅台1935暂停投放相关报道', 'published_at': '2024-07-02',
             'source': '经济通', 'url': 'https://example.test/3', 'summary': '茅台'},
        ]
    ]
    result = info._finish_news(
        'tdx', 'wenda_news_query', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', start_date='2024-01-01', end_date='2024-12-31'),
        elapsed=0,
    )
    assert result['status'] == 'ok'
    assert result['row_count'] == 1
    assert result['rows'][0]['published_at'] == '2024-07-02'


def test_news_dedupes_duplicate_url_before_limit(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in [
            {'title': '贵州茅台：拟每股派发现金红利25.60元', 'published_at': '2026-12-11',
             'source': '证券日报网', 'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-11/A1796993152066.html',
             'summary': '贵州茅台分红'},
            {'title': '贵州茅台：拟每股派发现金红利25.60元-证券日报网-证券日报网', 'published_at': '2026-12-11',
             'source': '证券日报网', 'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-11/A1796993152066.html',
             'summary': '贵州茅台分红'},
        ]
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
    )
    assert result['status'] == 'ok'
    assert result['row_count'] == 1
    assert result['truncated'] is False
    assert result['rows'][0]['title'] == '贵州茅台：拟每股派发现金红利25.60元'


def test_news_dedupes_empty_url_by_title_date_source(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in [
            {'title': '贵州茅台最新分红到账日期定了', 'published_at': '2026-12-12',
             'source': '茅台时空', 'url': '', 'summary': '贵州茅台分红'},
            {'title': '贵州茅台最新分红到账日期定了', 'published_at': '2026-12-12',
             'source': '茅台时空', 'url': None, 'summary': '贵州茅台分红'},
        ]
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
    )
    assert result['row_count'] == 1
    assert result['truncated'] is False


def test_news_dedupe_keeps_different_titles(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in [
            {'title': '贵州茅台中期分红320亿元将于下周登记', 'published_at': '2026-12-11',
             'source': '每日经济新闻', 'url': '', 'summary': '贵州茅台'},
            {'title': '贵州茅台旗下进出口公司换帅陈璐接任董事长', 'published_at': '2026-12-11',
             'source': '每日经济新闻', 'url': '', 'summary': '贵州茅台'},
        ]
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
    )
    assert result['row_count'] == 2
    assert {r['title'] for r in result['rows']} == {
        '贵州茅台中期分红320亿元将于下周登记',
        '贵州茅台旗下进出口公司换帅陈璐接任董事长',
    }
    assert result['truncated'] is False


def test_news_dedupe_reducing_count_is_not_truncation(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    raw = []
    for i in range(8):
        raw.append({
            'title': f'贵州茅台中期分红新闻{i:02d}详情', 'published_at': '2026-12-11',
            'source': '证券时报', 'url': f'https://example.test/{i}', 'summary': '贵州茅台',
        })
    raw.append({
        'title': '贵州茅台：拟每股派发现金红利25.60元', 'published_at': '2026-12-11',
        'source': '证券日报网', 'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-11/A1796993152066.html',
        'summary': '贵州茅台分红',
    })
    raw.append({
        'title': '贵州茅台：拟每股派发现金红利25.60元-证券日报网-证券日报网',
        'published_at': '2026-12-11',
        'source': '证券日报网', 'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-11/A1796993152066.html',
        'summary': '贵州茅台分红',
    })
    raw.append({
        'title': '贵州茅台最新分红到账日期定了', 'published_at': '2026-12-12',
        'source': '茅台时空', 'url': 'http://mp.weixin.qq.com/s/A-Aqi1ZUtQOYMYClMnyzEA',
        'summary': '贵州茅台',
    })
    raw.append({
        'title': '贵州茅台最新分红到账日期定了', 'published_at': '2026-12-12',
        'source': '茅台时空', 'url': 'http://mp.weixin.qq.com/s/A-Aqi1ZUtQOYMYClMnyzEA',
        'summary': '贵州茅台',
    })
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in raw
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
    )
    assert result['row_count'] == 10
    assert result['truncated'] is False
    urls = [r['url'] for r in result['rows']]
    assert len(urls) == len(set(urls))


def test_news_full_page_after_dedupe_shortfall_is_truncated(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    raw = []
    for i in range(8):
        raw.append({
            'title': f'贵州茅台中期分红新闻{i:02d}详情', 'published_at': '2026-12-11',
            'source': '证券时报', 'url': f'https://example.test/{i}', 'summary': '贵州茅台',
        })
    raw.append({
        'title': '贵州茅台中期分红新闻00详情（重复）', 'published_at': '2026-12-11',
        'source': '证券时报', 'url': 'https://example.test/0', 'summary': '贵州茅台',
    })
    raw.append({
        'title': '贵州茅台中期分红新闻01详情（重复）', 'published_at': '2026-12-11',
        'source': '证券时报', 'url': 'https://example.test/1', 'summary': '贵州茅台',
    })
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in raw
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
        requested_n=10, fetched_n=10,
    )
    assert result['row_count'] == 8
    assert result['truncated'] is True


def test_news_short_page_after_dedupe_is_not_truncated(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in [
            {'title': '贵州茅台：拟每股派发现金红利25.60元', 'published_at': '2026-12-11',
             'source': '证券日报网', 'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-11/A1796993152066.html',
             'summary': '贵州茅台分红'},
            {'title': '贵州茅台：拟每股派发现金红利25.60元-证券日报网-证券日报网', 'published_at': '2026-12-11',
             'source': '证券日报网', 'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-11/A1796993152066.html',
             'summary': '贵州茅台分红'},
            {'title': '贵州茅台中期分红320亿元将于下周登记', 'published_at': '2026-12-11',
             'source': '每日经济新闻', 'url': 'https://example.test/a', 'summary': '贵州茅台'},
        ]
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
        requested_n=10, fetched_n=3,
    )
    assert result['row_count'] == 2
    assert result['truncated'] is False


def _choice_news_row(i, *, url=None, title=None):
    return [
        title or f'贵州茅台中期分红新闻{i:02d}详情',
        '贵州茅台分红',
        '2026-12-11',
        '证券时报',
        url if url is not None else f'https://example.test/{i}',
        '600519',
        'NEWS',
    ]


def _stub_choice_news(monkeypatch, pages):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))

    async def fake_ensure(name):
        return [{'name': 'mx_finance_search_news'}], None

    sizes = []

    async def fake_invoke(provider, tool, arguments, timeout):
        sizes.append(arguments['size'])
        items = pages[min(len(sizes) - 1, len(pages) - 1)](arguments['size'])
        return _choice_payload(items)

    monkeypatch.setattr(info, 'ensure_tools', fake_ensure)
    monkeypatch.setattr(info, 'cached_tools', lambda name: [{'name': 'mx_finance_search_news'}])
    monkeypatch.setattr(info, '_invoke_document', fake_invoke)
    return sizes


def test_choice_news_refills_after_dedupe_to_limit(home, monkeypatch):
    def page0(size):
        rows = [_choice_news_row(i) for i in range(8)]
        rows.append(_choice_news_row(0, title='贵州茅台中期分红新闻00详情（重复）'))
        rows.append(_choice_news_row(1, title='贵州茅台中期分红新闻01详情（重复）'))
        return rows[:size]

    def page1(size):
        rows = [_choice_news_row(i) for i in range(10)]
        while len(rows) < size:
            rows.append(_choice_news_row(0, title=f'贵州茅台中期分红新闻00详情（补页重复{len(rows)}）'))
        return rows

    sizes = _stub_choice_news(monkeypatch, [page0, page1])
    answer = asyncio.run(info.search_news(keyword='贵州茅台', provider='choice', limit=10))
    assert sizes[0] == 10
    assert sizes[1] > 10
    assert answer['row_count'] == 10
    assert answer['truncated'] is False
    assert answer['complete'] is True
    assert answer['status'] == 'success'
    assert 'text_preview' not in answer
    urls = [item['url'] for item in answer['items']]
    csv_urls = []
    with Path(answer['csv_path']).open(encoding='utf-8-sig') as f:
        csv_urls = [row['url'] for row in csv.DictReader(f)]
    assert len(csv_urls) == 10
    assert len(set(csv_urls)) == 10


def test_choice_news_truncated_when_refill_cannot_fill(home, monkeypatch):
    def full_of_eight(size):
        rows = [_choice_news_row(i) for i in range(8)]
        while len(rows) < size:
            i = len(rows) % 8
            rows.append(_choice_news_row(i, title=f'贵州茅台中期分红新闻{i:02d}详情（重复{len(rows)}）'))
        return rows

    sizes = _stub_choice_news(monkeypatch, [full_of_eight])
    answer = asyncio.run(info.search_news(keyword='贵州茅台', provider='choice', limit=10))
    assert sizes[0] == 10
    assert sizes[-1] == info.CHOICE_DOC_SIZE_MAX
    assert len(sizes) > 1
    assert answer['row_count'] == 8
    assert answer['truncated'] is True
    assert answer['complete'] is False
    assert answer['status'] == 'partial'
    assert answer['incomplete'] is True
    assert 'text_preview' not in answer


def test_news_dedupe_then_limit_still_marks_truncation(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    raw = []
    for i in range(12):
        raw.append({
            'title': f'贵州茅台中期分红新闻{i:02d}详情', 'published_at': '2026-12-11',
            'source': '证券时报', 'url': f'https://example.test/{i}', 'summary': '贵州茅台',
        })
    raw.append({
        'title': '贵州茅台中期分红新闻00详情（重复）', 'published_at': '2026-12-11',
        'source': '证券时报', 'url': 'https://example.test/0', 'summary': '贵州茅台',
    })
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in raw
    ]
    result = info._finish_news(
        'choice', 'mx_finance_search_news', parsed,
        info.InfoSearchRequest(kind='news', keyword='贵州茅台', limit=10), elapsed=0,
    )
    assert result['row_count'] == 10
    assert result['truncated'] is True
    assert [r['title'] for r in result['rows']] == [f'贵州茅台中期分红新闻{i:02d}详情' for i in range(10)]


def test_announcements_without_dates_do_not_use_news_default_window(home, monkeypatch):
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    rows = [{
        'title': '贵州茅台2025年年度报告', 'published_at': '2026-03-31',
        'symbol': '600519.SH', 'source': 'choice', 'url': 'https://example.test/a',
    }]
    req = info.InfoSearchRequest(kind='announcement', symbol='600519.SH')
    assert info._local_window(req) == (None, None)
    kept = info._filter_rows(rows, req)
    assert len(kept) == 1
    assert kept[0]['published_at'] == '2026-03-31'


def test_choice_announcements_limit_page_is_not_source_truncation(home, monkeypatch):
    async def fake_ensure(name):
        return [{'name': 'mx_finance_search_notice'}], None

    async def fake_invoke(provider, tool, arguments, timeout):
        items = [[
            f'贵州茅台:贵州茅台公告{i}', '摘要', '2026-12-12', '上交所',
            f'http://example.test/ann{i}', '600519', 'NOTICE',
        ] for i in range(arguments['size'])]
        return _choice_payload(items)

    monkeypatch.setattr(info, 'ensure_tools', fake_ensure)
    monkeypatch.setattr(info, 'cached_tools', lambda name: [{'name': 'mx_finance_search_notice'}])
    monkeypatch.setattr(info, '_invoke_document', fake_invoke)
    async def fake_name(symbol):
        return '贵州茅台'
    monkeypatch.setattr(info, '_lookup_stock_name', fake_name)
    answer = asyncio.run(info.search_announcements(symbol='600519.SH', provider='choice', limit=10))
    assert answer['row_count'] == 10
    assert answer['truncated'] is False
    assert answer['status'] == 'success'
    assert 'text_preview' not in answer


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
    topic_res = client.post('/api/info/news', json={'topic': 'A股'})
    assert topic_res.status_code == 200, topic_res.text
    assert topic_res.json()['kind'] == 'news'


def test_topic_aliases_and_rejects_stock_mix():
    assert info.InfoSearchRequest(kind='news', topic='A股').topic == 'a_share'
    assert info.InfoSearchRequest(kind='news', topic='可转债').topic == 'convertible'
    assert info.InfoSearchRequest(kind='news', topic='固收+').topic == 'fixed_income_plus'
    assert info.InfoSearchRequest(kind='research', topic='策略').topic == 'strategy'
    assert info.InfoSearchRequest(kind='research', topic='金工').topic == 'quant'
    assert info.InfoSearchRequest(kind='research', topic='转债').topic == 'convertible'
    with pytest.raises(ValueError, match='同时传证券代码'):
        info.InfoSearchRequest(kind='news', topic='A股', symbol='600519.SH')
    with pytest.raises(ValueError, match='公告检索不支持'):
        info.InfoSearchRequest(kind='announcement', topic='A股')
    with pytest.raises(ValueError, match='仅支持'):
        info.InfoSearchRequest(kind='news', topic='策略')


def test_topic_news_keeps_index_titles_without_query_phrase():
    hu = {
        'title': '收评：沪指震荡收涨0.4% 算力芯片概念股活跃',
        'source': '中国经济网',
        'url': 'http://finance.ce.cn/stock/gsgdbd/202612/t20261202_3317724.shtml',
        'summary': '两市成交回升',
    }
    two_city = {
        'title': '沪深两市成交额超1万亿元',
        'source': '证券时报',
        'url': 'https://example.test/amount',
        'summary': '全市场成交',
    }
    assert info._matches_topic(hu, 'news', 'a_share')
    assert info._matches_topic(two_city, 'news', 'a_share')
    assert info._is_usable_news(hu, require_keyword=False)
    assert not info._keyword_in_news(hu, 'A股市场总量')
    assert not info._matches_topic({
        'title': '硬科技回暖！端侧AI领涨，科创芯片设计ETF华宝摸高2%',
        'summary': 'A股成交回升 沪指',
    }, 'news', 'a_share')
    assert not info._matches_topic({
        'title': '华商基金张永志：把回撤纪律写进投资流程 让主动管理服务绝对收益',
        'summary': '把回撤纪律写进投资流程',
    }, 'news', 'fixed_income_plus')
    assert not info._matches_topic({
        'title': '智评理财吸金榜||11月国有理财吸金榜出炉，交银理财纯固收类产品表现优秀',
        'summary': '纯固收类产品表现优秀',
    }, 'news', 'fixed_income_plus')
    assert info._matches_topic({
        'title': '个人养老金“固收+”货架年末再上新 嘉实双利债券增设Y类份额',
        'summary': '二级债基增设Y份额',
    }, 'news', 'fixed_income_plus')
    kept, rejected = info._select_news(
        [info._normalize_row(hu, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None),
         info._normalize_row(two_city, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=None)],
        topic='a_share',
    )
    assert len(kept) == 2
    assert rejected == 0


def test_topic_news_drops_company_filings_seo_and_attachments():
    rows = [
        {
            'title': '嘉益股份：关于预计触发可转债转股价格向下修正条件的提示性公告',
            'source': '证券日报网',
            'url': 'http://www.zqrb.cn/gscy/ggkx/2026-12-10/A1796898413089.html',
            'summary': '可转债转股价格',
        },
        {
            'title': '贵州茅台更新报告：市场化改革破局，真实需求重估',
            'source': '浙商证券',
            'url': 'https://ai.eastmoney.com/report/detail?infoCode=AP202604041821024050',
            'summary': '投资要点',
        },
        {
            'title': '股票个股行情查询,一、股票市场概述|东方财富|金融市场|贵州茅台|投资者|投资策略_新浪新闻',
            'source': '新浪网',
            'url': 'https://k.sina.com.cn/article_1.html',
            'summary': 'A股',
        },
        {
            'title': '1.2026年第十批茅台酒处置（724瓶酒、37条烟）.xlsx',
            'source': '贵州省公共资源交易云',
            'url': 'http://www.prechina.net/websiteAttach/1588/313598_1.xlsx',
            'summary': '附件',
        },
        {
            'title': '中证转债指数收跌0.94%，33只可转债收涨',
            'source': '南方财经网',
            'url': 'https://example.test/cb',
            'summary': '转债市场',
        },
        {
            'title': '盛德鑫泰：控股股东解除可转债质押',
            'source': '中国基金报',
            'url': 'https://example.test/pledge',
            'summary': '可转债质押',
        },
    ]
    parsed = [
        info._normalize_row(r, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
        for r in rows
    ]
    a_share, _ = info._select_news(parsed, topic='a_share')
    assert a_share == []
    limit_up = info._normalize_row({
        'title': '涨停复盘：41只股涨停 诚邦股份6天4板',
        'source': '东方财富网', 'url': 'https://example.test/zt', 'summary': '两市涨停',
    }, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=None)
    assert not info._matches_topic(limit_up, 'news', 'a_share')
    cb, rejected = info._select_news(parsed, topic='convertible')
    assert len(cb) == 1
    assert '中证转债' in cb[0]['title']
    assert rejected >= 4


def test_topic_research_keeps_theme_reports_not_stock_comments():
    keep = {
        'title': '金工量化投资周报：防御风格回暖，300指增基金略占优',
        'source': '华泰证券', 'url': 'https://example.test/q', 'summary': '金工',
        'institution': '华泰证券', 'published_at': '2026-12-14',
    }
    strategy = {
        'title': '2027年港股年度策略：长夜未央，微光可寻',
        'source': '广发证券', 'url': 'https://example.test/s', 'summary': '策略',
        'institution': '广发证券', 'published_at': '2026-12-14',
    }
    cb = {
        'title': '循锚而动 | 2027年可转债策略',
        'source': '券商', 'url': 'https://example.test/cb', 'summary': '转债',
        'institution': '某券商', 'published_at': '2026-12-01',
    }
    drop = {
        'title': '胜宏科技脱水研报：1.6T光模块放量与H股募资扩产并进',
        'source': '券商', 'url': 'https://example.test/stock', 'summary': '个股',
        'institution': '某券商', 'published_at': '2026-12-01',
    }
    rating = {
        'title': '中金公司：维持MINIMAX跑赢行业评级 目标价786港元',
        'source': '中金公司', 'url': 'https://example.test/r', 'summary': '评级',
        'institution': '中金公司', 'published_at': '2026-12-01',
    }
    morning = {
        'title': '晨会纪要',
        'source': 'tdx', 'url': 'https://example.test/m', 'summary': '晨会',
        'institution': None, 'published_at': '2026-12-16',
    }
    req = info.InfoSearchRequest(kind='research', topic='金工')
    kept = info._select_research([keep, strategy, cb, drop, rating, morning], req)
    assert [r['title'] for r in kept] == [keep['title']]
    industry = {
        'title': '证券行业2027年度策略报告：从周期弹性到结构韧性',
        'source': '平安证券', 'url': 'https://ai.eastmoney.com/report/detail?infoCode=1',
        'summary': '券商', 'institution': '平安证券', 'published_at': '2026-12-08',
    }
    brokerage = {
        'title': '证券业2027年投资策略报告：审势知变，分化掘金',
        'source': '中国银河', 'url': 'https://ai.eastmoney.com/report/detail?infoCode=3',
        'summary': '证券业', 'institution': '中国银河', 'published_at': '2026-12-07',
    }
    media = {
        'title': '头部券商2027年投资策略展望：经济向新而行 市场稳中求进',
        'source': '证券日报', 'url': '', 'summary': '投资策略',
        'institution': None, 'published_at': '2026-11-12',
    }
    fund_news = {
        'title': '券商年度策略强化红利低波配置逻辑，红利低波ETF易方达（563020）受资金青睐',
        'source': '金融界', 'url': 'https://fund.jrj.com.cn/2026/12/10140759444274.shtml',
        'summary': 'ETF', 'institution': None, 'published_at': '2026-12-10',
    }
    market = {
        'title': '市场策略周报：政策底夯实，指数以震荡整固为主',
        'source': '广发证券', 'url': 'https://ai.eastmoney.com/report/detail?infoCode=2',
        'summary': '市场策略', 'institution': '广发证券', 'published_at': '2026-12-16',
    }
    strat = info._select_research(
        [keep, strategy, cb, drop, rating, morning, industry, brokerage, media, fund_news, market],
        info.InfoSearchRequest(kind='research', topic='策略'),
    )
    assert [r['title'] for r in strat] == [market['title'], strategy['title']]
    cbs = info._select_research([keep, strategy, cb, drop, rating, morning],
                                info.InfoSearchRequest(kind='research', topic='转债'))
    assert [r['title'] for r in cbs] == [cb['title']]


def test_auto_topic_research_skips_stock_like_tdx_and_merges_choice(home, monkeypatch):
    tdx = [{
        'title': '晨会纪要', 'published_at': '2026-12-16', 'symbol': None,
        'source': 'tdx', 'url': 'https://example.test/m', 'summary': '晨会',
        'body': None, 'info_type': 'research', 'provider': 'tdx',
        'tool': 'wenda_report_query', 'rating': None, 'institution': None, 'body_truncated': False,
    }]
    choice = [{
        'title': '金工量化投资周报：防御风格回暖，300指增基金略占优',
        'published_at': '2026-12-14', 'symbol': None, 'source': '华泰证券',
        'url': 'https://example.test/q', 'summary': '金工', 'body': None,
        'info_type': 'research', 'provider': 'choice', 'tool': 'mx_finance_search_news',
        'rating': None, 'institution': '华泰证券', 'body_truncated': False,
    }]
    called = []

    async def fake_run(name, kind, req):
        called.append(name)
        assert req.topic == 'quant'
        if name == 'akshare':
            return info._source_result(name, status='unavailable', tool='stock_research_report_em')
        if name == 'tdx':
            return info._source_result(name, status='empty', tool='wenda_report_query',
                                       rows=[], reason='过滤后没有该主题研报')
        if name == 'choice':
            return info._source_result(name, status='ok', tool='mx_finance_search_news',
                                       rows=choice, truncated=True)
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_research_reports(topic='金工', provider='auto', limit=10))
    assert called == ['akshare', 'tdx', 'choice']
    assert answer['provider'] == 'choice'
    assert '金工量化' in answer['items'][0]['title']
    assert '脱水研报' not in json.dumps(answer, ensure_ascii=False)
    assert 'text_preview' not in answer


def test_maotai_symbol_news_still_stops_at_akshare(home, monkeypatch):
    news = [{
        'title': f'10派256元！600519，分红320亿元，登记{i}！',
        'published_at': '2026-12-11', 'symbol': '600519.SH',
        'source': '证券时报', 'url': f'http://finance.eastmoney.com/a/{i}.html',
        'summary': '中期分红', 'body': None, 'info_type': 'news', 'provider': 'akshare',
        'tool': 'stock_news_em', 'rating': None, 'institution': None, 'body_truncated': False,
    } for i in range(10)]
    called = []

    async def fake_run(name, kind, req):
        called.append(name)
        assert req.topic is None
        assert req.symbol == '600519.SH'
        if name == 'akshare':
            return info._source_result(name, status='ok', tool='stock_news_em', rows=news)
        raise AssertionError(f'auto should stop at akshare, got {name}')

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_news(symbol='600519.SH', provider='auto', limit=10))
    assert called == ['akshare']
    assert answer['provider'] == 'akshare'
    assert answer['row_count'] == 10


def test_yingmi_nested_items_use_publish_date():
    raw = {
        'status': 'ok',
        'data': {
            'success': True,
            'data': {
                'total': 1, 'page': 1, 'pageSize': 10, 'totalPages': 1,
                'items': [{
                    'title': '收评：沪指放量涨0.49% 消费股集体走强',
                    'summary': '两市成交回升',
                    'sources': '钱眼',
                    'url': 'https://example.test/hu',
                    'publishDate': '2026-12-16 15:05:00',
                }],
            },
        },
    }
    items, pages = info._yingmi_news_items(raw)
    assert pages == 1
    mapped = {
        'title': items[0]['title'],
        'published_at': items[0]['publishDate'],
        'source': items[0]['sources'],
        'url': items[0]['url'],
        'summary': items[0]['summary'],
    }
    row = info._normalize_row(mapped, kind='news', provider='yingmi',
                              tool='SearchFinancialNews', symbol=None)
    assert row['published_at'] == '2026-12-16'
    assert row['source'] == '钱眼'
    assert info._matches_topic(row, 'news', 'a_share')


def test_news_dedupes_same_title_different_urls_same_day():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(info, '_default_window', lambda: ('2026-11-16', '2026-12-16'))
    parsed = [
        info._normalize_row(r, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=None)
        for r in [
            {'title': '供需失衡下的新券红利：可转债上市初期超额收益机制与策略研究',
             'published_at': '2026-12-16', 'source': '中国基金报-电子报',
             'url': 'https://www.chnfund.com/article/AR7fc9d2f3', 'summary': '可转债'},
            {'title': '供需失衡下的新券红利：可转债上市初期超额收益机制与策略研究',
             'published_at': '2026-12-16', 'source': '中国基金报',
             'url': 'http://mp.weixin.qq.com/s?__biz=MzA5MDEzNjQwMA==', 'summary': '可转债'},
        ]
    ]
    result = info._finish_news(
        'yingmi', 'SearchFinancialNews', parsed,
        info.InfoSearchRequest(kind='news', topic='可转债', limit=10), elapsed=0,
        requested_n=10, fetched_n=2,
    )
    monkeypatch.undo()
    assert result['row_count'] == 1
    assert result['truncated'] is False


def test_news_dedupes_near_duplicate_reprints_same_day():
    parsed = [
        info._normalize_row(r, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=None)
        for r in [
            {'title': '两家国企借道可转债，新进上海银行前十大股东!',
             'published_at': '2026-12-08', 'source': '中国基金报',
             'url': 'https://example.test/a', 'summary': '可转债'},
            {'title': '又见“白衣骑士”！两家国企借道可转债，新进上海银行前十大股东',
             'published_at': '2026-12-09', 'source': '券商中国',
             'url': 'https://example.test/b', 'summary': '可转债'},
        ]
    ]
    kept = info._dedupe_news(parsed)
    assert len(kept) == 1
    assert '两家国企借道可转债' in kept[0]['title']


def test_keyword_drops_xueqiu_and_requires_maotai_in_title_or_summary():
    assert info._keyword_in_news({'title': '贵州茅台涨超1%', 'summary': ''}, '贵州茅台')
    assert info._keyword_in_news({'title': '7只科技股退场！茅台笑到最后', 'summary': ''}, '贵州茅台')
    assert info._keyword_in_news(
        {'title': 'A股股王，再创年内新高', 'summary': '贵州茅台股价再创年内新高'}, '贵州茅台',
    )
    assert not info._keyword_in_news(
        {'title': '主动ETF最新调仓，来了', 'summary': '贵州省国企改革与科技持仓调整'}, '贵州茅台',
    )
    xueqiu = {
        'title': '贵州茅台中期分红320亿元将于下周登记',
        'source': '雪球基金资讯',
        'url': 'https://xueqiu.com/s/SH600519',
        'summary': '贵州茅台分红',
    }
    assert not info._is_usable_news(xueqiu, keyword='贵州茅台', require_keyword=True)
    ticker = {
        'title': '$贵州茅台(SH600519)$',
        'source': '雪球基金资讯',
        'url': 'https://xueqiu.com/1',
        'summary': '贵州茅台',
    }
    assert not info._is_usable_news(ticker, keyword='贵州茅台', require_keyword=True)


def test_topic_research_sorts_newest_first_and_drops_media(home, monkeypatch):
    old = {
        'title': '大类资产配置研究系列(9)-可转债配置：低估值增强与风格轮动',
        'published_at': '2024-05-30', 'symbol': None, 'source': '开源证券',
        'url': 'https://data.tdx.com.cn/tdxfiles/yb/old.pdf', 'summary': '转债配置',
        'body': None, 'info_type': 'research', 'provider': 'tdx',
        'tool': 'wenda_report_query', 'rating': None, 'institution': '开源证券',
        'body_truncated': False,
    }
    media = {
        'title': '供需失衡下的新券红利：可转债上市初期超额收益机制与策略研究',
        'published_at': '2026-12-16', 'symbol': None, 'source': '中国基金报',
        'url': '', 'summary': '可转债', 'body': None, 'info_type': 'research',
        'provider': 'choice', 'tool': 'mx_finance_search_news',
        'rating': None, 'institution': None, 'body_truncated': False,
    }
    assert not info._matches_topic(media, 'research', 'convertible')
    assert not info._matches_topic({
        'title': '固收资产配置深度报告：分化、聚焦与互补，2026Q3基金季报里的转债投资线索',
        'source': '长江证券', 'url': 'https://ai.eastmoney.com/report/detail?infoCode=x',
        'summary': '二级债基',
    }, 'research', 'convertible')
    fresh = {
        'title': '2027年可转债年度策略：而今迈步从头越',
        'published_at': '2026-12-15', 'symbol': None, 'source': '国海证券',
        'url': 'https://ai.eastmoney.com/report/detail?infoCode=1', 'summary': '转债策略',
        'body': None, 'info_type': 'research', 'provider': 'choice',
        'tool': 'mx_finance_search_news', 'rating': None, 'institution': '国海证券',
        'body_truncated': False,
    }

    async def fake_run(name, kind, req):
        if name == 'akshare':
            return info._source_result(name, status='unavailable', tool='stock_research_report_em')
        if name == 'tdx':
            return info._source_result(name, status='ok', tool='wenda_report_query',
                                       rows=[old], truncated=False)
        if name == 'choice':
            return info._source_result(name, status='ok', tool='mx_finance_search_news',
                                       rows=[fresh], truncated=True)
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_research_reports(topic='转债', provider='auto', limit=10))
    titles = [item['title'] for item in answer['items']]
    assert titles[0].startswith('2027年可转债年度策略')
    assert titles.index('2027年可转债年度策略：而今迈步从头越') < titles.index(old['title'])
    assert 'text_preview' not in answer
    with Path(answer['csv_path']).open(encoding='utf-8-sig') as f:
        dumped = list(csv.DictReader(f))
    assert dumped[0]['summary']
    assert dumped[0]['published_at'] == '2026-12-15'


def _research_row(title, *, source, published_at, url=None,
                  summary='策略', provider='choice'):
    if url is None:
        url = f'https://ai.eastmoney.com/report/detail?infoCode={abs(hash(title)) % 10_000_000}'
    return {
        'title': title, 'published_at': published_at, 'symbol': None, 'source': source,
        'url': url, 'summary': summary, 'body': None, 'info_type': 'research',
        'provider': provider, 'tool': 'mx_finance_search_news', 'rating': None,
        'institution': source, 'body_truncated': False,
    }


def test_research_dedupes_same_broker_day_core_prefers_url():
    empty = _research_row(
        'A股投资策略周报：市场反弹之后，后续怎么走？',
        source='招商证券', published_at='2026-10-11', url='',
    )
    linked = _research_row(
        '【招商策略】市场反弹之后,后续怎么走?——A股投资策略周报(1011)',
        source='招商证券', published_at='2026-10-11',
        url='https://ai.eastmoney.com/report/detail?infoCode=AP202610111830336209',
    )
    later_week = _research_row(
        'A股投资策略周报：政策底夯实，指数以震荡整固为主',
        source='招商证券', published_at='2026-10-18',
        url='https://ai.eastmoney.com/report/detail?infoCode=2',
    )
    kept = info._dedupe_news([empty, linked, later_week], research=True)
    assert len(kept) == 2
    assert kept[0]['url'].startswith('https://ai.eastmoney.com')
    assert '市场反弹之后' in kept[0]['title']
    assert kept[1]['published_at'] == '2026-10-18'


def test_index_flash_open_close_same_day_prefers_url():
    close_empty = info._normalize_row({
        'title': '中证转债指数收跌0.43%，65只可转债收涨',
        'published_at': '2026-11-26', 'source': '南方财经网', 'url': '',
        'summary': '中证转债指数收跌0.43%',
    }, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
    close_url = info._normalize_row({
        'title': '中证转债指数收跌0.43%报417.7，成交额为1063亿元。宏图转债跌幅居前',
        'published_at': '2026-11-26', 'source': '新华财经',
        'url': 'https://www.cnfin.com/kx/detail/20261126/4500610_1.html',
        'summary': '中证转债指数收跌0.43%',
    }, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
    open_empty = info._normalize_row({
        'title': '中证转债指数开盘涨0.52%，报421.70点',
        'published_at': '2026-11-26', 'source': '每日经济新闻', 'url': '',
        'summary': '中证转债指数开盘涨0.52%',
    }, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
    open_url = info._normalize_row({
        'title': '中证转债指数开盘上涨0.52%，报421.70。宏图转债涨幅居前',
        'published_at': '2026-11-26', 'source': '新华财经',
        'url': 'https://www.cnfin.com/kx/detail/20261126/open.html',
        'summary': '中证转债指数开盘上涨0.52%',
    }, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
    other_day = info._normalize_row({
        'title': '中证转债指数收跌0.94%报424.18，成交额为694亿元',
        'published_at': '2026-12-16', 'source': '新华财经',
        'url': 'https://www.cnfin.com/kx/detail/20261216/4509786_1.html',
        'summary': '中证转债指数收跌0.94%',
    }, kind='news', provider='choice', tool='mx_finance_search_news', symbol=None)
    kept = info._dedupe_news([close_empty, close_url, open_empty, open_url, other_day])
    assert len(kept) == 3
    titles = [r['title'] for r in kept]
    assert any('收跌0.43%' in t and r.get('url') for r, t in zip(kept, titles))
    assert any('开盘' in t and '0.52%' in t and r.get('url') for r, t in zip(kept, titles))
    assert any('0.94%' in t for t in titles)
    assert all(r.get('url') for r in kept)


def test_index_flash_does_not_merge_keyword_stock_news():
    a = info._normalize_row({
        'title': '贵州茅台中期分红320亿元将于下周登记',
        'published_at': '2026-12-11', 'source': '每日经济新闻',
        'url': 'https://example.test/a', 'summary': '贵州茅台',
    }, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=None)
    b = info._normalize_row({
        'title': '贵州茅台旗下进出口公司换帅陈璐接任董事长',
        'published_at': '2026-12-11', 'source': '每日经济新闻',
        'url': 'https://example.test/b', 'summary': '贵州茅台',
    }, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=None)
    kept = info._dedupe_news([a, b])
    assert len(kept) == 2


def test_research_dedupe_keeps_guojin_xunmao_on_different_days():
    a = _research_row(
        '循锚而动 | 2027年可转债策略', source='国金证券', published_at='2026-12-04',
        url='https://ai.eastmoney.com/report/detail?infoCode=AP202612041832366433',
        summary='转债策略框架一',
    )
    b = _research_row(
        '2027年可转债策略：循锚而动', source='国金证券', published_at='2026-12-01',
        url='https://ai.eastmoney.com/report/detail?infoCode=AP202612011832xxx',
        summary='转债策略框架二不同开头',
    )
    kept = info._dedupe_news([a, b], research=True)
    assert len(kept) == 2
    assert {r['published_at'] for r in kept} == {'2026-12-04', '2026-12-01'}


def test_choice_topic_research_uses_full_page_not_first_fifty(home, monkeypatch):
    """Newer on-topic reports can sit after rank 50 in a relevance list."""
    older = [
        ['2027年可转债年度策略：而今迈步从头越', '摘要', '2026-12-15', '国海证券',
         'https://ai.eastmoney.com/report/detail?infoCode=new1', '', 'REPORT'],
        ['可转债周报：转债小幅收涨，中价、中盘转债表现占优', '摘要', '2026-12-15', '东方金诚',
         'https://ai.eastmoney.com/report/detail?infoCode=new2', '', 'REPORT'],
        ['可转债周报：把握转债下修博弈：概率预测与修后定价', '摘要', '2026-12-14', '华创证券',
         'https://ai.eastmoney.com/report/detail?infoCode=new3', '', 'REPORT'],
        ['可转债择时与配置周报：内需现支撑，转债周度信号转暖', '摘要', '2026-12-13', '国泰海通',
         'https://ai.eastmoney.com/report/detail?infoCode=new4', '', 'REPORT'],
        ['可转债周报：如何看光伏转债再破位？', '摘要', '2026-12-13', '天风证券',
         'https://ai.eastmoney.com/report/detail?infoCode=new5', '', 'REPORT'],
        ['2027年可转债投资策略：云高风自起，守拙待春归', '摘要', '2026-12-08', '国联民生',
         'https://ai.eastmoney.com/report/detail?infoCode=new6', '', 'REPORT'],
        ['可转债周报：快速轮动行情刻画与转债历史表现', '摘要', '2026-12-07', '华创证券',
         'https://ai.eastmoney.com/report/detail?infoCode=mid1', '', 'REPORT'],
        ['转债周策略：近期可转债交易结构和持有结构有何亮点', '摘要', '2026-12-06', '国联民生',
         'https://ai.eastmoney.com/report/detail?infoCode=old3', '', 'REPORT'],
        ['循锚而动 | 2027年可转债策略', '摘要乙', '2026-12-04', '国金证券',
         'https://ai.eastmoney.com/report/detail?infoCode=old2', '', 'REPORT'],
        ['2027年可转债策略：循锚而动', '摘要甲', '2026-12-01', '国金证券',
         'https://ai.eastmoney.com/report/detail?infoCode=old1', '', 'REPORT'],
    ]
    later_newer = [
        ['转债市场日度跟踪20261215', '摘要', '2026-12-15', '华创证券',
         'https://ai.eastmoney.com/report/detail?infoCode=late1', '', 'REPORT'],
        ['可转债周报：本周上涨', '摘要', '2026-12-13', '光大证券',
         'https://ai.eastmoney.com/report/detail?infoCode=late2', '', 'REPORT'],
        ['【山证可转债】耐普转02投资价值分析:正股业绩或持续改善,建议关注转债下修博弈',
         '摘要', '2026-12-11', '山西证券',
         'https://ai.eastmoney.com/report/detail?infoCode=late3', '', 'REPORT'],
        ['可转债周报：光伏转债的定价已较悲观', '摘要', '2026-12-10', '长江证券',
         'https://ai.eastmoney.com/report/detail?infoCode=late4', '', 'REPORT'],
        ['可转债周报：转债守中、下修藏暖', '摘要', '2026-12-07', '天风证券',
         'https://ai.eastmoney.com/report/detail?infoCode=late5', '', 'REPORT'],
    ]
    filler = [
        [f'可转债周报：填充{i}', '摘要', '2026-11-01', f'券商{i}',
         f'https://ai.eastmoney.com/report/detail?infoCode=fill{i}', '', 'REPORT']
        for i in range(45)
    ]
    page = older + filler + later_newer
    assert len(page) > 50
    assert all(row[0] not in {r[0] for r in page[:50]} for row in later_newer)

    sizes = []

    async def fake_ensure(name):
        return [{'name': 'mx_finance_search_news'}], None

    async def fake_invoke(provider, tool, arguments, timeout):
        sizes.append(arguments['size'])
        return _choice_payload(page[:arguments['size']])

    monkeypatch.setattr(info, 'ensure_tools', fake_ensure)
    monkeypatch.setattr(info, 'cached_tools', lambda name: [{'name': 'mx_finance_search_news'}])
    monkeypatch.setattr(info, '_invoke_document', fake_invoke)

    req = info.InfoSearchRequest(kind='research', topic='转债', limit=10)
    result = asyncio.run(info._choice_fetch('research', req))
    assert sizes == [info.CHOICE_DOC_SIZE_MAX]
    titles = [r['title'] for r in result['rows']]
    assert '转债市场日度跟踪20261215' in titles
    assert '可转债周报：本周上涨' in titles
    assert '可转债周报：光伏转债的定价已较悲观' in titles
    assert '【山证可转债】耐普转02投资价值分析:正股业绩或持续改善,建议关注转债下修博弈' in titles
    assert '2027年可转债策略：循锚而动' not in titles
    assert '循锚而动 | 2027年可转债策略' not in titles
    assert '转债周策略：近期可转债交易结构和持有结构有何亮点' not in titles
    assert '可转债周报：转债守中、下修藏暖' not in titles
    parsed = [
        info._normalize_row(
            {'title': r[0], '摘要': r[1], '发布时间': r[2], '来源': r[3], '跳转链接': r[4], '信息类型': r[6]},
            kind='research', provider='choice', tool='mx_finance_search_news', symbol=None,
        )
        for r in page
    ]
    unique, truncated = info._choice_topic_research_unique(
        parsed, req, fetched_n=len(page), requested_n=info.CHOICE_DOC_SIZE_MAX,
    )
    assert [r['title'] for r in unique[:10]] == titles
    assert '可转债周报：转债守中、下修藏暖' in [r['title'] for r in unique]
    assert truncated is True
    assert result['truncated'] is True
    assert 'text_preview' not in result


def test_choice_research_unique_before_limit_keeps_newer_reports(home, monkeypatch):
    newest = [
        _research_row(f'可转债周报：十二月跟踪{i}', source=f'券商{i}',
                      published_at=f'2026-12-{15 - i:02d}',
                      url=f'https://ai.eastmoney.com/report/detail?infoCode={i}',
                      summary='转债')
        for i in range(8)
    ]
    copies = []
    for row in newest[:3]:
        copies.append({**row, 'url': row['url'] + '-copy'})
    old = _research_row(
        '大类资产配置研究系列(9)-可转债配置：低估值增强与风格轮动',
        source='开源证券', published_at='2024-05-30',
        url='https://data.tdx.com.cn/tdxfiles/yb/old.pdf', summary='转债',
        provider='tdx',
    )

    async def fake_run(name, kind, req):
        if name == 'akshare':
            return info._source_result(name, status='unavailable', tool='stock_research_report_em')
        if name == 'tdx':
            return info._source_result(name, status='ok', tool='wenda_report_query',
                                       rows=[old], truncated=False)
        if name == 'choice':
            # Unique-before-clip would send 8 distinct 2026 reports, not copies.
            return info._source_result(name, status='ok', tool='mx_finance_search_news',
                                       rows=info._dedupe_news(newest + copies, research=True),
                                       truncated=True)
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_research_reports(topic='转债', provider='auto', limit=10))
    dates = [item['published_at'] for item in answer['items']]
    assert all(d.startswith('2026-12') for d in dates[:8])
    assert '2024-05-30' not in dates[:8]
    assert answer['truncated'] is True
    assert 'text_preview' not in answer


def test_strategy_duplicate_not_counted_as_complete_coverage(home, monkeypatch):
    rows = [
        _research_row('A股投资策略周报告：当前市场较前期明显趋稳', source='华龙证券',
                      published_at='2026-12-15',
                      url='https://ai.eastmoney.com/report/detail?infoCode=AP1'),
        _research_row('A股市场2027年年度投资策略报告：韧者行远', source='渤海证券',
                      published_at='2026-12-12',
                      url='https://ai.eastmoney.com/report/detail?infoCode=AP2'),
        _research_row('A股投资策略周报：市场反弹之后，后续怎么走？', source='招商证券',
                      published_at='2026-10-11', url=''),
        _research_row('【招商策略】市场反弹之后,后续怎么走?——A股投资策略周报(1011)',
                      source='招商证券', published_at='2026-10-11',
                      url='https://ai.eastmoney.com/report/detail?infoCode=AP202610111830336209'),
    ]

    async def fake_run(name, kind, req):
        if name == 'akshare':
            return info._source_result(name, status='unavailable', tool='stock_research_report_em')
        if name == 'tdx':
            return info._source_result(name, status='empty', tool='wenda_report_query')
        if name == 'choice':
            return info._source_result(name, status='ok', tool='mx_finance_search_news',
                                       rows=rows, truncated=False)
        raise AssertionError(name)

    monkeypatch.setattr(info, '_run_provider', fake_run)
    answer = asyncio.run(info.search_research_reports(topic='策略', provider='auto', limit=10))
    titles = [item['title'] for item in answer['items']]
    assert sum('市场反弹之后' in t for t in titles) == 1
    assert answer['row_count'] == 3
    assert answer['truncated'] is False
    assert 'text_preview' not in answer


def test_announcement_does_not_stamp_request_symbol_without_evidence():
    row = info._normalize_row(
        {'标题': '中国交建：日常关联交易公告', '摘要': '无关公司', '时间': '2026-12-22'},
        kind='announcement', provider='tdx', tool='wenda_notice_query', symbol='128100.SZ',
        accepted=['128100.SZ'],
    )
    assert row['symbol'] is None
    assert not info._announcement_matches(row, ['128100.SZ', '601800.SH'], ['某转债', '某正股'])
    news = info._normalize_row(
        {'标题': '茅台新闻', '摘要': '短摘要', '时间': '2026-12-11'},
        kind='news', provider='tdx', tool='wenda_news_query', symbol='600519.SH',
    )
    assert news['symbol'] == '600519.SH'


def test_announcement_keeps_name_match_without_digit_code():
    row = info._normalize_row(
        {'标题': '贵州茅台：2025年年度报告', '摘要': '董事会决议', '时间': '2026-03-31', '证券简称': '贵州茅台'},
        kind='announcement', provider='tdx', tool='wenda_notice_query', symbol='600519.SH',
        accepted=['600519.SH'],
    )
    assert row['symbol'] is None
    assert info._announcement_matches(row, ['600519.SH'], ['贵州茅台'])
    finished = info._finish_announcements(
        'tdx', 'wenda_notice_query', [row],
        info.InfoSearchRequest(kind='announcement', symbol='600519.SH'),
        elapsed=0, plan={'accepted': ['600519.SH'], 'searched': ['600519.SH'], 'names': ['贵州茅台']},
    )
    assert finished['status'] == 'ok'
    assert finished['rows'][0]['symbol'] == '600519.SH'
    assert 'text_preview' not in finished


def test_announcement_unrelated_rows_are_empty(home):
    rows = [
        info._normalize_row(
            {'标题': '某基金今日净值公告', '摘要': '与北交所代码无关', '时间': '2026-12-22', '代码': '159919'},
            kind='announcement', provider='choice', tool='mx_finance_search_notice',
            symbol='404002.BJ', accepted=['404002.BJ'],
        )
    ]
    finished = info._finish_announcements(
        'choice', 'mx_finance_search_notice', rows,
        info.InfoSearchRequest(kind='announcement', symbol='404002.BJ'),
        elapsed=0, plan={'accepted': ['404002.BJ'], 'searched': ['404002.BJ'], 'names': []},
    )
    assert finished['status'] == 'empty'
    assert finished['row_count'] == 0
    assert '不一致' in (finished['reason'] or '')


def test_announcement_keyword_filters_unrelated_latest_list(home):
    rows = [
        info._normalize_row(
            {'标题': '某基金今日净值公告', '摘要': '最新披露', '时间': '2026-12-22'},
            kind='announcement', provider='choice', tool='mx_finance_search_notice', symbol=None,
        ),
        info._normalize_row(
            {'标题': '可转债赎回实施公告', '摘要': '触发赎回', '时间': '2026-12-22'},
            kind='announcement', provider='choice', tool='mx_finance_search_notice', symbol=None,
        ),
    ]
    req = info.InfoSearchRequest(kind='announcement', keyword='可转债 赎回')
    finished = info._finish_announcements('choice', 'mx_finance_search_notice', rows, req, elapsed=0)
    assert finished['status'] == 'ok'
    assert finished['row_count'] == 1
    assert '赎回' in finished['rows'][0]['title']
    empty = info._finish_announcements(
        'choice', 'mx_finance_search_notice', rows[:1],
        info.InfoSearchRequest(kind='announcement', keyword='可转债'),
        elapsed=0,
    )
    assert empty['status'] == 'empty'
    assert '关键词' in (empty['reason'] or '')
