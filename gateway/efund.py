"""易方达 Index-Hub v3 (`etf.com.cn`) 客户端与高频 ETF/指数/场外基金业务封装。

协议要点（实测验证）：
- Base URL: https://www.etf.com.cn/api/etf-api-service
- 认证: Authorization: Bearer <EFUND_API_KEY> + X-Caller-Type: external（无换票步骤）
- 响应信封: {"success": true, "code": "0000", "message": "成功", "data": ...}
- 单位差异提醒:
  - /skill/v3/etf/detail 中 fundScale、netInflow 单位为【万元】
  - /skill/v3/search/etf-advanced 中规模、资金流单位为【元】
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
import uuid
from typing import Any

import httpx

from . import config
from .tabular import (
    MAX_MCP_PREVIEW_BYTES,
    PREVIEW_COL_LIMIT,
    PREVIEW_ROW_LIMIT,
    describe_rows,
    preview_notice,
    preview_rows_within_budget,
    prioritize_keys,
    write_csv_and_describe,
)

BASE_URL = 'https://www.etf.com.cn/api/etf-api-service'
DEFAULT_TIMEOUT = 25.0
FETCH_ALL_CONCURRENCY = 6
FETCH_ALL_MAX_PAGES = 30
_ORIG_ASYNC_CLIENT = httpx.AsyncClient
_http_clients: dict[int, httpx.AsyncClient] = {}


async def _request_raw(verb: str, url: str, *, headers: dict[str, str], query: dict[str, str], body: dict[str, Any] | None) -> httpx.Response:
    if httpx.AsyncClient is not _ORIG_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            if verb == 'GET':
                return await client.get(url, headers=headers, params=query)
            return await client.post(url, headers=headers, params=query, json=body or {})
    loop_id = id(asyncio.get_running_loop())
    client = _http_clients.get(loop_id)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=120.0),
        )
        _http_clients[loop_id] = client
    if verb == 'GET':
        return await client.get(url, headers=headers, params=query)
    return await client.post(url, headers=headers, params=query, json=body or {})


async def close_http_clients() -> None:
    clients = list(_http_clients.values())
    _http_clients.clear()
    for c in clients:
        try:
            await c.aclose()
        except Exception:
            pass

# 汇总官方 etf-fund-query / index-query / open-fund-query 全部白名单路径
EFUND_API_CATALOG: dict[str, tuple[str, str, str]] = {
    # ETF 查询 (etf-fund-query)
    '/skill/v3/search/etf-by-stock': ('POST', 'etf', '按股票代码反查持有该股的 ETF 及持仓权重'),
    '/skill/v3/search/etf-advanced': ('POST', 'etf', '多因子 ETF 筛选（规模/估值分位/资金流/费率/跟踪误差/股息率；金额单位为元）'),
    '/skill/v3/search/all': ('POST', 'etf', '综合搜索（ETF/指数/场外基金）'),
    '/skill/v3/etf/detail': ('GET', 'etf', '批量 ETF 深度档案（最多20只：规模[万元]、净流入[万元]、跟踪误差、夏普、最大回撤、联接基金）'),
    '/skill/v3/etf/holdings': ('POST', 'etf', '批量 ETF 前十大重仓股（最多10只）'),
    '/skill/v3/etf/etf-scale': ('GET', 'etf', 'ETF 历史规模/份额走势'),
    '/skill/v3/etf/return': ('GET', 'etf', 'ETF 多周期收益率'),
    '/skill/v3/etf/interval-return': ('GET', 'etf', 'ETF 指定区间收益率'),
    '/skill/v3/etf/dividends': ('GET', 'etf', 'ETF 分红明细'),
    '/skill/v3/discovery/top-etf': ('GET', 'etf', '热门/排行 ETF 榜单'),
    '/skill/v3/discovery/hot-search-recommend': ('GET', 'etf', '热门搜索推荐'),
    '/skill/v3/discovery/fund-manager-list': ('GET', 'etf', '基金经理榜单'),
    '/skill/v3/quote/etf/single': ('GET', 'etf', '单只 ETF 实时行情'),
    '/skill/v3/quote/etf/realtime': ('GET', 'etf', '批量 ETF 实时行情'),
    '/skill/v3/quote/etf/list': ('GET', 'etf', 'ETF 行情列表'),
    '/skill/v3/quote/etf/kline': ('GET', 'etf', 'ETF K线行情'),
    '/skill/v3/quote/stock/list': ('GET', 'etf', '股票行情列表'),
    # 指数查询 (index-query)
    '/skill/v3/search/index-by-stock': ('POST', 'index', '按股票代码反查包含该股的指数及权重'),
    '/skill/v3/search/index-advanced': ('POST', 'index', '多因子指数筛选'),
    '/skill/v3/search/index-by-risk': ('POST', 'index', '按风险收益指标（夏普/最大回撤/波动率）筛选指数'),
    '/skill/v3/index/detail': ('GET', 'index', '批量指数详情'),
    '/skill/v3/index/holdings': ('POST', 'index', '批量指数前十大成份股'),
    '/skill/v3/index/valuation': ('GET', 'index', '指数最新估值（PE/PB 及历史分位）'),
    '/skill/v3/index/valuation/history': ('GET', 'index', '指数历史估值序列'),
    '/skill/v3/index/dividend-ratio/{indexCode}': ('GET', 'index', '单只指数最新股息率'),
    '/skill/v3/index/dividend-ratio/history': ('GET', 'index', '指数历史股息率序列'),
    '/skill/v3/index/financial-indicators': ('GET', 'index', '指数最新财务指标（ROE/营收增速等）'),
    '/skill/v3/index/financial-indicators/history': ('GET', 'index', '指数历史财务指标序列'),
    '/skill/v3/index/return': ('GET', 'index', '指数多周期收益'),
    '/skill/v3/index/interval-return': ('GET', 'index', '指数指定区间收益'),
    '/skill/v3/discovery/index-hot-rank': ('GET', 'index', '指数热度榜'),
    '/skill/v3/discovery/index-surge-rank': ('GET', 'index', '指数涨幅榜'),
    '/skill/v3/quote/index/single': ('GET', 'index', '单只指数实时行情'),
    '/skill/v3/quote/index/realtime': ('GET', 'index', '批量指数实时行情'),
    '/skill/v3/quote/index/list': ('GET', 'index', '指数行情列表'),
    '/skill/v3/quote/index/kline': ('GET', 'index', '指数 K线行情'),
    # 场外基金查询 (open-fund-query)
    '/skill/v3/search/oef-advanced': ('POST', 'oef', '多因子场外基金/联接基金筛选'),
    '/skill/v3/search/offMarketIndex': ('POST', 'oef', '场外指数基金搜索'),
    '/skill/v3/search/fund-product': ('POST', 'oef', '基金产品搜索'),
    '/skill/v3/search/fund-manager': ('POST', 'oef', '基金经理搜索'),
    '/skill/v3/search/fund-manager-detail': ('GET', 'oef', '基金经理详情'),
    '/skill/v3/oef/detail': ('GET', 'oef', '批量场外基金详情'),
    '/skill/v3/oef/holdings': ('POST', 'oef', '批量场外基金重仓股'),
    '/skill/v3/oef/return': ('GET', 'oef', '场外基金多周期收益'),
    '/skill/v3/oef/interval-return': ('GET', 'oef', '场外基金指定区间收益'),
    '/skill/v3/oef/dividends': ('GET', 'oef', '场外基金分红明细'),
    '/skill/v3/oef/financial-report': ('GET', 'oef', '场外基金财务报告指标'),
}

_TEMPLATE_RE = re.compile(r'^/skill/v3/index/dividend-ratio/[A-Za-z0-9._-]+$')


def _api_key() -> str:
    key = config.secrets().get('EFUND_API_KEY', '').strip()
    if not key or '填写' in key:
        raise ValueError('未配置易方达 EFUND_API_KEY，请在 .env 或数据源配置中填写')
    return key


def _headers() -> dict[str, str]:
    return {
        'Authorization': f'Bearer {_api_key()}',
        'X-Caller-Type': 'external',
        'Accept': 'application/json',
    }


def _norm_code(code: str) -> str:
    raw = str(code or '').strip().upper()
    m = re.match(r'^([A-Z0-9]{4,12})(?:\.(?:SH|SZ|OF|BJ|CSI|HI))?$', raw)
    if not m:
        raise ValueError(f'无效证券/指数/基金代码：{code}')
    return m.group(1)


def _validate_path(path: str) -> str:
    clean = '/' + str(path or '').strip().lstrip('/')
    if clean in EFUND_API_CATALOG or _TEMPLATE_RE.fullmatch(clean):
        return clean
    raise ValueError(f'不支持的易方达接口路径：{path}（可先调用 fund_skill_invoke(provider="efund", action="catalog") 查看白名单）')


def _serialize_query(query: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (query or {}).items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            out[k] = ','.join(str(x) for x in v)
        elif isinstance(v, bool):
            out[k] = 'true' if v else 'false'
        else:
            out[k] = str(v)
    return out


def _extract_rows(data: Any) -> tuple[list[dict] | None, dict[str, Any] | None]:
    if isinstance(data, list) and (not data or isinstance(data[0], dict)):
        return data, None
    if isinstance(data, dict):
        # 易方达常见嵌套：{"serverTime": ..., "data": [...]} 或 {"list": [...], "totalCount": ...}
        for k in ('list', 'records', 'items', 'data'):
            v = data.get(k)
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                summary = {sk: sv for sk, sv in data.items() if sk != k}
                return v, summary or None
    return None, None


def _package_response(path: str, method: str, raw_body: dict[str, Any], *, unit_note: str | None = None) -> dict[str, Any]:
    data = raw_body.get('data')
    rows, summary = _extract_rows(data)
    out: dict[str, Any] = {
        'provider': 'efund',
        'method': method,
        'path': path,
        'status': 'ok',
    }
    if unit_note:
        out['unit_note'] = unit_note
    if summary:
        out['summary'] = summary

    if rows is not None:
        total = len(rows)
        out['row_count'] = total
        raw_bytes = len(json.dumps(rows, ensure_ascii=False, default=str).encode('utf-8')) if rows else 0
        if total > PREVIEW_ROW_LIMIT or raw_bytes > MAX_MCP_PREVIEW_BYTES:
            rid = uuid.uuid4().hex
            csv_path, desc = write_csv_and_describe(rows, config.ROOT / 'local/results' / f'{rid}.csv')
            trimmed_rows, shown_cols, total_cols = preview_rows_within_budget(
                rows,
                max_rows=min(PREVIEW_ROW_LIMIT, 20),
                max_cols=PREVIEW_COL_LIMIT,
                max_bytes=12000,
                drop_highlight_keys=True,
            )
            out['data'] = trimmed_rows
            out['truncated'] = True
            out['csv_path'] = csv_path
            out['preview_row_count'] = len(trimmed_rows)
            out['full_row_count'] = total
            if shown_cols < total_cols:
                out['preview_col_count'] = shown_cols
                out['full_col_count'] = total_cols
            out['describe'] = {
                'row_count': desc['row_count'],
                'col_count': desc['col_count'],
                'columns': desc['columns'][:PREVIEW_COL_LIMIT],
                'date_range': desc.get('date_range'),
                'unique_symbols': desc.get('unique_symbols'),
            }
            out['notice'] = preview_notice(
                len(trimmed_rows), total, csv_path,
                shown_cols=shown_cols if shown_cols < total_cols else None,
                total_cols=total_cols if shown_cols < total_cols else None,
            )
            out = prioritize_keys(out, [
                'provider', 'status', 'csv_path', 'notice', 'truncated',
                'full_row_count', 'preview_row_count', 'full_col_count', 'preview_col_count',
                'path', 'method', 'unit_note', 'summary', 'describe',
            ])
        else:
            out['data'] = rows
            out['truncated'] = False
            out['describe'] = describe_rows(rows)
    else:
        out['data'] = data
    return config.redact(out)


async def _invoke_raw(
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any]]:
    verb = str(method or 'GET').strip().upper()
    if verb not in ('GET', 'POST'):
        raise ValueError(f'易方达接口仅支持 GET 或 POST：{method}')
    clean_path = _validate_path(path)
    url = f'{BASE_URL}{clean_path}'
    headers = _headers()
    resp = await _request_raw(verb, url, headers=headers, query=_serialize_query(query), body=body)

    if resp.status_code != 200:
        raise RuntimeError(config.redact(f'易方达 {clean_path} 调用失败 HTTP {resp.status_code}: {resp.text[:300]}'))

    parsed = resp.json()
    if isinstance(parsed, dict) and (parsed.get('success') is False or (parsed.get('code') not in (None, '0000', 0, '0'))):
        code = parsed.get('code')
        msg = parsed.get('message') or str(parsed)[:200]
        raise RuntimeError(config.redact(f'易方达 {clean_path} 返回错误 ({code}): {msg}'))

    return clean_path, verb, (parsed if isinstance(parsed, dict) else {'data': parsed})


async def invoke(
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    unit_note: str | None = None,
) -> dict[str, Any]:
    clean_path, verb, parsed = await _invoke_raw(method, path, query=query, body=body)
    return _package_response(clean_path, verb, parsed, unit_note=unit_note)


async def search_etf_by_stock(
    stock_codes: list[str],
    page_num: int = 1,
    page_size: int = 20,
    sort_by: str | None = None,
    sort_order: str | None = None,
) -> dict[str, Any]:
    if not stock_codes:
        raise ValueError('stock_codes 不能为空')
    codes = [_norm_code(s) for s in stock_codes]
    body: dict[str, Any] = {
        'stockCodes': codes,
        'pageNum': max(1, int(page_num)),
        'pageSize': max(1, min(100, int(page_size))),
    }
    if sort_by:
        body['sortBy'] = sort_by
    if sort_order:
        body['sortOrder'] = sort_order
    res = await invoke(
        'POST',
        '/skill/v3/search/etf-by-stock',
        body=body,
        unit_note='按股票持仓反查 ETF（含持仓占比与匹配股票信息）',
    )
    res['stock_codes'] = codes
    return res


async def search_etf_advanced(
    filters: dict[str, Any] | None = None,
    page_num: int = 1,
    page_size: int = 20,
    sort_field: str | None = None,
    sort_order: str | None = None,
    keyword: str | None = None,
    fund_codes: list[str] | None = None,
    fetch_all: bool = False,
) -> dict[str, Any]:
    raw_filters = dict(filters or {})
    top_level_keys = {'keyword', 'sortField', 'sortOrder', 'fundCodes', 'page', 'pageSize', 'requestId'}
    body: dict[str, Any] = {}
    nested_filters: dict[str, Any] = {}
    for k, v in raw_filters.items():
        if v is None:
            continue
        if k == 'filters' and isinstance(v, dict):
            nested_filters.update(v)
        elif k in top_level_keys:
            body[k] = v
        elif k == 'pageNum':
            body.setdefault('page', v)
        else:
            nested_filters[k] = v
    if nested_filters:
        body['filters'] = nested_filters
    if keyword is not None:
        body['keyword'] = keyword
    if sort_field is not None:
        body['sortField'] = sort_field
    if sort_order is not None:
        body['sortOrder'] = sort_order
    if fund_codes:
        body['fundCodes'] = [_norm_code(c) for c in fund_codes]

    unit_note = (
        '多因子 ETF 筛选（注意：本接口中规模与资金流单位为【元】，与 etf/detail 的【万元】不同；'
        '单页上限 100 条；支持 page 翻页、sortField/sortOrder 服务端排序及 fetch_all=True 自动并发拉全量）'
    )

    if fetch_all:
        first_body = {**body, 'page': 1, 'pageSize': 100}
        clean_path, verb, parsed1 = await _invoke_raw('POST', '/skill/v3/search/etf-advanced', body=first_body)
        rows1, summary1 = _extract_rows(parsed1.get('data'))
        all_rows = list(rows1 or [])
        summary = dict(summary1 or {})
        total_num = int(summary.get('totalNum') or summary.get('totalCount') or summary.get('total') or len(all_rows))
        total_pages = max(1, min(FETCH_ALL_MAX_PAGES, math.ceil(total_num / 100))) if total_num > len(all_rows) else 1

        if total_pages > 1:
            sem = asyncio.Semaphore(FETCH_ALL_CONCURRENCY)

            async def _fetch_page(pg: int) -> tuple[int, list[dict]]:
                async with sem:
                    _, _, parsed_pg = await _invoke_raw('POST', '/skill/v3/search/etf-advanced', body={**body, 'page': pg, 'pageSize': 100})
                    pg_rows, _ = _extract_rows(parsed_pg.get('data'))
                    return pg, list(pg_rows or [])

            page_results = await asyncio.gather(*(_fetch_page(pg) for pg in range(2, total_pages + 1)))
            page_results.sort(key=lambda x: x[0])
            for _, pg_rows in page_results:
                all_rows.extend(pg_rows)

        # Deduplicate by trdCode/fundCode while preserving server sort order
        deduped: list[dict] = []
        seen_codes: set[str] = set()
        for row in all_rows:
            code = str(row.get('trdCode') or row.get('fundCode') or '').strip()
            if code:
                if code in seen_codes:
                    continue
                seen_codes.add(code)
            deduped.append(row)

        summary['fetch_all'] = True
        summary['fetched_pages'] = total_pages
        summary['totalNum'] = total_num
        summary['deduped_rows'] = len(deduped)
        combined_payload = {'data': {**summary, 'data': deduped}}
        return _package_response(clean_path, verb, combined_payload, unit_note=unit_note)

    req_size = int(body.get('pageSize', page_size))
    capped_size = max(1, min(100, req_size))
    body['page'] = max(1, int(body.get('page', page_num)))
    body['pageSize'] = capped_size
    res = await invoke(
        'POST',
        '/skill/v3/search/etf-advanced',
        body=body,
        unit_note=unit_note,
    )
    if req_size > 100:
        res['page_size_capped_note'] = f'请求 page_size={req_size} 已按上游上限截断为 100，请通过 page_num 翻页或传 fetch_all=True 自动并发拉全量'
    return res


async def query_etf_detail(fund_codes: list[str]) -> dict[str, Any]:
    if not fund_codes:
        raise ValueError('fund_codes 不能为空')
    if len(fund_codes) > 20:
        raise ValueError('单次最多查询 20 只 ETF 详情')
    codes = [_norm_code(c) for c in fund_codes]
    res = await invoke(
        'GET',
        '/skill/v3/etf/detail',
        query={'fundCodes': codes},
        unit_note='批量 ETF 深度档案（注意：fundScale、netInflow 等金额单位为【万元】）',
    )
    res['fund_codes'] = codes
    return res


async def query_etf_holdings(fund_codes: list[str]) -> dict[str, Any]:
    if not fund_codes:
        raise ValueError('fund_codes 不能为空')
    if len(fund_codes) > 10:
        raise ValueError('单次最多查询 10 只 ETF 重仓股')
    codes = [_norm_code(c) for c in fund_codes]
    res = await invoke(
        'POST',
        '/skill/v3/etf/holdings',
        body={'fundCodes': codes},
        unit_note='批量 ETF 前十大重仓股',
    )
    res['fund_codes'] = codes
    return res


async def query_index_valuation(
    index_codes: list[str],
    history: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    if not index_codes:
        raise ValueError('index_codes 不能为空')
    codes = [_norm_code(c) for c in index_codes]
    if history:
        query: dict[str, Any] = {'indexCodes': codes}
        if start_date:
            query['startDate'] = start_date
        if end_date:
            query['endDate'] = end_date
        return await invoke(
            'GET',
            '/skill/v3/index/valuation/history',
            query=query,
            unit_note='指数历史估值序列（PE/PB 及历史分位）',
        )
    return await invoke(
        'GET',
        '/skill/v3/index/valuation',
        query={'indexCodes': codes},
        unit_note='指数最新估值（PE/PB 及历史分位）',
    )


async def probe() -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        res = await query_etf_detail(['510300'])
        return {
            'provider': 'efund',
            'ok': res.get('status') == 'ok',
            'latency_ms': int((time.monotonic() - t0) * 1000),
            'message': f"易方达 Index-Hub v3 连通正常（510300 返回 {res.get('row_count', 0)} 条）",
        }
    except Exception as exc:
        return {
            'provider': 'efund',
            'ok': False,
            'latency_ms': int((time.monotonic() - t0) * 1000),
            'error': config.redact(str(exc)),
        }


def catalog() -> dict[str, Any]:
    return {
        'provider': 'efund',
        'label': '易方达 Index-Hub v3',
        'base_url': BASE_URL,
        'count': len(EFUND_API_CATALOG),
        'apis': [
            {'method': method, 'path': path, 'domain': domain, 'description': desc}
            for path, (method, domain, desc) in EFUND_API_CATALOG.items()
        ],
    }
