"""公募 ETF Skill 扩展层统一入口（华泰柏瑞 htbr-etf-skill + 易方达 Index-Hub v3）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from . import efund, htbr, yingmi


class EtfByStockRequest(BaseModel):
    stock_codes: list[str]
    page_num: int = 1
    page_size: int = 20
    sort_by: str | None = None
    sort_order: str | None = None


class EtfScreenRequest(BaseModel):
    filters: dict[str, Any] = Field(default_factory=dict)
    page_num: int = 1
    page_size: int = 20
    sort_field: str | None = None
    sort_order: str | None = None
    keyword: str | None = None
    fund_codes: list[str] | None = None


class EtfDetailHoldingsRequest(BaseModel):
    fund_codes: list[str]
    include_holdings: bool = True


class EtfPcfRequest(BaseModel):
    symbol: str
    start_date: str | None = None
    end_date: str | None = None
    mode: str = 'latest'
    secu_code: str | list[str] | None = None
    cash_substitute_sign: int | list[int] | None = None


class EtfCapitalFlowRequest(BaseModel):
    symbol: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    index_cycle: int = 1
    unit: int = 3
    report: bool = False


class EtfMarginRequest(BaseModel):
    symbol: str
    start_date: str | None = None
    end_date: str | None = None
    index_cycle: int = 1
    unit: int = 3


class FundReturnRiskRequest(BaseModel):
    symbols: list[str]
    indices: list[str] | None = None
    index_cycle: list[int] | None = None
    start_date: str | None = None
    end_date: str | None = None


class FundSkillInvokeRequest(BaseModel):
    provider: str
    action: str = 'invoke'
    api_id: str | None = None
    path: str | None = None
    tool_name: str | None = None
    method: str = 'GET'
    params: dict[str, Any] | None = None
    query: dict[str, Any] | None = None
    body: dict[str, Any] | None = None


class YingmiTemperatureRequest(BaseModel):
    date: str | None = None


class YingmiFundDiagnosisRequest(BaseModel):
    symbol: str
    include_attribution: bool = False
    attribution_type: str = 'brinson'
    time_period: str = 'LAST_YEAR'


class YingmiPortfolioDiagnosisRequest(BaseModel):
    holdings: list[dict[str, Any]]
    include_correlation: bool = False


class YingmiResearchRequest(BaseModel):
    keyword: str | None = None
    kind: str = 'news'
    start_date: str | None = None
    end_date: str | None = None
    page: int = 1
    page_size: int = 10


async def run_etf_detail_and_holdings(req: EtfDetailHoldingsRequest) -> dict[str, Any]:
    detail = await efund.query_etf_detail(req.fund_codes)
    out: dict[str, Any] = {
        'provider': 'efund',
        'fund_codes': detail.get('fund_codes'),
        'detail': detail,
    }
    if req.include_holdings:
        codes_for_holdings = req.fund_codes[:10]
        holdings = await efund.query_etf_holdings(codes_for_holdings)
        out['holdings'] = holdings
        if len(req.fund_codes) > 10:
            out['holdings_note'] = '前十大重仓股单次上限 10 只，已返回前 10 只基金的重仓股'
    return out


async def run_fund_skill_invoke(req: FundSkillInvokeRequest) -> dict[str, Any]:
    prov = str(req.provider or '').strip().lower()
    if prov not in ('htbr', 'efund', 'yingmi'):
        raise ValueError(f'未知公募 Skill 来源：{req.provider}（支持 htbr / efund / yingmi）')
    if req.action == 'catalog':
        if prov == 'htbr':
            return htbr.catalog()
        if prov == 'efund':
            return efund.catalog()
        tools = await yingmi.list_tools()
        return {
            'provider': 'yingmi',
            'label': '盈米基金 MCP（且慢）',
            'base_url': yingmi.BASE_URL,
            'count': len(tools),
            'tools': tools,
        }
    if prov == 'htbr':
        if not req.api_id:
            raise ValueError('调用华泰柏瑞接口必须提供 api_id（如 etf-active-list、fund-valuation）')
        return await htbr.invoke(req.api_id, req.params or req.body)
    if prov == 'yingmi':
        tname = req.tool_name or req.api_id
        if not tname:
            raise ValueError('调用盈米 MCP 工具必须提供 tool_name（或 api_id，如 GetLatestQuotations、MonteCarloSimulate）')
        return await yingmi.call_tool(tname, req.params or req.body)
    if not req.path:
        raise ValueError('调用易方达接口必须提供 path（如 /skill/v3/index/valuation）')
    return await efund.invoke(req.method, req.path, query=req.query or req.params, body=req.body)


def full_catalog(provider: str | None = None) -> dict[str, Any]:
    if provider == 'htbr':
        return htbr.catalog()
    if provider == 'efund':
        return efund.catalog()
    if provider == 'yingmi':
        return yingmi.catalog()
    return {
        'extensions': {
            'htbr': htbr.catalog(),
            'efund': efund.catalog(),
            'yingmi': yingmi.catalog(),
        }
    }


async def probe_extension(name: str) -> dict[str, Any]:
    if name == 'htbr':
        return await htbr.probe()
    if name == 'efund':
        return await efund.probe()
    if name == 'yingmi':
        return await yingmi.probe()
    raise ValueError(f'未知扩展源：{name}')
