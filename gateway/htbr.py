"""华泰柏瑞 ETF Skill (`htbr-etf-skill`, 聚源底层) 客户端与高频 ETF/基金业务封装。

协议要点（实测验证）：
- Base URL: https://esa.huatai-pb.com/api/v1
- 认证: POST /auth/token -> data.accessToken (expiresIn=86400s), 剩余 <=120s 自动续期
- 调用: POST /business/{api_id}:invoke (Bearer Token)
- 限流: 官方建议调用间隔 >= 3s 避免 429 RATE_LIMITED
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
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

BASE_URL = 'https://esa.huatai-pb.com/api/v1'
SKILL_ID = 'htbr-etf-skill'
TOKEN_REFRESH_MARGIN_SECONDS = 120
MIN_INTERVAL_SECONDS = 1.2
BACKOFF_INTERVAL_SECONDS = 3.2
DEFAULT_TIMEOUT = 30.0
CONNECT_TIMEOUT = 10.0
_HTTP_TIMEOUT = httpx.Timeout(DEFAULT_TIMEOUT, connect=CONNECT_TIMEOUT)
_TLS_UPSTREAM_HINT = (
    'TCP 可连上官方主机，但 TLS 握手失败或被对端掐断。这是华泰柏瑞 Skill 站点/链路问题，不是请求参数错误；'
    '公开仓库没有可用的替代 API 入口，不能把其他来源的持仓或指数权重冒充 PCF。'
    '若官方更换基址，可设环境变量 HTBR_BASE_URL（不要把密钥写入仓库）。'
)
_CN_TZ = timezone(timedelta(hours=8))
_ORIG_ASYNC_CLIENT = httpx.AsyncClient
_FORCE_DISK_CACHE = False
_CACHEABLE_HISTORY_APIS = {
    'etf-capital-flow', 'etf-capital-report', 'etf-margin', 'etf-pcf-data',
    'fund-daily-quote', 'fund-nav', 'etf-shares-change',
}

# 全部 67 个官方 api_id 及简要说明
HTBR_API_CATALOG: dict[str, tuple[str, str]] = {
    # ETF 专属
    'etf-active-list': ('etf', '主动管理型 ETF 清单（仅含主动管理 ETF，非全市场活跃 ETF；查全市场 ETF 请用 helper_market_symbols(scope="etf")）'),
    'etf-pcf-data': ('etf', '历史多日 ETF PCF 申购赎回原始成份股清单（15列，支持日期区间/现金替代标志筛选）'),
    'etf-pr-components': ('etf', 'ETF 最新一期申购赎回成份股清单（含收盘价、涨跌幅、市值占比、序号）'),
    'etf-pr-list': ('etf', 'ETF 申赎要素卡片（最小申赎单位、预估现金差额、成份股数量）'),
    'etf-capital-flow': ('etf', '单只 ETF 每日分层资金流（需 .OF 后缀与 yyyyMMdd 日期）'),
    'etf-capital-flow-stats': ('etf', '全市场 ETF 资金净流入统计（日/周/月/季/年，最长 1 年）'),
    'etf-capital-report': ('etf', '单只 ETF 资金报表（规模、份额、净申赎、近3/5/20/60日融资净买入）'),
    'etf-margin': ('etf', '单只 ETF 融资融券明细（默认周频，日频须传 indexCycle=1）'),
    'etf-shares-change': ('etf', 'ETF 份额与规模变动明细'),
    'etf-range-quote': ('etf', 'ETF 区间行情统计'),
    'etf-earning-forecast': ('etf', 'ETF 跟踪指数盈利预测'),
    # 基金通用
    'fund-resolve': ('fund', '基金名称/代码/GilCode/内码精确映射'),
    'fund-basic-info': ('fund', '基金基本档案信息'),
    'fund-asset-size': ('fund', '基金资产规模（元）'),
    'fund-daily-quote': ('fund', '基金日线行情'),
    'fund-nav': ('fund', '基金净值明细'),
    'fund-nav-change': ('fund', '基金净值涨跌幅'),
    'fund-nav-trend': ('fund', '基金净值走势'),
    'fund-return-risk': ('fund', '基金多周期收益与风险指标及同类排名（ReturnSum/MaxDD/Sharpe/Calmar/IR/AnnualReturn/AnnualVol）'),
    'fund-drawdown': ('fund', '基金逐日动态回撤序列'),
    'fund-stage-performance': ('fund', '基金阶段业绩表现'),
    'fund-monthly-return': ('fund', '基金月度收益'),
    'fund-quarterly-return': ('fund', '基金季度收益'),
    'fund-yearly-return': ('fund', '基金年度收益'),
    'fund-valuation': ('fund', '基金持仓组合加权市值与估值（PE/PB/股息率）'),
    'fund-industry-dist': ('fund', '基金季报持仓行业分布'),
    'fund-industry-concentration': ('fund', '基金行业集中度'),
    'fund-holding-detail': ('fund', '基金重仓股持仓明细'),
    'fund-dividend-history': ('fund', '基金分红历史'),
    'fund-rate': ('fund', '基金申赎与运作费率'),
    'fund-fin-indicator': ('fund', '基金财务指标'),
    'fund-index-related': ('fund', '基金关联跟踪指数映射'),
    'fund-company-funds': ('fund', '基金公司旗下基金列表'),
    'company-resolve': ('fund', '基金公司名称/编号解析'),
    # 指数
    'index-resolve': ('index', '指数代码/名称精确解析'),
    'index-basic-info': ('index', '指数基本信息'),
    'index-constituents': ('index', '指数成份股与权重'),
    'index-daily-quote': ('index', '指数日线行情'),
    'index-range-quote': ('index', '指数区间行情'),
    'index-multi-period-quote': ('index', '指数多周期涨跌幅'),
    'index-performance-trend': ('index', '指数业绩走势'),
    'index-return-risk': ('index', '指数收益与风险指标'),
    'index-value-analysis': ('index', '指数估值分析（PE/PB 及历史分位）'),
    'index-pe-bands': ('index', '指数 PE 估值带'),
    'index-industry-dist': ('index', '指数行业分布'),
    'index-capital-flow': ('index', '指数资金流向'),
    'index-margin': ('index', '指数融资融券'),
    # 基金经理
    'fund-manager-resolve': ('manager', '基金经理姓名/编号解析'),
    'fund-manager-info': ('manager', '基金经理基本信息'),
    'fund-manager-experience': ('manager', '基金经理履历'),
    'fund-manager-history': ('manager', '基金经理历任基金'),
    'fund-manager-scale': ('manager', '基金经理在管规模'),
    'fund-manager-products-income': ('manager', '基金经理在管产品收益'),
    'fund-manager-risk-return': ('manager', '基金经理风险收益指标'),
    'fund-manager-revenue-statis': ('manager', '基金经理收益统计'),
    'fund-manager-stage-revenue': ('manager', '基金经理阶段收益'),
    'fund-manager-stage-revenue-rank': ('manager', '基金经理阶段收益排名'),
    'fund-manager-fund-position': ('manager', '基金经理大类资产配置'),
    'fund-manager-position-detail': ('manager', '基金经理重仓股明细'),
    'fund-manager-stock-concentration': ('manager', '基金经理持股集中度'),
    'fund-manager-bond-concentration': ('manager', '基金经理持债集中度'),
    'fund-manager-industry-fixed': ('manager', '基金经理行业配置（固定分类）'),
    'fund-manager-industry-regular': ('manager', '基金经理行业配置（申万/中信）'),
    'fund-manager-concept-position': ('manager', '基金经理概念持仓'),
    'fund-manager-tag': ('manager', '基金经理标签'),
    'fund-manager-image': ('manager', '基金经理画像'),
    'fund-manager-viewpoint': ('manager', '基金经理定期报告观点'),
}

_UNIT_LABELS = {
    1: '元',
    2: '千元',
    3: '万元',
    4: '百万元',
    5: '千万元',
    6: '亿元',
    7: '十亿元',
}
_CYCLE_LABELS = {1: '日', 2: '周', 3: '月', 4: '季', 5: '年'}

_token_lock = asyncio.Lock()
_rate_lock = asyncio.Lock()
_token_cache: dict[str, Any] = {'token': None, 'expires_at': 0.0, 'api_key_hash': ''}
_last_call_monotonic: float = 0.0
_backoff_interval: float = 0.0
_ok_streak: int = 0
_inner_code_cache: dict[str, str] = {}
_inner_code_loaded_root: str = ''
_http_clients: dict[int, httpx.AsyncClient] = {}


def _disk_cache_enabled() -> bool:
    return _FORCE_DISK_CACHE or (httpx.AsyncClient is _ORIG_ASYNC_CLIENT)


def _cn_today_iso() -> str:
    return datetime.now(_CN_TZ).date().isoformat()


def _inner_code_disk_path():
    return config.ROOT / 'local/cache/htbr_inner_codes.json'


def _load_inner_codes_from_disk() -> None:
    global _inner_code_loaded_root
    if not _disk_cache_enabled():
        return
    root_key = str(config.ROOT)
    if _inner_code_loaded_root == root_key:
        return
    _inner_code_loaded_root = root_key
    path = _inner_code_disk_path()
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and k and v:
                    _inner_code_cache.setdefault(k, v)
    except (ValueError, OSError):
        pass


def _persist_inner_code(code6: str, inner: str) -> None:
    if not _disk_cache_enabled():
        return
    path = _inner_code_disk_path()
    with config.LOCK:
        existing: dict[str, str] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    existing = {str(k): str(v) for k, v in loaded.items() if k and v}
            except (ValueError, OSError):
                existing = {}
        existing[code6] = inner
        try:
            config.write_json(path, existing)
        except OSError:
            pass


def _history_cache_path(api_id: str, params: dict[str, Any]):
    if not _disk_cache_enabled() or api_id not in _CACHEABLE_HISTORY_APIS:
        return None
    raw_end = params.get('endDate') or params.get('tradeDate')
    if not raw_end:
        return None
    try:
        end_iso = _norm_date_dash(str(raw_end))
    except ValueError:
        return None
    if not end_iso or end_iso >= _cn_today_iso():
        return None
    sig = json.dumps({'api_id': api_id, 'params': params}, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(sig.encode('utf-8')).hexdigest()[:16]
    return config.ROOT / 'local/cache/htbr_history' / f'{api_id}_{digest}.json'


def _configured_base_url() -> str:
    for src in (os.environ.get('HTBR_BASE_URL'), config.secrets().get('HTBR_BASE_URL')):
        raw = str(src or '').strip().rstrip('/')
        if raw:
            return raw
    return BASE_URL


async def _post_json(url: str, *, headers: dict[str, str] | None = None, json_body: dict[str, Any]) -> httpx.Response:
    if httpx.AsyncClient is not _ORIG_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            return await client.post(url, headers=headers, json=json_body)
    loop_id = id(asyncio.get_running_loop())
    client = _http_clients.get(loop_id)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=6, keepalive_expiry=120.0),
        )
        _http_clients[loop_id] = client
    return await client.post(url, headers=headers, json=json_body)


async def close_http_clients() -> None:
    clients = list(_http_clients.values())
    _http_clients.clear()
    for c in clients:
        try:
            await c.aclose()
        except Exception:
            pass


def _api_key() -> str:
    key = config.secrets().get('HTBR_API_KEY', '').strip()
    if not key or '填写' in key:
        raise ValueError('未配置华泰柏瑞 HTBR_API_KEY，请在 .env 或数据源配置中填写')
    return key


def _exc_text(exc: BaseException) -> str:
    parts = []
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        msg = str(cur).strip()
        parts.append(f'{type(cur).__name__}: {msg}' if msg else type(cur).__name__)
        cur = cur.__cause__ or cur.__context__
    return ' <- '.join(parts) if parts else type(exc).__name__


def _is_tls_or_connect_failure(exc: BaseException) -> bool:
    blob = _exc_text(exc).lower()
    keys = (
        'connecterror', 'connecttimeout', 'connecttimeout', 'connect error',
        'ssl', 'tls', 'eof', 'handshake', 'unexpected_eof', 'connection reset',
        'timed out', 'timeout', 'name or service not known', 'getaddrinfo',
    )
    return any(key in blob for key in keys) or isinstance(
        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.TimeoutException))


def _safe_params(params: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (params or {}).items() if k.lower() not in {'apikey', 'api_key', 'token', 'access_token', 'authorization'}}


def _htbr_diag(api_id: str, params: dict[str, Any] | None, detail: str, *, http_status: int | None = None, body: str | None = None) -> str:
    bits = [f'来源=htbr', f'接口={api_id or "-"}']
    if http_status is not None:
        bits.append(f'HTTP={http_status}')
    shown = _safe_params(params)
    if shown:
        bits.append(f'参数={json.dumps(shown, ensure_ascii=False, default=str)[:240]}')
    bits.append(detail.strip() or '空错误')
    if body:
        bits.append(f'响应体={(body or "")[:240] or "(empty body)"}')
    return config.redact('；'.join(bits))


def _error_payload(api_id: str, params: dict[str, Any] | None, detail: str, **extra: Any) -> dict[str, Any]:
    out = {
        'provider': 'htbr',
        'api_id': api_id,
        'status': 'error',
        'complete': False,
        'error': _htbr_diag(api_id, params, detail, http_status=extra.get('http_status'), body=extra.get('body')),
        'params': _safe_params(params),
    }
    if extra.get('http_status') is not None:
        out['http_status'] = extra['http_status']
    if extra.get('fixable') is not None:
        out['code_fixable'] = bool(extra['fixable'])
    return config.redact(out)


def _norm_code6(symbol: str) -> str:
    raw = str(symbol or '').strip().upper()
    m = re.match(r'^(\d{6})(?:\.(?:SH|SZ|OF|BJ))?$', raw)
    if not m:
        raise ValueError(f'无效基金/ETF 代码：{symbol}（应为 6 位代码如 510300 或 510300.SH）')
    return m.group(1)


def _norm_date_dash(value: str | None) -> str | None:
    if not value:
        return None
    s = str(value).strip()
    if re.fullmatch(r'\d{8}', s):
        return f'{s[:4]}-{s[4:6]}-{s[6:8]}'
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
        return s
    raise ValueError(f'日期格式应为 YYYY-MM-DD：{value}')


def _norm_date_compact(value: str | None) -> str | None:
    d = _norm_date_dash(value)
    return d.replace('-', '') if d else None


async def _respect_rate_limit() -> None:
    global _last_call_monotonic
    if MIN_INTERVAL_SECONDS <= 0:
        return
    interval = max(float(MIN_INTERVAL_SECONDS), float(_backoff_interval))
    async with _rate_lock:
        now = time.monotonic()
        wait = interval - (now - _last_call_monotonic)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call_monotonic = time.monotonic()


def _note_rate_limited() -> None:
    global _backoff_interval, _ok_streak
    _backoff_interval = max(float(BACKOFF_INTERVAL_SECONDS), float(MIN_INTERVAL_SECONDS))
    _ok_streak = 0


def _note_call_ok() -> None:
    global _backoff_interval, _ok_streak
    _ok_streak += 1
    if _backoff_interval > 0 and _ok_streak >= 5:
        _backoff_interval = _backoff_interval * 0.6 if _backoff_interval > MIN_INTERVAL_SECONDS * 1.15 else 0.0
        _ok_streak = 0


async def _get_access_token(force_refresh: bool = False) -> str:
    key = _api_key()
    key_tag = f'{len(key)}:{key[-4:]}'
    async with _token_lock:
        now = time.time()
        if (
            not force_refresh
            and _token_cache['token']
            and _token_cache['api_key_hash'] == key_tag
            and _token_cache['expires_at'] - now > TOKEN_REFRESH_MARGIN_SECONDS
        ):
            return str(_token_cache['token'])

        payload = {
            'apiKey': key,
            'skillId': SKILL_ID,
            'nonce': uuid.uuid4().hex,
            'timestamp': int(now),
        }
        resp = await _post_json(f'{_configured_base_url()}/auth/token', json_body=payload)
        if resp.status_code != 200:
            raise RuntimeError(config.redact(
                f'华泰柏瑞鉴权失败 HTTP {resp.status_code}: {resp.text[:240] or "(empty body)"}'
            ))
        body = resp.json()
        data = body.get('data') if isinstance(body, dict) else None
        token = data.get('accessToken') if isinstance(data, dict) else None
        if not token:
            raise RuntimeError(config.redact(
                f'华泰柏瑞鉴权未返回 accessToken: {(str(body)[:240] if body else "(empty body)")}'
            ))
        expires_in = int(data.get('expiresIn') or 86400)
        _token_cache['token'] = token
        _token_cache['expires_at'] = time.time() + expires_in
        _token_cache['api_key_hash'] = key_tag
        return str(token)


def _extract_rows(data: Any) -> list[dict] | None:
    if isinstance(data, list) and (not data or isinstance(data[0], dict)):
        return data
    if isinstance(data, dict):
        for k in ('records', 'list', 'items', 'rows', 'data', 'candidates'):
            v = data.get(k)
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                return v
    return None


def _stock_ts_code(code: Any) -> tuple[str, str]:
    """Normalize a 6-digit A-share constituent code preserving leading zeros + infer exchange suffix."""
    raw = str(code or '').strip().upper()
    if re.fullmatch(r'\d{1,6}', raw):
        c6 = raw.zfill(6)
    elif re.fullmatch(r'\d{6}\.(?:SH|SZ|BJ)', raw):
        return raw[:6], raw
    else:
        return raw, raw
    if c6.startswith(('6', '9')):
        return c6, f'{c6}.SH'
    if c6.startswith(('0', '2', '3')):
        return c6, f'{c6}.SZ'
    if c6.startswith(('4', '8', '92')):
        return c6, f'{c6}.BJ'
    return c6, c6


def _normalize_pcf_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add unified stock_code (6-digit zero-padded), ts_code, and stock_name across latest/history PCF modes."""
    out = []
    for r in rows:
        item = dict(r)
        raw_code = item.get('constituentSecuCode') if 'constituentSecuCode' in item else item.get('secuCode')
        raw_name = item.get('constituentSecuAbbr') if 'constituentSecuAbbr' in item else item.get('secuAbbr')
        c6, ts_code = _stock_ts_code(raw_code)
        if 'constituentSecuCode' in item:
            item['constituentSecuCode'] = c6
        if 'secuCode' in item:
            item['secuCode'] = c6
        normalized = {'ts_code': ts_code, 'stock_code': c6, 'stock_name': raw_name}
        normalized.update(item)
        out.append(normalized)
    return out


def _package_response(
    api_id: str,
    raw_body: dict[str, Any],
    *,
    meta: dict[str, Any] | None = None,
    unit_note: str | None = None,
) -> dict[str, Any]:
    data = raw_body.get('data')
    rows = _extract_rows(data)
    if rows is not None and api_id in ('etf-pcf-data', 'etf-pr-components'):
        rows = _normalize_pcf_rows(rows)
    out: dict[str, Any] = {
        'provider': 'htbr',
        'api_id': api_id,
        'data_source': raw_body.get('dataSource') or (data.get('dataSource') if isinstance(data, dict) else None),
        'status': 'ok',
    }
    if unit_note:
        out['unit_note'] = unit_note
    if meta:
        out['meta'] = meta

    if rows is not None:
        total = len(rows)
        out['row_count'] = total
        if isinstance(data, dict):
            extra = {k: v for k, v in data.items() if k not in ('records', 'list', 'items', 'rows', 'data')}
            if extra:
                out['summary'] = extra
        raw_bytes = len(json.dumps(rows, ensure_ascii=False, default=str).encode('utf-8')) if rows else 0
        if total > PREVIEW_ROW_LIMIT or raw_bytes > MAX_MCP_PREVIEW_BYTES:
            rid = uuid.uuid4().hex
            csv_path, desc = write_csv_and_describe(rows, config.ROOT / 'local/results' / f'{rid}.csv')
            trimmed_rows, shown_cols, total_cols = preview_rows_within_budget(
                rows,
                max_rows=min(PREVIEW_ROW_LIMIT, 20),
                max_cols=max(PREVIEW_COL_LIMIT, 15),
                max_bytes=12000,
            )
            out['data'] = trimmed_rows
            out['truncated'] = True
            out['csv_path'] = csv_path
            out['preview_row_count'] = len(trimmed_rows)
            out['full_row_count'] = total
            out['describe'] = desc
            out['notice'] = preview_notice(
                len(trimmed_rows), total, csv_path,
                shown_cols=shown_cols if shown_cols < total_cols else None,
                total_cols=total_cols if shown_cols < total_cols else None,
            )
            out = prioritize_keys(out, [
                'provider', 'api_id', 'status', 'csv_path', 'notice', 'truncated',
                'full_row_count', 'preview_row_count', 'unit_note', 'summary', 'describe',
            ])
        else:
            out['data'] = rows
            out['truncated'] = False
            out['describe'] = describe_rows(rows)
    else:
        out['data'] = data
    return config.redact(out)


_INNER_CODE_SINGLE_APIS = {
    'fund-valuation', 'etf-capital-report', 'etf-margin', 'fund-drawdown',
    'fund-asset-size', 'fund-basic-info', 'fund-nav', 'fund-nav-trend',
    'fund-rate', 'fund-dividend-history',
    'fund-stage-performance', 'fund-monthly-return', 'fund-quarterly-return',
    'fund-yearly-return',
}
_INNER_CODE_LIST_APIS = {
    'etf-pr-components', 'etf-pr-list', 'fund-holding-detail', 'fund-industry-dist', 'fund-industry-concentration',
}


async def invoke(api_id: str, params: dict[str, Any] | None = None, *, unit_note: str | None = None) -> dict[str, Any]:
    api_id = str(api_id or '').strip()
    if api_id not in HTBR_API_CATALOG:
        raise ValueError(f'不支持的华泰柏瑞接口：{api_id}（可先调用 fund_skill_invoke(provider="htbr", action="catalog") 查看全部 67 个接口）')
    body_params = {k: v for k, v in (params or {}).items() if v is not None}

    # Auto-resolve 6-digit fund/ETF symbols to innerCode / fundObject for escape-hatch calls
    if api_id in _INNER_CODE_SINGLE_APIS and 'innerCode' not in body_params:
        for alias in ('symbol', 'fundCode', 'secuCode', 'code'):
            if alias in body_params:
                raw_sym = body_params.pop(alias)
                body_params['innerCode'] = await resolve_inner_code(str(raw_sym))
                break
    elif api_id in _INNER_CODE_LIST_APIS and 'fundObject' not in body_params:
        for alias in ('symbols', 'symbol', 'fundCodes', 'fundCode', 'secuCodes', 'secuCode'):
            if alias in body_params:
                raw_val = body_params.pop(alias)
                items = raw_val if isinstance(raw_val, list) else [raw_val]
                body_params['fundObject'] = [await resolve_inner_code(str(x)) for x in items]
                break

    cache_path = _history_cache_path(api_id, body_params)
    if cache_path is not None and cache_path.exists():
        try:
            cached_parsed = json.loads(cache_path.read_text())
            if isinstance(cached_parsed, dict):
                out = _package_response(api_id, cached_parsed, unit_note=unit_note)
                out['cache_hit'] = True
                return out
        except Exception:
            pass

    async def _do_call(force_refresh: bool = False) -> httpx.Response:
        token = await _get_access_token(force_refresh=force_refresh)
        await _respect_rate_limit()
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        }
        return await _post_json(f'{_configured_base_url()}/business/{api_id}:invoke', headers=headers, json_body=body_params)

    try:
        resp = await _do_call(force_refresh=False)
        if resp.status_code == 401:
            resp = await _do_call(force_refresh=True)
        elif resp.status_code == 429:
            _note_rate_limited()
            resp = await _do_call(force_refresh=False)
    except Exception as exc:
        detail = f'{type(exc).__name__}: {_exc_text(exc)}'
        if _is_tls_or_connect_failure(exc):
            detail = f'{detail}。{_TLS_UPSTREAM_HINT}'
        return _error_payload(api_id, body_params, detail, fixable=False)

    if resp.status_code == 429:
        _note_rate_limited()
    if resp.status_code != 200:
        return _error_payload(
            api_id, body_params,
            f'调用失败 HTTP {resp.status_code}',
            http_status=resp.status_code, body=resp.text[:300] or '(empty body)',
        )

    try:
        parsed = resp.json()
    except Exception as exc:
        return _error_payload(
            api_id, body_params,
            f'响应不是 JSON（{type(exc).__name__}: {_exc_text(exc)}）',
            http_status=resp.status_code, body=resp.text[:300] or '(empty body)',
        )

    if isinstance(parsed, dict) and parsed.get('success') is False:
        code = parsed.get('code') or parsed.get('errorCode') or ''
        msg = parsed.get('message') or parsed.get('errorMessage') or str(parsed)[:200]
        if 'RATE_LIMIT' in str(code).upper() or '频繁' in str(msg):
            _note_rate_limited()
            try:
                retry_resp = await _do_call(force_refresh=False)
                if retry_resp.status_code == 200:
                    retry_parsed = retry_resp.json()
                    if not (isinstance(retry_parsed, dict) and retry_parsed.get('success') is False):
                        parsed = retry_parsed
                        code = ''
            except Exception:
                pass
        if isinstance(parsed, dict) and parsed.get('success') is False:
            if str(code).upper() == 'NO_DATA':
                _note_call_ok()
                return {
                    'provider': 'htbr',
                    'api_id': api_id,
                    'status': 'empty',
                    'row_count': 0,
                    'data': [],
                    'message': msg or 'NO_DATA',
                }
            return _error_payload(api_id, body_params, f'返回错误 ({code or "unknown"}): {msg or "空消息"}')

    _note_call_ok()
    packaged_input = parsed if isinstance(parsed, dict) else {'data': parsed}
    try:
        packaged = _package_response(api_id, packaged_input, unit_note=unit_note)
    except Exception as exc:
        return _error_payload(api_id, body_params, f'解析响应失败 {type(exc).__name__}: {_exc_text(exc)}')
    if cache_path is not None and packaged.get('status') == 'ok' and (packaged.get('row_count') or 0) > 0:
        try:
            config.write_json(cache_path, packaged_input)
        except OSError:
            pass
    return packaged


async def resolve_inner_code(symbol: str) -> str:
    code6 = _norm_code6(symbol)
    if code6 in _inner_code_cache:
        return _inner_code_cache[code6]
    _load_inner_codes_from_disk()
    if code6 in _inner_code_cache:
        return _inner_code_cache[code6]
    res = await invoke('fund-resolve', {'secuCode': code6})
    if res.get('status') == 'error':
        raise RuntimeError(res.get('error') or f'华泰柏瑞 fund-resolve 失败（{code6}）')
    rows = res.get('data') if isinstance(res.get('data'), list) else []
    if not rows:
        raise ValueError(f'华泰柏瑞 fund-resolve 未找到代码 {code6} 对应的基金内码（status={res.get("status")}）')
    # 优先精确匹配 secuCode == code6 的候选
    chosen = next((r for r in rows if str(r.get('secuCode') or '').strip() == code6), rows[0])
    inner = str(chosen.get('innerCode') or '').strip()
    if not inner:
        raise ValueError(f'华泰柏瑞 fund-resolve 返回中缺少 innerCode: {chosen}')
    _inner_code_cache[code6] = inner
    _persist_inner_code(code6, inner)
    return inner


async def query_etf_pcf(
    symbol: str,
    start_date: str | None = None,
    end_date: str | None = None,
    mode: str = 'latest',
    secu_code: str | list[str] | None = None,
    cash_substitute_sign: int | list[int] | None = None,
) -> dict[str, Any]:
    try:
        code6 = _norm_code6(symbol)
        use_history = mode == 'history' or any(x is not None for x in (start_date, end_date, secu_code, cash_substitute_sign))
        if not use_history:
            inner = await resolve_inner_code(code6)
            res = await invoke(
                'etf-pr-components',
                {'fundObject': [inner]},
                unit_note='最新一期申赎清单（含收盘价、涨跌幅、市值占比、序号；已统一补充 ts_code/stock_code/stock_name。注意：本模式 applyCashPremiumRate 为百分数如 73.0 表示 73%；stockAmount=0 且必须现金替代通常为抽样零配）',
            )
            res['symbol'] = code6
            res['inner_code'] = inner
            res['mode'] = 'latest'
            if res.get('status') == 'error':
                res['complete'] = False
            return res

        params: dict[str, Any] = {'fundCode': code6}
        if start_date:
            params['beginDate'] = _norm_date_dash(start_date)
        if end_date:
            params['endDate'] = _norm_date_dash(end_date)
        if secu_code is not None:
            if isinstance(secu_code, list):
                params['secuCode'] = [_stock_ts_code(c)[0] for c in secu_code]
            else:
                params['secuCode'] = _stock_ts_code(secu_code)[0]
        if cash_substitute_sign is not None:
            params['cashSubstituteSign'] = cash_substitute_sign
        res = await invoke(
            'etf-pcf-data',
            params,
            unit_note='历史多日原始 PCF 清单（已统一补充 ts_code/stock_code/stock_name；cashSubstituteSign: 1=允许,2=必须,3=禁止,4=退补；注意：本模式 applyCashPremiumRate 为小数如 0.73 表示 73%，与 latest 模式的百分数不同；stockAmount=0 且必须现金替代通常为抽样零配）',
        )
        res['symbol'] = code6
        res['mode'] = 'history'
        if res.get('status') == 'error':
            res['complete'] = False
        return res
    except Exception as exc:
        api = 'etf-pcf-data' if mode == 'history' or any(x is not None for x in (start_date, end_date, secu_code, cash_substitute_sign)) else 'fund-resolve'
        msg = str(exc).strip()
        if msg.startswith('来源=htbr'):
            return {
                'provider': 'htbr',
                'api_id': api,
                'status': 'error',
                'complete': False,
                'error': config.redact(msg),
                'symbol': str(symbol or ''),
                'mode': mode,
                'code_fixable': False,
            }
        detail = f'{type(exc).__name__}: {_exc_text(exc)}'
        if _is_tls_or_connect_failure(exc):
            detail = f'{detail}。{_TLS_UPSTREAM_HINT}'
        out = _error_payload(api, {'symbol': symbol, 'mode': mode}, detail, fixable=False)
        out['symbol'] = str(symbol or '')
        out['mode'] = mode
        return out


async def query_etf_capital_flow(
    symbol: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    index_cycle: int = 1,
    unit: int = 3,
    report: bool = False,
) -> dict[str, Any]:
    if unit not in _UNIT_LABELS:
        raise ValueError('unit 取值须为 1~7（1=元, 2=千, 3=万, 4=百万, 5=千万, 6=亿, 7=十亿）')
    if index_cycle not in _CYCLE_LABELS:
        raise ValueError('index_cycle 取值须为 1~5（1=日, 2=周, 3=月, 4=季, 5=年）')

    if not symbol:
        params: dict[str, Any] = {'indexCycle': index_cycle, 'unit': unit}
        if start_date:
            params['beginDate'] = _norm_date_dash(start_date)
        if end_date:
            params['endDate'] = _norm_date_dash(end_date)
        return await invoke(
            'etf-capital-flow-stats',
            params,
            unit_note=f'全市场 ETF 资金净流入统计（周期={_CYCLE_LABELS[index_cycle]}，金额单位={_UNIT_LABELS[unit]}）',
        )

    code6 = _norm_code6(symbol)
    try:
        if report:
            inner = await resolve_inner_code(code6)
            params = {'innerCode': inner, 'unit': unit}
            if start_date:
                params['beginDate'] = _norm_date_dash(start_date)
            if end_date:
                params['endDate'] = _norm_date_dash(end_date)
            res = await invoke(
                'etf-capital-report',
                params,
                unit_note=f'单只 ETF 资金报表（规模/份额/净申赎/融资净买入单位={_UNIT_LABELS[unit]}；注意：盘后当日 T 行的净申赎份额为 0、净值为空属交易所 T+1 结算占位，最新实际申赎以 T-1 交易日为准）',
            )
            res['symbol'] = code6
            res['inner_code'] = inner
            return res

        # etf-capital-flow 要求 .OF 后缀与 yyyyMMdd 必填日期
        end_d = _norm_date_compact(end_date) or datetime.now().strftime('%Y%m%d')
        start_d = _norm_date_compact(start_date) or (datetime.strptime(end_d, '%Y%m%d') - timedelta(days=30)).strftime('%Y%m%d')
        res = await invoke(
            'etf-capital-flow',
            {'fundCode': f'{code6}.OF', 'beginDate': start_d, 'endDate': end_d},
            unit_note='单只 ETF 每日分层资金流（自动转换为 .OF 后缀与 yyyyMMdd）',
        )
        res['symbol'] = code6
        return res
    except Exception as exc:
        api = 'etf-capital-report' if report else 'etf-capital-flow'
        return _error_payload(api, {'symbol': symbol, 'start_date': start_date, 'end_date': end_date},
                              f'{type(exc).__name__}: {_exc_text(exc)}')


async def query_etf_margin(
    symbol: str,
    start_date: str | None = None,
    end_date: str | None = None,
    index_cycle: int = 1,
    unit: int = 3,
) -> dict[str, Any]:
    if unit not in _UNIT_LABELS:
        raise ValueError('unit 取值须为 1~7')
    if index_cycle not in _CYCLE_LABELS:
        raise ValueError('index_cycle 取值须为 1~5（1=日, 2=周, 3=月, 4=季, 5=年）')
    code6 = _norm_code6(symbol)
    inner = await resolve_inner_code(code6)
    params: dict[str, Any] = {'innerCode': inner, 'indexCycle': index_cycle, 'unit': unit}
    if start_date:
        params['beginDate'] = _norm_date_dash(start_date)
    if end_date:
        params['endDate'] = _norm_date_dash(end_date)
    res = await invoke(
        'etf-margin',
        params,
        unit_note=f'单只 ETF 融资融券明细（周期={_CYCLE_LABELS[index_cycle]}，金额/数量单位={_UNIT_LABELS[unit]}）',
    )
    res['symbol'] = code6
    res['inner_code'] = inner
    return res


async def query_fund_return_risk(
    symbols: list[str],
    indices: list[str] | None = None,
    index_cycle: list[int] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    if not symbols:
        raise ValueError('symbols 不能为空')
    codes = [_norm_code6(s) for s in symbols]
    params: dict[str, Any] = {'secuCodes': codes}
    if indices:
        params['indices'] = list(indices)
    if index_cycle:
        params['indexCycle'] = [int(c) for c in index_cycle]
    if start_date:
        params['beginDate'] = _norm_date_dash(start_date)
    if end_date:
        params['endDate'] = _norm_date_dash(end_date)
    res = await invoke(
        'fund-return-risk',
        params,
        unit_note='基金/ETF 多周期收益与风险指标及同类排名（ReturnSum/MaxDD/Sharpe/Calmar/IR/AnnualReturn/AnnualVol）。注意：Sharpe 与 Info 为日度未年化值（年化约 ×√252，不同于盈米年化夏普）；indexCycle=998（今年以来）不满一年时 AnnualReturn 为空，请取 ReturnSum 自行年化；单批建议 ≤50 只且勿高并发（存在 3s 频控）。',
    )
    res['symbols'] = codes
    return res


async def query_fund_valuation(
    symbol: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    code6 = _norm_code6(symbol)
    inner = await resolve_inner_code(code6)
    params: dict[str, Any] = {'innerCode': inner}
    if start_date:
        params['beginDate'] = _norm_date_dash(start_date)
    if end_date:
        params['endDate'] = _norm_date_dash(end_date)
    res = await invoke(
        'fund-valuation',
        params,
        unit_note='基金持仓组合加权市值（亿元）与 PE/PB/股息率',
    )
    res['symbol'] = code6
    res['inner_code'] = inner
    return res


async def probe() -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        token = await _get_access_token(force_refresh=True)
        return {
            'provider': 'htbr',
            'ok': bool(token),
            'latency_ms': int((time.monotonic() - t0) * 1000),
            'message': '华泰柏瑞鉴权成功（accessToken 已获取）',
        }
    except Exception as exc:
        return {
            'provider': 'htbr',
            'ok': False,
            'latency_ms': int((time.monotonic() - t0) * 1000),
            'error': config.redact(str(exc)),
        }


def catalog() -> dict[str, Any]:
    return {
        'provider': 'htbr',
        'label': '华泰柏瑞 ETF Skill',
        'base_url': _configured_base_url(),
        'count': len(HTBR_API_CATALOG),
        'apis': [
            {'api_id': k, 'domain': domain, 'description': desc}
            for k, (domain, desc) in HTBR_API_CATALOG.items()
        ],
    }
