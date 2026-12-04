"""Separate a reusable acquisition recipe from completeness of this response."""
import json
import re
from datetime import date


def _walk_hints(raw, hints):
    if isinstance(raw, dict):
        extra=raw.get('_coverage_hints')
        if isinstance(extra, dict):
            hints.update(extra)
            if extra.get('auxiliary_blocks'):
                blocks=hints.setdefault('auxiliary_blocks', [])
                for block in extra['auxiliary_blocks']:
                    if block not in blocks:
                        blocks.append(block)
        for value in raw.values():
            _walk_hints(value, hints)
    elif isinstance(raw, list):
        for value in raw:
            _walk_hints(value, hints)


def coverage(raw, data, query=None):
    text=json.dumps(raw,ensure_ascii=False)
    partial=bool(re.search(r'以下为部分数据|仅[展示返回]+前\s*\d+|部分数据展示|数据已截断',text))
    counts=[int(n) for n in re.findall(r'(?:找到|共计|共)\s*(\d+)\s*条数据',text)]
    days=sorted({row['date'] for row in data if row.get('date')})
    result={'status':'partial' if partial else 'not_verified','source_reported_rows':max(counts) if counts else None,
            'returned_rows':len(data),'returned_dates':len(days),'first_date':days[0] if days else None,'last_date':days[-1] if days else None,
            'note':'上游明确只展示部分数据；当前结果不是完整时间序列。' if partial else '未校验完整交易日覆盖；取法成功不代表数据已取全。'}
    hints={}
    _walk_hints(raw, hints)
    start=(query or {}).get('start_date')
    end=(query or {}).get('end_date')
    if start and end:
        result['requested_range']={'start_date':start,'end_date':end}
        result['actual_range']={'start_date':result['first_date'],'end_date':result['last_date']}
        mismatch=False
        if result['first_date'] and result['first_date']>start:mismatch=True
        if result['last_date'] and result['last_date']<end:mismatch=True
        if not data:mismatch=True
        result['range_mismatch']=mismatch
        if mismatch:
            result['note']=(result['note']+' 请求区间与实际返回区间不一致。').strip()
    if hints.get('auxiliary_blocks'):
        result['auxiliary_blocks']=hints['auxiliary_blocks']
        result['note']=(result['note']+' 月度或盘中块已隔离，未并入日度收盘价。').strip()
    truncated=bool(hints.get('truncated') or partial)
    if not truncated and query and query.get('dataset')=='cb_daily' and len(data)>=100 and end and result['last_date']:
        if (date.fromisoformat(end)-date.fromisoformat(result['last_date'])).days>7:
            truncated=True
            result['upstream_row_limit']=hints.get('upstream_row_limit') or 100
    if truncated:
        result['truncated']=True
        result['status']='partial'
        if hints.get('upstream_row_limit') is not None:
            result['upstream_row_limit']=hints['upstream_row_limit']
        elif result.get('upstream_row_limit') is None and len(data)>=100:
            result['upstream_row_limit']=100
        result['note']='上游结果被截断或只展示部分数据；当前结果不是完整时间序列。'
    elif hints.get('truncated') is False:
        result['truncated']=False
        if hints.get('upstream_row_limit') is not None:
            result['upstream_row_limit']=hints['upstream_row_limit']
    if query:
        requested=list(query.get('fields') or [])
        empty=[field for field in requested if not data or all(row.get(field) is None for row in data)]
        result['empty_requested_fields']=empty
        key_empty=sorted({'close','conversion_value','conversion_price','outstanding'} & set(empty))
        if query.get('dataset')=='cb_daily' and key_empty and data:
            result['note']=(result['note']+' 请求的 '+', '.join(key_empty)+' 仍为空，不能视为已取到日度价格/平价/余额/转股价。').strip()
    return result
