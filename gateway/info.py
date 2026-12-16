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
CHOICE_DOC_SIZE_MAX = 100
YINGMI_NEWS_MAX_PAGES = 5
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
    # AKShare stock_news_em is a news feed. Choice mx_finance_search_news mixes
    # research snippets, attachments and web crawl hits — last resort, then filtered.
    'news': ['akshare', 'tdx', 'yingmi', 'choice'],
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
_NEWS_REJECT_TITLE = re.compile(
    r'(更新报告|跟踪报告|公司信息更新报告|投资要点|深度报告|调研报告|点评报告|'
    r'季报点评|中报点评|年报点评|评级报告|目标价|'
    r'\.xlsx|\.xls|\.csv|\.docx?|\.zip|处置项目清单|'
    r'今日资金流向一览|股价实时查询|揭秘.{0,12}投资秘密)',
    re.I,
)
_NEWS_JUNK_SOURCE = re.compile(r'智慧股[仓谷]|股仓网')
_NEWS_REPORT_URL = re.compile(
    r'ai\.eastmoney\.com/report|/pdf/H3_|data\.eastmoney\.com/report|data\.tdx\.com\.cn/tdxfiles',
    re.I,
)
_NEWS_BROKER_SOURCE = re.compile(r'(证券|资管|研究院)(?:股份|有限)?$')
_NEWS_NONNEWS_TYPE = re.compile(r'REPORT|NOTICE|RESEARCH|INV_RPT|ANN', re.I)
_NEWS_OPINION = re.compile(r'^(要不|我觉得|求教|请问)|搞个特别分红')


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


def _local_window(req: InfoSearchRequest) -> tuple[str | None, str | None]:
    """Date filter actually applied locally.

    News always has a window: the caller's dates, or the last 30 days when omitted.
    Announcements and research only filter when the caller passed dates.
    """
    if req.start_date and req.end_date:
        return req.start_date, req.end_date
    if req.kind == 'news':
        return _default_window()
    return None, None


def _in_window(published_at: str | None, start: str | None, end: str | None) -> bool:
    if not start or not end:
        return True
    day = norm_date(published_at) if published_at else None
    if not day:
        try:
            day = date.fromisoformat(str(published_at or '')[:10]).isoformat()
        except ValueError:
            return False
    try:
        date.fromisoformat(day)
    except ValueError:
        return False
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


def _keyword_in_news(row: dict, keyword: str) -> bool:
    blob = f"{row.get('title') or ''} {row.get('summary') or ''}"
    if keyword in blob:
        return True
    tokens = [t for t in re.split(r'[\s,，、]+', keyword) if len(t) >= 2]
    if re.fullmatch(r'[\u4e00-\u9fff]+', keyword) and len(keyword) >= 2:
        tokens.extend(keyword[i:i + 2] for i in range(len(keyword) - 1))
    return any(t in blob for t in tokens)


def _is_usable_news(row: dict, raw: dict | None = None, *, keyword: str | None = None,
                    require_keyword: bool = False) -> bool:
    """Keep media news; drop research snippets, attachments and SEO crawl hits."""
    title = str(row.get('title') or '')
    source = str(row.get('source') or '')
    url = str(row.get('url') or '')
    if len(title) < 8 or title in {'动态', '随笔', '评论', '转发'}:
        return False
    if _NEWS_OPINION.search(title):
        return False
    if _NEWS_REJECT_TITLE.search(title):
        return False
    if title.count('|') >= 3:
        return False
    if _NEWS_JUNK_SOURCE.search(title) or _NEWS_JUNK_SOURCE.search(source):
        return False
    if _NEWS_REPORT_URL.search(url):
        return False
    if re.search(r'\.(xlsx|xls|csv|zip)(?:$|\?)', url, re.I):
        return False
    if _NEWS_BROKER_SOURCE.search(source) and re.search(r'报告|评级|目标价|增持|买入|超配', title):
        return False
    info_type = str((raw or {}).get('信息类型') or (raw or {}).get('info_type') or '')
    if info_type and _NEWS_NONNEWS_TYPE.search(info_type):
        return False
    if require_keyword and keyword and not _keyword_in_news(row, keyword):
        return False
    return True


def _select_news(parsed: list[dict], raw_rows: list[dict] | None = None, *,
                 keyword: str | None = None, require_keyword: bool = False) -> tuple[list[dict], int]:
    kept = []
    rejected = 0
    raw_rows = raw_rows or []
    for i, row in enumerate(parsed):
        if not row:
            continue
        raw = raw_rows[i] if i < len(raw_rows) else None
        if _is_usable_news(row, raw, keyword=keyword, require_keyword=require_keyword):
            kept.append(row)
        else:
            rejected += 1
    return kept, rejected


def _norm_news_url(url: str | None) -> str:
    text = str(url or '').strip()
    if not text:
        return ''
    return text.split('#', 1)[0].rstrip('/').casefold()


def _dedupe_news(rows: list[dict]) -> list[dict]:
    """Keep the first news row per URL, or per title+date+source when URL is empty."""
    seen: set[tuple] = set()
    out = []
    for row in rows:
        url_key = _norm_news_url(row.get('url'))
        if url_key:
            key: tuple = ('url', url_key)
        else:
            title = _SPACE_RE.sub(' ', str(row.get('title') or '')).strip().casefold()
            source = _SPACE_RE.sub(' ', str(row.get('source') or '')).strip().casefold()
            key = ('meta', title, str(row.get('published_at') or ''), source)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _clip(rows: list[dict], limit: int, extra_truncated: bool = False) -> tuple[list[dict], bool]:
    truncated = extra_truncated or len(rows) > limit
    return rows[:limit], truncated


def _source_has_no_more(attempt: dict) -> bool:
    """True when this attempt proves the source has no further matching news."""
    status = attempt.get('status')
    if status in ('empty', 'unavailable'):
        return True
    if status == 'ok':
        return not attempt.get('truncated')
    return False


def _merged_news_rows(attempts: list[dict]) -> list[dict]:
    rows = []
    for attempt in attempts:
        if attempt.get('status') == 'ok':
            rows.extend(attempt.get('rows') or [])
    return _dedupe_news(rows)


def _grow_news_size(current: int, *, unique_n: int, limit: int, cap: int) -> int | None:
    """Next page size after a full page still has fewer unique news than limit."""
    if current >= cap or unique_n >= limit:
        return None
    grown = min(cap, max(current + (limit - unique_n), current * 2))
    return grown if grown > current else None


def _news_truncated(*, unique_n: int, limit: int, fetched_n: int, requested_n: int | None,
                    extra_truncated: bool) -> bool:
    """Dedup itself is not truncation. A full upstream page that still lacks unique rows is."""
    if extra_truncated or unique_n > limit:
        return True
    if unique_n >= limit:
        return False
    if requested_n is None:
        return False
    return fetched_n >= requested_n


def _prepared_news(parsed: list[dict], req: InfoSearchRequest,
                   raw_rows: list[dict] | None = None) -> tuple[list[dict], int]:
    usable, rejected = _select_news(
        parsed, raw_rows, keyword=req.keyword, require_keyword=bool(req.keyword and not req.symbol),
    )
    return _dedupe_news(_filter_rows(usable, req)), rejected


def _filter_rows(rows: list[dict], req: InfoSearchRequest) -> list[dict]:
    start, end = _local_window(req)
    out = []
    for row in rows:
        if not _in_window(row.get('published_at'), start, end):
            continue
        out.append(row)
    return out


def _source_result(provider: str, *, status: str, reason: str | None = None, tool: str | None = None,
                   rows: list[dict] | None = None, truncated: bool = False, elapsed: float = 0,
                   environment_error: bool = False, rejected_non_news: int = 0) -> dict:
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
        'rejected_non_news': rejected_non_news,
        'rows': data,
    }


_REQUESTED_DEFAULT = object()


def _finish_news(provider: str, tool: str, parsed: list[dict], req: InfoSearchRequest, *,
                 elapsed: float, extra_truncated: bool = False, raw_rows: list[dict] | None = None,
                 requested_n: int | None | object = _REQUESTED_DEFAULT, fetched_n: int | None = None) -> dict:
    usable, rejected = _select_news(
        parsed, raw_rows, keyword=req.keyword, require_keyword=bool(req.keyword and not req.symbol),
    )
    rows = _dedupe_news(_filter_rows(usable, req))
    kept = rows[:req.limit]
    if fetched_n is None:
        fetched_n = len(raw_rows) if raw_rows is not None else len([p for p in parsed if p])
    if requested_n is _REQUESTED_DEFAULT:
        requested_n = req.limit
    truncated = _news_truncated(
        unique_n=len(rows), limit=req.limit, fetched_n=fetched_n, requested_n=requested_n,
        extra_truncated=extra_truncated,
    )
    if kept:
        return _source_result(provider, status='ok', tool=tool, rows=kept, truncated=truncated,
                              elapsed=elapsed, rejected_non_news=rejected)
    start, end = _local_window(req)
    if usable and not rows:
        defaulted = not (req.start_date and req.end_date)
        return _source_result(
            provider, status='empty', tool=tool, rows=[], truncated=False, elapsed=elapsed,
            rejected_non_news=rejected,
            reason=f'{start}至{end} 窗口内没有可用新闻'
                   f'{"（调用方未给日期，使用最近 30 天）" if defaulted else ""}，不当作成功结果',
        )
    if rejected:
        return _source_result(
            provider, status='empty', tool=tool, rows=[], truncated=False, elapsed=elapsed,
            rejected_non_news=rejected,
            reason=f'来源返回了条目，过滤后没有可用新闻（已排除研报/附件/网页收录 {rejected} 条，不当作成功新闻）',
        )
    return _source_result(provider, status='empty', tool=tool, rows=[], truncated=False,
                          elapsed=elapsed, rejected_non_news=0)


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
    start, end = _local_window(req) if kind == 'news' else (req.start_date, req.end_date)
    when = f'{start}至{end}' if start else '最近'
    topic = KIND_LABELS[kind]
    if kind == 'research':
        topic = '券商研报观点评级目标价'
    elif kind == 'news':
        topic = '财经新闻媒体报道，只要新闻不要研报评级公告或附件'
    entity = req.symbol or req.keyword or ''
    extra = req.keyword if req.symbol and req.keyword else ''
    query = f'查询{entity} {extra} {when}的{topic}'.strip()
    t0 = time.monotonic()
    if kind != 'news':
        args = {'query': query, 'size': min(req.limit, 50), 'chunkType': 'chunk'}
        raw = await _invoke_document('choice', tool_name, args, 45)
        raw_rows = _parse_choice_rows(raw)
        parsed = [_normalize_row(r, kind=kind, provider='choice', tool=tool_name, symbol=req.symbol) for r in raw_rows]
        elapsed = time.monotonic() - t0
        rows = _filter_rows([r for r in parsed if r], req)
        kept, truncated = _clip(rows, req.limit, extra_truncated=len(raw_rows) >= CHOICE_DOC_SIZE_MAX)
        return _source_result('choice', status='ok' if kept else 'empty', tool=tool_name,
                              rows=kept, truncated=truncated, elapsed=elapsed)
    size = min(req.limit, 50)
    raw_rows: list[dict] = []
    parsed: list[dict | None] = []
    extra_truncated = False
    while True:
        raw = await _invoke_document(
            'choice', tool_name, {'query': query, 'size': size, 'chunkType': 'chunk'}, 45,
        )
        raw_rows = _parse_choice_rows(raw)
        parsed = [_normalize_row(r, kind='news', provider='choice', tool=tool_name, symbol=req.symbol)
                  for r in raw_rows]
        extra_truncated = extra_truncated or len(raw_rows) >= CHOICE_DOC_SIZE_MAX
        unique, _rejected = _prepared_news(parsed, req, raw_rows)
        if len(unique) >= req.limit or len(raw_rows) < size:
            break
        nxt = _grow_news_size(size, unique_n=len(unique), limit=req.limit, cap=CHOICE_DOC_SIZE_MAX)
        if nxt is None:
            break
        size = nxt
    elapsed = time.monotonic() - t0
    return _finish_news(
        'choice', tool_name, parsed, req, elapsed=elapsed, extra_truncated=extra_truncated,
        raw_rows=raw_rows, requested_n=size, fetched_n=len(raw_rows),
    )


async def _tdx_fetch(kind: Kind, req: InfoSearchRequest) -> dict:
    tools, err = await ensure_tools('tdx')
    tool_name = TDX_TOOLS[kind]
    catalog = tools or cached_tools('tdx')
    if err and not any(t.get('name') == tool_name for t in catalog):
        return _source_result('tdx', status='unavailable', reason=err, tool=tool_name)
    if not any(t.get('name') == tool_name for t in catalog):
        return _source_result('tdx', status='unavailable', reason='通达信能力目录没有该资讯工具', tool=tool_name)
    start, end = (req.start_date, req.end_date) if req.start_date else _default_window()
    asked = min(req.limit, 50)
    args = {
        'query': f'{req.symbol or ""} {req.keyword or ""} {KIND_LABELS[kind]}'.strip(),
        'top_k': asked,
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
    elapsed = time.monotonic() - t0
    if kind == 'news':
        # top_k is not forwarded by 通达信; a full page cannot be continued.
        return _finish_news(
            'tdx', tool_name, parsed, req, elapsed=elapsed, requested_n=asked, fetched_n=len(parsed),
        )
    rows = _filter_rows([r for r in parsed if r], req)
    kept, truncated = _clip(rows, req.limit)
    return _source_result('tdx', status='ok' if kept else 'empty', tool=tool_name,
                          rows=kept, truncated=truncated, elapsed=elapsed)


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
    elapsed = time.monotonic() - t0
    source_n = len(src_rows or [])
    extra = source_n >= 100
    if kind == 'news':
        return _finish_news(
            'akshare', api, parsed, req, elapsed=elapsed, extra_truncated=extra, requested_n=None,
            fetched_n=source_n,
        )
    rows = _filter_rows([r for r in parsed if r], req)
    kept, truncated = _clip(rows, req.limit, extra_truncated=extra)
    return _source_result('akshare', status='ok' if kept else 'empty', tool=api,
                          rows=kept, truncated=truncated, elapsed=elapsed)


async def _yingmi_fetch(kind: Kind, req: InfoSearchRequest) -> dict:
    if kind != 'news':
        return _source_result('yingmi', status='unavailable',
                              reason='盈米 fund_research_content 是基金投研资讯，不能替代上市公司公告或券商研报',
                              tool='SearchFinancialNews')
    from . import yingmi
    t0 = time.monotonic()
    win = _local_window(req)
    page_size = min(req.limit, 50)
    parsed: list[dict] = []
    extra = False
    last_fetched = 0
    for page in range(1, YINGMI_NEWS_MAX_PAGES + 1):
        raw = await yingmi.search_research_content(
            keyword=req.keyword or req.symbol,
            kind='news',
            start_date=win[0],
            end_date=win[1],
            page=page,
            page_size=page_size,
        )
        src = raw.get('data') if isinstance(raw, dict) else None
        if not isinstance(src, list):
            src = []
        last_fetched = len(src)
        extra = extra or bool(raw.get('truncated'))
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
            row = _normalize_row(mapped, kind='news', provider='yingmi', tool='SearchFinancialNews',
                                 symbol=req.symbol)
            if row:
                parsed.append(row)
        unique, _rejected = _prepared_news(parsed, req)
        if len(unique) >= req.limit or last_fetched < page_size:
            break
    elapsed = time.monotonic() - t0
    return _finish_news(
        'yingmi', 'SearchFinancialNews', parsed, req, elapsed=elapsed, extra_truncated=extra,
        requested_n=page_size, fetched_n=last_fetched,
    )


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
            'provider': row.get('provider'),
            'summary': _plain(row.get('summary'), SUMMARY_MAX),
            **({k: row[k] for k in ('rating', 'institution') if row.get(k)}),
        })
    return items


def _package(req: InfoSearchRequest, attempts: list[dict], start: float) -> dict:
    ok_empty = [a for a in attempts if a['status'] == 'empty']
    errors = [a for a in attempts if a['status'] == 'error']
    unavail = [a for a in attempts if a['status'] == 'unavailable']
    if req.kind == 'news':
        merged = _merged_news_rows(attempts)
        rows = merged[:req.limit]
        used_providers = []
        for row in rows:
            name = row.get('provider')
            if name and name not in used_providers:
                used_providers.append(name)
        used = used_providers[0] if used_providers else None
        limit_clipped = len(merged) > req.limit
        source_extra = any(a.get('truncated') for a in attempts if a.get('status') == 'ok' and a.get('rows'))
        proven = bool(attempts) and all(_source_has_no_more(a) for a in attempts)
        if rows:
            if len(rows) < req.limit:
                source_truncated = (not proven) or source_extra or limit_clipped
            else:
                source_truncated = limit_clipped or source_extra
        else:
            source_truncated = False
    else:
        winner = next((a for a in attempts if a['status'] == 'ok' and a.get('rows')), None)
        rows = list(winner['rows']) if winner else []
        used = winner['provider'] if winner else None
        used_providers = [used] if used else []
        source_truncated = bool(winner and winner.get('truncated'))
    if rows:
        status = 'partial' if source_truncated else 'success'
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
    complete = status == 'success' and not source_truncated and bool(rows)
    rid = uuid.uuid4().hex
    folder = config.ROOT / 'local/results'
    csv_rows = [{k: row.get(k) for k in CSV_COLUMNS} for row in rows]
    csv_path, desc = write_csv_and_describe(csv_rows, folder / f'{rid}.csv', list(CSV_COLUMNS))
    items = _preview_items(rows)
    trimmed, shown_cols, total_cols = preview_rows_within_budget(
        items, max_rows=INFO_PREVIEW_ROWS, max_cols=8, max_bytes=min(MAX_MCP_PREVIEW_BYTES, 8000),
    )
    preview_omitted = len(trimmed) < len(items) or shown_cols < total_cols
    truncated = source_truncated
    dates = sorted({norm_date(r.get('published_at')) or str(r.get('published_at') or '')[:10]
                    for r in rows if r.get('published_at')})
    dates = [d for d in dates if d]
    notes = []
    if source_truncated:
        notes.append('来源或条数上限截断，CSV 含本次返回的全部行，不能当作已取尽上游。')
    if preview_omitted:
        notes.append(f'响应预览只含 {len(trimmed)}/{len(items)} 行，完整本次结果见 CSV；预览缩短不等于检索不完整。')
    if rows and any(a['status'] == 'error' for a in attempts):
        notes.append('部分来源失败，已保留成功来源的结果。')
    if any(a.get('rejected_non_news') for a in attempts):
        notes.append('已丢弃研报片段、附件或网页收录，不当作成功新闻。')
    if status == 'empty':
        notes.append('来源已成功检索，当前条件下没有匹配的可用新闻/公告/研报；这不是源不可用。')
    if status == 'unavailable':
        notes.append('所选来源没有可用的新闻/公告/研报检索能力，或未配置；不是空结果。')
    if any(a.get('environment_error') for a in attempts):
        notes.append('部分失败是本环境访问上游失败（例如 TLS 握手），不能据此断定该源本身不可用。')
    win_start, win_end = _local_window(req)
    sources = [{k: v for k, v in a.items() if k != 'rows'} for a in attempts]
    answer = {
        'status': status,
        'complete': complete,
        'kind': req.kind,
        'provider': used,
        'providers': used_providers if rows else ([used] if used else []),
        'row_count': len(rows),
        'full_row_count': len(rows),
        'preview_row_count': len(trimmed),
        'truncated': truncated,
        'incomplete': source_truncated,
        'preview_omitted': preview_omitted,
        'csv_path': csv_path,
        'date_range': [dates[0], dates[-1]] if dates else ([win_start, win_end] if win_start else None),
        'source_window': {
            'start_date': win_start,
            'end_date': win_end,
            'defaulted': req.kind == 'news' and not req.start_date,
        },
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
            'truncated': source_truncated,
            'preview_omitted': preview_omitted,
            'row_count': len(rows),
        },
        'raw_path': str(folder / f'{rid}.raw.json'),
        'data_path': str(folder / f'{rid}.json'),
        'download_url': f'/api/results/{rid}/csv',
    }
    if preview_omitted:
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
        'preview_omitted', 'full_row_count', 'preview_row_count', 'provider', 'providers', 'coverage',
    ])


async def search_information(request: InfoSearchRequest) -> dict:
    request = InfoSearchRequest.model_validate(request.model_dump())
    start = time.monotonic()
    if request.provider == 'auto':
        order = list(AUTO_ROUTES[request.kind])
    else:
        order = [request.provider]
    attempts = []
    merge_news = request.provider == 'auto' and request.kind == 'news'
    for name in order:
        result = await _run_provider(name, request.kind, request)
        attempts.append(result)
        if result['status'] == 'ok' and result.get('rows'):
            if name in config.PROVIDERS:
                core.record(name, True)
            if merge_news:
                if len(_merged_news_rows(attempts)) >= request.limit:
                    break
                continue
            break
    return _package(request, attempts, start)


async def search_news(**kwargs) -> dict:
    return await search_information(InfoSearchRequest(kind='news', **kwargs))


async def search_announcements(**kwargs) -> dict:
    return await search_information(InfoSearchRequest(kind='announcement', **kwargs))


async def search_research_reports(**kwargs) -> dict:
    return await search_information(InfoSearchRequest(kind='research', **kwargs))
