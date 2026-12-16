"""News, announcement and research-report search.

Reuses already-connected sources (Choice MCP document tools, 通达信 wenda_*_query,
AKShare SDK, 盈米 fund news). Does not call Tushare exclusive news/notice/report
APIs. Wind/iFinD get_stock_events are structured corporate actions, not text
retrieval — they are reported as unavailable, never as an empty success.

Default responses keep short summaries only. Full/long text lives in the local
CSV. Success payloads never include text_preview. Truncation is always marked.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from . import config, core
from .generic_data import cached_tools, ensure_tools
from .market_provider import normalize_symbol
from .parsing import json_objects, norm_date
from .tabular import (
    MAX_MCP_PREVIEW_BYTES,
    preview_notice,
    preview_rows_within_budget,
    prioritize_keys,
    write_csv_and_describe,
)

Kind = Literal['news', 'announcement', 'research']
ProviderName = Literal['auto', 'choice', 'tdx', 'akshare', 'yingmi', 'wind', 'ifind', 'tushare']

KIND_LABELS = {
    'news': '新闻',
    'announcement': '公告',
    'research': '研究报告',
}
INFO_PREVIEW_ROWS = 8
SUMMARY_MAX = 80
BODY_CSV_MAX = 4000
CSV_COLUMNS = (
    'title', 'published_at', 'symbol', 'source', 'url', 'summary', 'body',
    'info_type', 'provider', 'tool', 'rating', 'institution', 'body_truncated',
)
DOCUMENT_TOOL_RE = re.compile(
    r'(?:^mx_finance_search_(?:news|notice)$|^wenda_(?:news|notice|report)_query$)',
    re.I,
)
CHOICE_TOOLS = {
    'news': 'mx_finance_search_news',
    'announcement': 'mx_finance_search_notice',
    'research': 'mx_finance_search_news',
}
TDX_TOOLS = {
    'news': 'wenda_news_query',
    'announcement': 'wenda_notice_query',
    'research': 'wenda_report_query',
}
AKSHARE_APIS = {
    'news': 'stock_news_em',
    'announcement': 'stock_individual_notice_report',
    'research': 'stock_research_report_em',
}
AUTO_ROUTES = {
    'news': ['choice', 'tdx', 'akshare', 'yingmi'],
    'announcement': ['choice', 'tdx', 'akshare'],
    'research': ['akshare', 'tdx', 'choice'],
}
STATIC_UNAVAILABLE = {
    'wind': 'Wind MCP 仅有 get_stock_events 结构化公司行动，不含新闻/公告正文或研报检索。',
    'ifind': 'iFinD MCP 仅有 get_stock_events 结构化披露事件，不含新闻/公告正文或研报检索。',
    'tushare': 'Tushare 新闻/公告/研报接口需要专属权限，本网关不调用。',
}
TITLE_KEYS = ('title', '标题', '新闻标题', '公告标题', '报告名称')
TIME_KEYS = ('published_at', '发布时间', '公告日期', '日期', '时间', 'publishTime', 'publishedDate', 'datetime')
URL_KEYS = ('url', '跳转链接', '新闻链接', '网址', '链接', '报告PDF链接')
SOURCE_KEYS = ('source', '来源', '文章来源', '机构')
SUMMARY_KEYS = ('summary', '摘要', '新闻内容', 'content')
BODY_KEYS = ('body', '正文', '新闻内容', '摘要', 'content')
RATING_KEYS = ('rating', '东财评级', '评级')
INSTITUTION_KEYS = ('institution', '机构')
_TAG_RE = re.compile(r'<[^>]+>')
_SPACE_RE = re.compile(r'\s+')
_CODE6_RE = re.compile(r'^\d{6}(?:\.(?:SH|SZ|BJ))?$', re.I)


class InfoSearchRequest(BaseModel):
    kind: Kind = 'news'
    symbol: str | None = None
    keyword: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    provider: ProviderName = 'auto'
    limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode='after')
    def valid(self):
        keyword = (self.keyword or '').strip() or None
        self.keyword = keyword
        if self.symbol:
            ns = normalize_symbol(self.symbol)
            if not ns or ns.endswith('.CSI'):
                raise ValueError('证券代码格式不正确，需为 600519.SH 这类 A 股/转债/ETF 代码')
            self.symbol = ns
        if not self.symbol and not keyword:
            raise ValueError('请提供 symbol 或 keyword')
        for value in (self.start_date, self.end_date):
            if value and date.fromisoformat(value).isoformat() != value:
                raise ValueError('日期使用 YYYY-MM-DD')
        if bool(self.start_date) != bool(self.end_date):
            raise ValueError('时间范围需同时提供起止日期')
        if self.start_date and self.start_date > self.end_date:
            raise ValueError('开始日期不能晚于结束日期')
        return self


def is_document_tool(name: str) -> bool:
    return bool(DOCUMENT_TOOL_RE.search(str(name or '')))


def fetch_document(name, p, key, call):
    """Worker-side MCP call for document tools only (bypasses generic runnable())."""
    from .providers import Remote
    tool_name = call.get('tool')
    if not is_document_tool(tool_name):
        raise ValueError('只能执行已发现的资讯/公告/研报只读工具')
    tool = next((t for t in cached_tools(name) if t.get('name') == tool_name), None)
    if not tool:
        raise ValueError('能力目录中没有该资讯工具，请先刷新来源目录')
    args = call.get('arguments') or {}
    allowed = set((tool.get('inputSchema') or {}).get('properties') or {})
    if set(args) - allowed:
        raise ValueError('出现未声明参数')
    return Remote(name, p, key).call(tool_name, args)


def _plain(value, limit: int | None = None) -> str:
    text = unescape(_TAG_RE.sub(' ', str(value or '')))
    text = _SPACE_RE.sub(' ', text).strip()
    if limit is not None and len(text) > limit:
        return text[:limit].rstrip() + '…'
    return text


def _pick(row: dict, keys: tuple[str, ...]):
    for key in keys:
        val = row.get(key)
        if val not in (None, ''):
            return val
    return None


def _code6(symbol: str | None) -> str | None:
    if not symbol:
        return None
    m = re.search(r'(\d{6})', symbol)
    return m.group(1) if m else None


def _default_window():
    end = date.today()
    start = end - timedelta(days=30)
    return start.isoformat(), end.isoformat()


def _in_window(published_at: str | None, start: str | None, end: str | None) -> bool:
    if not start or not end or not published_at:
        return True
    day = norm_date(published_at) or str(published_at)[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return True
    return start <= day <= end


def _mcp_text(raw) -> str:
    if not isinstance(raw, dict):
        return ''
    parts = [c.get('text', '') for c in (raw.get('content') or []) if isinstance(c, dict) and c.get('type') == 'text']
    return '\n'.join(str(p) for p in parts if p)


def _parse_choice_rows(raw) -> list[dict]:
    text = _mcp_text(raw)
    rows = []
    for obj in list(json_objects(text)) or []:
        blocks = obj.get('data') if isinstance(obj, dict) else None
        if isinstance(obj, dict) and isinstance(obj.get('columns'), list) and isinstance(obj.get('items'), list):
            blocks = [obj]
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            cols = block.get('columns') or []
            items = block.get('items') or []
            if not (isinstance(cols, list) and isinstance(items, list)):
                continue
            for item in items:
                if isinstance(item, list):
                    rows.append({str(cols[i]): item[i] for i in range(min(len(cols), len(item)))})
                elif isinstance(item, dict):
                    rows.append(item)
    return rows


def _parse_tdx_rows(raw) -> list[dict]:
    payload = None
    if isinstance(raw, dict) and isinstance(raw.get('structuredContent'), dict):
        payload = raw['structuredContent']
    if payload is None:
        text = _mcp_text(raw)
        try:
            parsed = json.loads(text)
            payload = parsed if isinstance(parsed, dict) else None
        except Exception:
            payload = None
    if not isinstance(payload, dict):
        return []
    data = payload.get('data')
    if isinstance(data, list) and data and isinstance(data[0], list):
        headers = [str(h) for h in data[0]]
        rows = []
        for item in data[1:]:
            if isinstance(item, list):
                rows.append({headers[i]: item[i] for i in range(min(len(headers), len(item)))})
        return rows
    if isinstance(data, list) and (not data or isinstance(data[0], dict)):
        return [row for row in data if isinstance(row, dict)]
    return []


def _normalize_row(raw_row: dict, *, kind: str, provider: str, tool: str, symbol: str | None) -> dict | None:
    title = _plain(_pick(raw_row, TITLE_KEYS), 160)
    if not title:
        return None
    published = _pick(raw_row, TIME_KEYS)
    published_at = None
    if published is not None:
        published_at = norm_date(published) or _plain(published, 32)
    raw_symbol = _pick(raw_row, ('symbol', '证券代码', '股票代码', '代码'))
    row_symbol = symbol
    if raw_symbol and _CODE6_RE.fullmatch(str(raw_symbol).strip()):
        row_symbol = normalize_symbol(raw_symbol) or row_symbol
    source = _plain(_pick(raw_row, SOURCE_KEYS), 40) or provider
    url = _plain(_pick(raw_row, URL_KEYS), 300)
    body_raw = _pick(raw_row, BODY_KEYS)
    body = _plain(body_raw, BODY_CSV_MAX + 1) if body_raw is not None else ''
    body_truncated = bool(body and len(body) > BODY_CSV_MAX)
    if body_truncated:
        body = body[:BODY_CSV_MAX].rstrip() + '…'
    summary_src = _pick(raw_row, SUMMARY_KEYS)
    summary = _plain(summary_src if summary_src is not None else body, SUMMARY_MAX)
    rating = _plain(_pick(raw_row, RATING_KEYS), 20)
    institution = _plain(_pick(raw_row, INSTITUTION_KEYS), 40)
    return {
        'title': title,
        'published_at': published_at,
        'symbol': row_symbol,
        'source': source,
        'url': url or None,
        'summary': summary,
        'body': body or None,
        'info_type': kind,
        'provider': provider,
        'tool': tool,
        'rating': rating or None,
        'institution': institution or None,
        'body_truncated': body_truncated,
    }


def _filter_rows(rows: list[dict], req: InfoSearchRequest) -> list[dict]:
    out = []
    for row in rows:
        if not _in_window(row.get('published_at'), req.start_date, req.end_date):
            continue
        out.append(row)
    return out


def _source_result(provider: str, *, status: str, reason: str | None = None, tool: str | None = None,
                   rows: list[dict] | None = None, truncated: bool = False, elapsed: float = 0,
                   environment_error: bool = False) -> dict:
    data = rows or []
    return {
        'provider': provider,
        'status': status,
        'reason': reason,
        'tool': tool,
        'row_count': len(data),
        'truncated': truncated,
        'elapsed_seconds': round(elapsed, 2),
        'environment_error': environment_error,
        'rows': data,
    }


def _is_env_error(msg: str) -> bool:
    return bool(re.search(r'TLS|SSL|handshake|ConnectTimeout|ConnectError|NameResolution|timed out', msg or '', re.I))


async def _invoke_document(provider: str, tool: str, arguments: dict, timeout: int):
    return await core.invoke(provider, {'document_call': {'tool': tool, 'arguments': arguments}}, timeout)


async def _choice_fetch(kind: Kind, req: InfoSearchRequest) -> dict:
    tools, err = await ensure_tools('choice')
    tool_name = CHOICE_TOOLS[kind]
    if err and not any(t.get('name') == tool_name for t in tools):
        return _source_result('choice', status='unavailable', reason=err, tool=tool_name)
    if not any(t.get('name') == tool_name for t in (tools or cached_tools('choice'))):
        return _source_result('choice', status='unavailable', reason='Choice 能力目录没有该资讯工具', tool=tool_name)
    start, end = req.start_date, req.end_date
    when = f'{start}至{end}' if start else '最近'
    topic = KIND_LABELS[kind]
    if kind == 'research':
        topic = '券商研报观点评级目标价'
    entity = req.symbol or req.keyword or ''
    extra = req.keyword if req.symbol and req.keyword else ''
    query = f'查询{entity} {extra} {when}的{topic}'.strip()
    args = {'query': query, 'size': min(req.limit, 50), 'chunkType': 'chunk'}
    t0 = time.monotonic()
    raw = await _invoke_document('choice', tool_name, args, 45)
    parsed = [_normalize_row(r, kind=kind, provider='choice', tool=tool_name, symbol=req.symbol) for r in _parse_choice_rows(raw)]
    rows = _filter_rows([r for r in parsed if r], req)
    truncated = len(rows) >= min(req.limit, 50) or len(rows) >= 100
    return _source_result('choice', status='ok' if rows else 'empty', tool=tool_name,
                          rows=rows[:req.limit], truncated=truncated or len(rows) > req.limit,
                          elapsed=time.monotonic() - t0)


async def _tdx_fetch(kind: Kind, req: InfoSearchRequest) -> dict:
    tools, err = await ensure_tools('tdx')
    tool_name = TDX_TOOLS[kind]
    catalog = tools or cached_tools('tdx')
    if err and not any(t.get('name') == tool_name for t in catalog):
        return _source_result('tdx', status='unavailable', reason=err, tool=tool_name)
    if not any(t.get('name') == tool_name for t in catalog):
        return _source_result('tdx', status='unavailable', reason='通达信能力目录没有该资讯工具', tool=tool_name)
    start, end = (req.start_date, req.end_date) if req.start_date else _default_window()
    args = {
        'query': f'{req.symbol or ""} {req.keyword or ""} {KIND_LABELS[kind]}'.strip(),
        'top_k': min(req.limit, 50),
        'bdate': start,
        'edate': end,
    }
    if req.symbol:
        args['symbol'] = req.symbol
    if req.keyword:
        args['keywords'] = req.keyword
    t0 = time.monotonic()
    raw = await _invoke_document('tdx', tool_name, args, 45)
    parsed = [_normalize_row(r, kind=kind, provider='tdx', tool=tool_name, symbol=req.symbol) for r in _parse_tdx_rows(raw)]
    rows = _filter_rows([r for r in parsed if r], req)
    truncated = len(rows) >= min(req.limit, 50)
    return _source_result('tdx', status='ok' if rows else 'empty', tool=tool_name,
                          rows=rows[:req.limit], truncated=truncated or len(rows) > req.limit,
                          elapsed=time.monotonic() - t0)


async def _akshare_fetch(kind: Kind, req: InfoSearchRequest) -> dict:
    api = AKSHARE_APIS[kind]
    if not req.symbol:
        return _source_result('akshare', status='unavailable',
                              reason=f'AKShare {api} 需要证券代码，关键词检索请改用 Choice / 通达信 / 盈米',
                              tool=api)
    code = _code6(req.symbol)
    kwargs: dict[str, Any]
    if kind == 'news':
        kwargs = {'symbol': code}
    elif kind == 'announcement':
        start, end = (req.start_date, req.end_date) if req.start_date else _default_window()
        kwargs = {'security': code, 'symbol': '全部', 'begin_date': start, 'end_date': end}
    else:
        kwargs = {'symbol': code}
    t0 = time.monotonic()
    raw = await core.invoke('akshare', {'sdk_probe': {'api_name': api, 'kwargs': kwargs}}, 60)
    src_rows = raw.get('rows') if isinstance(raw, dict) else []
    parsed = [_normalize_row(r, kind=kind, provider='akshare', tool=api, symbol=req.symbol)
              for r in (src_rows or []) if isinstance(r, dict)]
    rows = _filter_rows([r for r in parsed if r], req)
    source_n = len(src_rows or [])
    truncated = source_n > req.limit or (kind == 'news' and source_n >= 100) or (kind == 'research' and source_n > req.limit)
    return _source_result('akshare', status='ok' if rows else 'empty', tool=api,
                          rows=rows[:req.limit], truncated=truncated,
                          elapsed=time.monotonic() - t0)


async def _yingmi_fetch(kind: Kind, req: InfoSearchRequest) -> dict:
    if kind != 'news':
        return _source_result('yingmi', status='unavailable',
                              reason='盈米 fund_research_content 是基金投研资讯，不能替代上市公司公告或券商研报',
                              tool='SearchFinancialNews')
    from . import yingmi
    t0 = time.monotonic()
    raw = await yingmi.search_research_content(
        keyword=req.keyword or req.symbol,
        kind='news',
        start_date=req.start_date,
        end_date=req.end_date,
        page=1,
        page_size=min(req.limit, 50),
    )
    src = raw.get('data') if isinstance(raw, dict) else None
    if not isinstance(src, list):
        src = []
    parsed = []
    for item in src:
        if not isinstance(item, dict):
            continue
        mapped = {
            'title': item.get('title') or item.get('newsTitle'),
            'published_at': item.get('publishTime') or item.get('publishedDate') or item.get('date'),
            'source': item.get('source') or item.get('media') or 'yingmi',
            'url': item.get('url') or item.get('link'),
            'summary': item.get('summary') or item.get('content') or item.get('digest'),
            'body': item.get('content') or item.get('summary'),
        }
        row = _normalize_row(mapped, kind='news', provider='yingmi', tool='SearchFinancialNews', symbol=req.symbol)
        if row:
            parsed.append(row)
    rows = _filter_rows(parsed, req)
    truncated = bool(raw.get('truncated')) or len(src) >= min(req.limit, 50)
    return _source_result('yingmi', status='ok' if rows else 'empty', tool='SearchFinancialNews',
                          rows=rows[:req.limit], truncated=truncated,
                          elapsed=time.monotonic() - t0)


async def _run_provider(name: str, kind: Kind, req: InfoSearchRequest) -> dict:
    if name in STATIC_UNAVAILABLE:
        return _source_result(name, status='unavailable', reason=STATIC_UNAVAILABLE[name])
    p = config.load()['providers'].get(name) if name in config.PROVIDERS else None
    if name in config.PROVIDERS and not core.available(name, p or {}):
        return _source_result(name, status='unavailable', reason='来源未启用或未配置')
    if name == 'yingmi' and kind != 'news':
        return _source_result('yingmi', status='unavailable',
                              reason='盈米 fund_research_content 是基金投研资讯，不能替代上市公司公告或券商研报',
                              tool='SearchFinancialNews')
    if name == 'yingmi':
        key = config.secrets().get(config.EXTENSION_KEYS['yingmi'], '')
        if not key or '填写' in key:
            return _source_result('yingmi', status='unavailable', reason='未配置盈米 YINGMI_API_KEY')
    try:
        if name == 'choice':
            return await _choice_fetch(kind, req)
        if name == 'tdx':
            return await _tdx_fetch(kind, req)
        if name == 'akshare':
            return await _akshare_fetch(kind, req)
        if name == 'yingmi':
            return await _yingmi_fetch(kind, req)
        return _source_result(name, status='unavailable', reason='该来源未接入资讯检索')
    except Exception as exc:
        msg = config.redact(str(exc) or type(exc).__name__)
        core.record(name, False, msg) if name in config.PROVIDERS else None
        return _source_result(name, status='error', reason=msg, environment_error=_is_env_error(str(exc)))


def _preview_items(rows: list[dict]) -> list[dict]:
    items = []
    for row in rows:
        items.append({
            'title': row.get('title'),
            'published_at': row.get('published_at'),
            'symbol': row.get('symbol'),
            'source': row.get('source'),
            'url': row.get('url'),
            'summary': _plain(row.get('summary'), SUMMARY_MAX),
            **({k: row[k] for k in ('rating', 'institution') if row.get(k)}),
        })
    return items


def _package(req: InfoSearchRequest, attempts: list[dict], start: float) -> dict:
    winner = next((a for a in attempts if a['status'] == 'ok' and a.get('rows')), None)
    rows = list(winner['rows']) if winner else []
    used = winner['provider'] if winner else None
    ok_empty = [a for a in attempts if a['status'] == 'empty']
    errors = [a for a in attempts if a['status'] == 'error']
    unavail = [a for a in attempts if a['status'] == 'unavailable']
    truncated = bool(winner and winner.get('truncated'))
    if winner:
        status = 'partial' if truncated else 'success'
    elif ok_empty:
        status = 'empty'
    elif errors and not unavail:
        status = 'error'
    elif unavail and not errors:
        status = 'unavailable'
    elif errors:
        status = 'error'
    else:
        status = 'unavailable'
    complete = status == 'success' and not truncated and bool(rows)
    rid = uuid.uuid4().hex
    folder = config.ROOT / 'local/results'
    csv_rows = [{k: row.get(k) for k in CSV_COLUMNS} for row in rows]
    csv_path, desc = write_csv_and_describe(csv_rows, folder / f'{rid}.csv', list(CSV_COLUMNS))
    items = _preview_items(rows)
    trimmed, shown_cols, total_cols = preview_rows_within_budget(
        items, max_rows=INFO_PREVIEW_ROWS, max_cols=8, max_bytes=min(MAX_MCP_PREVIEW_BYTES, 8000),
    )
    preview_truncated = len(trimmed) < len(items) or shown_cols < total_cols
    if preview_truncated:
        truncated = True
        complete = False
        if status == 'success':
            status = 'partial'
    dates = sorted({norm_date(r.get('published_at')) or str(r.get('published_at') or '')[:10]
                    for r in rows if r.get('published_at')})
    dates = [d for d in dates if d]
    notes = []
    if truncated:
        notes.append('结果已截断或不完整，完整/较长正文见本地 CSV，不能把预览当全量。')
    if winner and any(a['status'] == 'error' for a in attempts):
        notes.append('部分来源失败，已保留成功来源的结果。')
    if status == 'empty':
        notes.append('来源已成功检索，当前条件下没有匹配条目；这不是源不可用。')
    if status == 'unavailable':
        notes.append('所选来源没有可用的新闻/公告/研报检索能力，或未配置；不是空结果。')
    if any(a.get('environment_error') for a in attempts):
        notes.append('部分失败是本环境访问上游失败（例如 TLS 握手），不能据此断定该源本身不可用。')
    sources = [{k: v for k, v in a.items() if k != 'rows'} for a in attempts]
    answer = {
        'status': status,
        'complete': complete,
        'kind': req.kind,
        'provider': used,
        'providers': [used] if used else [],
        'row_count': len(rows),
        'full_row_count': len(rows),
        'preview_row_count': len(trimmed),
        'truncated': truncated,
        'incomplete': truncated or not complete,
        'csv_path': csv_path,
        'date_range': [dates[0], dates[-1]] if dates else ([req.start_date, req.end_date] if req.start_date else None),
        'source_window': {'start_date': req.start_date, 'end_date': req.end_date},
        'items': trimmed,
        'describe': desc,
        'sources': sources,
        'notes': notes,
        'attempts': sources,
        'query': req.model_dump(),
        'id': rid,
        'dataset': f'info_{req.kind}',
        'fetched_at': core.now(),
        'elapsed_seconds': round(time.monotonic() - start, 2),
        'coverage': {
            'status': 'complete' if complete else ('partial' if rows else status),
            'truncated': truncated,
            'row_count': len(rows),
        },
        'raw_path': str(folder / f'{rid}.raw.json'),
        'data_path': str(folder / f'{rid}.json'),
        'download_url': f'/api/results/{rid}/csv',
    }
    if truncated or preview_truncated:
        answer['preview_notice'] = preview_notice(
            len(trimmed), len(rows), csv_path,
            shown_cols=shown_cols if shown_cols < total_cols else None,
            total_cols=total_cols if shown_cols < total_cols else None,
        )
        answer['preview_only'] = True
    stored = {**answer, 'data': csv_rows, 'items': items}
    folder.mkdir(parents=True, exist_ok=True)
    config.write_json(folder / f'{rid}.raw.json', config.redact({'attempts': sources}))
    config.write_json(folder / f'{rid}.json', config.redact(stored))
    redacted = config.redact(answer)
    assert 'text_preview' not in redacted
    return prioritize_keys(redacted, [
        'status', 'complete', 'kind', 'csv_path', 'preview_notice', 'truncated', 'incomplete',
        'full_row_count', 'preview_row_count', 'provider', 'providers', 'coverage',
    ])


async def search_information(request: InfoSearchRequest) -> dict:
    request = InfoSearchRequest.model_validate(request.model_dump())
    start = time.monotonic()
    if request.provider == 'auto':
        order = list(AUTO_ROUTES[request.kind])
    else:
        order = [request.provider]
    attempts = []
    for name in order:
        result = await _run_provider(name, request.kind, request)
        attempts.append(result)
        if result['status'] == 'ok' and result.get('rows'):
            if name in config.PROVIDERS:
                core.record(name, True)
            break
    return _package(request, attempts, start)


async def search_news(**kwargs) -> dict:
    return await search_information(InfoSearchRequest(kind='news', **kwargs))


async def search_announcements(**kwargs) -> dict:
    return await search_information(InfoSearchRequest(kind='announcement', **kwargs))


async def search_research_reports(**kwargs) -> dict:
    return await search_information(InfoSearchRequest(kind='research', **kwargs))
