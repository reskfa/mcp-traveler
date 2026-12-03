"""盈米基金 MCP Server (`YM-Stargate`, https://stargate.yingmi.com/mcp/v2) 客户端与高频投研/投顾封装。

协议要点（实测验证）：
- Base URL: https://stargate.yingmi.com/mcp/v2
- 认证: x-api-key: <YINGMI_API_KEY>
- 传输: 无状态 MCP Streamable HTTP (JSON-RPC 2.0, 支持 application/json 与 text/event-stream)
- 工具数: 71 个（基金诊断、Brinson/Campisi 归因、市场温度计、组合诊断/回测/相关性/蒙特卡洛、投顾策略、财经资讯与基金经理观点等）
"""
from __future__ import annotations

import json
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

BASE_URL = 'https://stargate.yingmi.com/mcp/v2'
DEFAULT_TIMEOUT = 35.0
TOOLS_CACHE_TTL_SECONDS = 1800

_tools_cache: dict[str, Any] = {'fetched_at': 0.0, 'tools': []}

# 核心高频工具静态索引（离线或快速目录查看兜底；在线时以 tools/list 实时结果为准）
YINGMI_HIGHLIGHT_TOOLS: dict[str, tuple[str, str]] = {
    'GetLatestQuotations': ('market', '市场温度计与当日各主要指数估值水温/评级'),
    'GetFundDiagnosis': ('fund', '基金一站式诊断（风险评价、估值、盈利概率、行业分布、资产配置）'),
    'getFundBrinsonIndicator': ('fund', '股票型基金 Brinson 收益归因（行业配置收益、选股收益、总超额）'),
    'getFundCampisiIndicator': ('fund', '债券型基金 Campisi 收益归因（收入/国债/利差/券种选择效应）'),
    'getBondIndicator': ('fund', '债券基金敏感性久期、杠杆水平、债券持仓集中度'),
    'fund-recovery-ability': ('fund', '基金近三年回撤修复能力与恢复天数排名'),
    'BatchGetFundsDetail': ('fund', '批量基金完整档案（净值/规模/经理/业绩/持仓/交易限制）'),
    'SearchFunds': ('fund', '多维条件搜索基金（名称/代码/交易状态/分类/收益/费率排序）'),
    'DiagnoseFundPortfolio': ('portfolio', '基金组合全面诊断（资产配置、相关性、历史回测与三维评分）'),
    'GetFundsCorrelation': ('portfolio', '多只基金相关性矩阵与风险分散度评分'),
    'GetFundsBackTest': ('portfolio', '基金组合历史回测（年化收益、最大回撤、波动率、夏普）'),
    'MonteCarloSimulate': ('portfolio', '资产配置权重蒙特卡洛未来收益概率模拟'),
    'AnalyzePortfolioRisk': ('portfolio', '基金组合风险评分、R方、残差方差评估'),
    'GetAssetAllocationPlan': ('portfolio', '按预期收益/回撤/期限生成盈米资产配置方案'),
    'StrategySearchByKeyword': ('strategy', '关键词搜索盈米/且慢上架投顾组合策略'),
    'GetStrategyDetails': ('strategy', '投顾组合策略详情（管理人、业绩、风险指标、资产配置）'),
    'BatchGetStrategiesComposition': ('strategy', '批量获取投顾策略当前持仓明细'),
    'GetStrategyAdjustments': ('strategy', '投顾策略历史调仓记录与权重变动'),
    'GetFundRelatedStrategies': ('strategy', '按基金反查重仓该基金的投顾组合策略'),
    'SearchFinancialNews': ('research', '财经资讯关键词与时间区间搜索'),
    'SearchManagerViewpoint': ('research', '基金经理行业观点与市场分析搜索'),
    'searchRealtimeAiAnalysis': ('research', '实时财经资讯 AI 解读'),
    'SearchHotTopic': ('research', '市场热点话题榜单'),
    'searchInvestAdvisorContent': ('research', '投顾专栏/观点/策略社区内容搜索'),
}


def _api_key() -> str:
    key = config.secrets().get('YINGMI_API_KEY', '').strip()
    if not key or '填写' in key:
        raise ValueError('未配置盈米 YINGMI_API_KEY，请在 .env 或数据源配置中填写')
    return key


def _headers() -> dict[str, str]:
    return {
        'x-api-key': _api_key(),
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream',
    }


def _norm_fund_code(code: str) -> str:
    raw = str(code or '').strip().upper()
    m = re.match(r'^(\d{6})(?:\.(?:SH|SZ|OF|BJ))?$', raw)
    if not m:
        raise ValueError(f'无效基金代码：{code}（应为 6 位代码如 510300 或 110011）')
    return m.group(1)


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    ct = resp.headers.get('content-type', '')
    if 'text/event-stream' in ct:
        last_msg: dict[str, Any] | None = None
        for line in resp.text.splitlines():
            if line.startswith('data:'):
                chunk = line[5:].strip()
                if not chunk:
                    continue
                try:
                    parsed = json.loads(chunk)
                    if isinstance(parsed, dict):
                        last_msg = parsed
                except Exception:
                    continue
        if last_msg is not None:
            return last_msg
        raise RuntimeError(config.redact(f'盈米 MCP SSE 响应无法解析：{resp.text[:240]}'))
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(config.redact(f'盈米 MCP 非 JSON 响应：{resp.text[:240]}')) from exc
    if not isinstance(data, dict):
        return {'result': data}
    return data


async def _rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        'jsonrpc': '2.0',
        'id': uuid.uuid4().hex[:12],
        'method': method,
        'params': params or {},
    }
    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
        resp = await client.post(BASE_URL, headers=_headers(), json=payload)
    if resp.status_code != 200:
        raise RuntimeError(config.redact(f'盈米 MCP {method} 失败 HTTP {resp.status_code}: {resp.text[:300]}'))
    msg = _parse_mcp_response(resp)
    if 'error' in msg and msg['error']:
        err = msg['error']
        raise RuntimeError(config.redact(f'盈米 MCP {method} 返回错误：{err}'))
    result = msg.get('result')
    return result if isinstance(result, dict) else {'raw': result}


async def list_tools(force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    if not force_refresh and _tools_cache['tools'] and (now - _tools_cache['fetched_at']) < TOOLS_CACHE_TTL_SECONDS:
        return list(_tools_cache['tools'])
    res = await _rpc('tools/list', {})
    tools = res.get('tools') or []
    slim = [
        {
            'name': t.get('name'),
            'description': (t.get('description') or '').strip(),
            'parameters': list(((t.get('inputSchema') or {}).get('properties') or {}).keys()),
            'required': list((t.get('inputSchema') or {}).get('required') or []),
        }
        for t in tools
        if isinstance(t, dict) and t.get('name')
    ]
    _tools_cache['tools'] = slim
    _tools_cache['fetched_at'] = now
    return list(slim)


def _decode_tool_result(result: dict[str, Any]) -> Any:
    content = result.get('content')
    if isinstance(content, list) and content:
        texts = [item.get('text') for item in content if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str)]
        if texts:
            joined = '\n'.join(texts).strip()
            try:
                return json.loads(joined)
            except Exception:
                return joined
    if 'structuredContent' in result:
        return result['structuredContent']
    return result


def _extract_rows(payload: Any) -> tuple[list[dict] | None, dict[str, Any] | None]:
    if isinstance(payload, list) and (not payload or isinstance(payload[0], dict)):
        return payload, None
    if isinstance(payload, dict):
        for k in ('list', 'items', 'records', 'funds', 'temperatureList', 'strategies', 'newsList', 'data'):
            v = payload.get(k)
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                summary = {sk: sv for sk, sv in payload.items() if sk != k}
                return v, summary or None
    return None, None


async def call_tool(tool_name: str, arguments: dict[str, Any] | None = None, *, note: str | None = None) -> dict[str, Any]:
    name = str(tool_name or '').strip()
    if not name:
        raise ValueError('tool_name 不能为空')
    clean_args = {k: v for k, v in (arguments or {}).items() if v is not None}
    res = await _rpc('tools/call', {'name': name, 'arguments': clean_args})
    if res.get('isError'):
        err_payload = _decode_tool_result(res)
        raise RuntimeError(config.redact(f'盈米工具 {name} 执行错误：{str(err_payload)[:300]}'))

    decoded = _decode_tool_result(res)
    out: dict[str, Any] = {
        'provider': 'yingmi',
        'tool': name,
        'status': 'ok',
    }
    if note:
        out['note'] = note

    rows, summary = _extract_rows(decoded)
    if rows is not None:
        total = len(rows)
        out['row_count'] = total
        if summary:
            out['summary'] = summary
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
                'provider', 'tool', 'status', 'csv_path', 'notice', 'truncated',
                'full_row_count', 'preview_row_count', 'note', 'summary', 'describe',
            ])
        else:
            out['data'] = rows
            out['truncated'] = False
            out['describe'] = describe_rows(rows)
    else:
        out['data'] = decoded
    return config.redact(out)


async def query_market_temperature(date: str | None = None) -> dict[str, Any]:
    args: dict[str, Any] = {}
    if date:
        args['calDate'] = str(date).strip()
    return await call_tool(
        'GetLatestQuotations',
        args,
        note='盈米/且慢全市场温度计与核心指数估值水温评级（L=低估, M=正常, H=高估）',
    )


async def diagnose_fund(
    symbol: str,
    include_attribution: bool = False,
    attribution_type: str = 'brinson',
    time_period: str = 'LAST_YEAR',
) -> dict[str, Any]:
    code = _norm_fund_code(symbol)
    diag = await call_tool(
        'GetFundDiagnosis',
        {'fundCode': code},
        note='盈米基金一站式诊断（风险评价、估值、业绩、盈利概率、行业与资产配置；注意：上游 riskOpp 自动评语偶发模板失真，请以结构化指标数值为准，切勿直接转述评语文案）',
    )
    out: dict[str, Any] = {
        'provider': 'yingmi',
        'fund_code': code,
        'status': 'ok',
        'diagnosis': diag.get('data'),
    }
    if include_attribution:
        attr_tool = 'getFundCampisiIndicator' if str(attribution_type).lower() == 'campisi' else 'getFundBrinsonIndicator'
        attr = await call_tool(attr_tool, {'fundCode': code, 'timePeriod': time_period})
        out['attribution_type'] = 'campisi' if attr_tool == 'getFundCampisiIndicator' else 'brinson'
        out['attribution'] = attr.get('data')
    return config.redact(out)


async def diagnose_portfolio(
    holdings: list[dict[str, Any]],
    include_correlation: bool = False,
) -> dict[str, Any]:
    if not holdings:
        raise ValueError('holdings 不能为空，每项需包含 fundCode（或 symbol）与 amount（持仓金额）')
    fund_list = []
    corr_list = []
    for item in holdings:
        raw_code = item.get('fundCode') or item.get('symbol') or item.get('code')
        if not raw_code:
            raise ValueError(f'持仓项缺少 fundCode/symbol：{item}')
        code = _norm_fund_code(str(raw_code))
        amount = item.get('amount')
        if amount is None:
            raise ValueError(f'持仓项 {code} 缺少 amount（持仓金额）')
        entry: dict[str, Any] = {'fundCode': code, 'amount': float(amount)}
        if item.get('fundName'):
            entry['fundName'] = str(item['fundName'])
        fund_list.append(entry)
        corr_list.append({'fundCode': code})

    diag = await call_tool(
        'DiagnoseFundPortfolio',
        {'fundList': fund_list},
        note='盈米基金组合全面诊断（资产配置穿透、相关性、历史回测与 1-5 分三维评分）',
    )
    out: dict[str, Any] = {
        'provider': 'yingmi',
        'status': 'ok',
        'holdings': fund_list,
        'diagnosis': diag.get('data'),
    }
    if include_correlation and len(corr_list) >= 2:
        corr = await call_tool('GetFundsCorrelation', {'fundList': corr_list})
        out['correlation'] = corr.get('data')
    return config.redact(out)


async def search_research_content(
    keyword: str | None = None,
    kind: str = 'news',
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> dict[str, Any]:
    kind_norm = str(kind or 'news').strip().lower()
    mapping = {
        'news': 'SearchFinancialNews',
        'viewpoint': 'SearchManagerViewpoint',
        'ai_analysis': 'searchRealtimeAiAnalysis',
        'hot_topic': 'SearchHotTopic',
        'advisor': 'searchInvestAdvisorContent',
    }
    if kind_norm not in mapping:
        raise ValueError(f'不支持的内容类型：{kind}（可选 news / viewpoint / ai_analysis / hot_topic / advisor）')
    tool_name = mapping[kind_norm]
    if kind_norm == 'hot_topic':
        args: dict[str, Any] = {}
        if keyword:
            args['keyword'] = keyword
        if start_date:
            args['publishedDate'] = start_date
        return await call_tool(tool_name, args, note='盈米市场热点话题榜')

    args = {
        'page': max(1, int(page)),
        'pageSize': max(1, min(50, int(page_size))),
    }
    if keyword:
        args['keyword'] = keyword
    if start_date:
        args['startDate'] = start_date
    if end_date:
        args['endDate'] = end_date
    return await call_tool(tool_name, args, note=f'盈米投研内容搜索（type={kind_norm}）')


async def probe() -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        tools = await list_tools(force_refresh=True)
        return {
            'provider': 'yingmi',
            'ok': bool(tools),
            'latency_ms': int((time.monotonic() - t0) * 1000),
            'tool_count': len(tools),
            'message': f'盈米基金 MCP 连通正常（已加载 {len(tools)} 个工具）',
        }
    except Exception as exc:
        return {
            'provider': 'yingmi',
            'ok': False,
            'latency_ms': int((time.monotonic() - t0) * 1000),
            'error': config.redact(str(exc)),
        }


def catalog() -> dict[str, Any]:
    cached = _tools_cache.get('tools') or []
    if cached:
        return {
            'provider': 'yingmi',
            'label': '盈米基金 MCP（且慢）',
            'base_url': BASE_URL,
            'source': 'live_tools_list',
            'count': len(cached),
            'tools': cached,
        }
    return {
        'provider': 'yingmi',
        'label': '盈米基金 MCP（且慢）',
        'base_url': BASE_URL,
        'source': 'highlights',
        'count': len(YINGMI_HIGHLIGHT_TOOLS),
        'note': '调用 fund_skill_invoke(provider="yingmi", action="catalog") 或 /api/extensions/yingmi/test 可实时拉取全部 71 个工具及参数列表',
        'tools': [
            {'name': name, 'domain': domain, 'description': desc}
            for name, (domain, desc) in YINGMI_HIGHLIGHT_TOOLS.items()
        ],
    }
