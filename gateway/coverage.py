"""Separate a reusable acquisition recipe from completeness of this response."""
import json
import re
from datetime import date

from .index_series import infer_series_frequency, row_date
from .market_provider import is_index_symbol
from .parsing import choice_identity


# Canonical names as they appear in explore_field requests. Longest aliases first
# so 成交金额 wins over 成交额 and 市盈率-TTM wins over 市盈率.
_EXPLORE_METRICS = [
    ('成交金额', ('成交金额', '成交额')),
    ('成交量', ('成交量',)),
    ('换手率', ('换手率',)),
    ('开盘价', ('开盘价',)),
    ('收盘价', ('收盘价',)),
    ('最高价', ('最高价',)),
    ('最低价', ('最低价',)),
    ('前收盘价', ('前收盘价',)),
    ('涨跌幅', ('涨跌幅',)),
    ('市盈率', ('市盈率-TTM', '市盈率TTM', 'PE_TTM', 'PE-TTM', '市盈率')),
    ('市净率', ('市净率', 'PB_LF')),
    ('市销率', ('市销率-TTM', '市销率TTM', 'PS_TTM', 'PS-TTM', '市销率')),
    ('股息率', ('股息率',)),
]

_CLOSE_TOKENS = ('收盘价', '收盘', 'close', 'CLOSE', 'Close', 'value', '值')
_FIELD_COLUMN_TOKENS = {
    'close': _CLOSE_TOKENS,
    '收盘价': _CLOSE_TOKENS,
    '收盘': _CLOSE_TOKENS,
    'open': ('开盘价', '开盘', 'open'),
    '开盘价': ('开盘价', '开盘', 'open'),
    'high': ('最高价', 'high'),
    '最高价': ('最高价', 'high'),
    'low': ('最低价', 'low'),
    '最低价': ('最低价', 'low'),
    'volume': ('成交量', 'volume', 'vol'),
    '成交量': ('成交量', 'volume', 'vol'),
    'amount': ('成交金额', '成交额', 'amount'),
    '成交金额': ('成交金额', '成交额', 'amount'),
    '成交额': ('成交金额', '成交额', 'amount'),
    'turnover_rate': ('换手率', 'turnover'),
    '换手率': ('换手率', 'turnover'),
    'pre_close': ('前收盘价', 'pre_close'),
    '前收盘价': ('前收盘价', 'pre_close'),
    'pct_change': ('涨跌幅', 'pct_change', 'pct_chg', 'pctchange'),
    '涨跌幅': ('涨跌幅', 'pct_change', 'pct_chg', 'pctchange'),
    '市盈率': ('市盈率', 'PE_TTM', 'PE'),
    '市净率': ('市净率', 'PB'),
    '市销率': ('市销率', 'PS'),
    '股息率': ('股息率',),
}
_EXACT_COLUMN_TOKENS = {'收盘', 'close', 'CLOSE', 'Close', 'value', '值'}
_CLOSE_FIELDS = {'close', '收盘价', '收盘'}


def requested_explore_fields(text):
    """Named metrics actually asked for in an explore_field request string."""
    source = str(text or '')
    if not source:
        return []
    aliases = []
    for canonical, names in _EXPLORE_METRICS:
        for name in names:
            aliases.append((name, canonical))
    aliases.sort(key=lambda item: -len(item[0]))
    found = []
    seen = set()
    idx = 0
    while idx < len(source):
        matched = False
        for name, canonical in aliases:
            if not source.startswith(name, idx):
                continue
            end = idx + len(name)
            if name.isascii() and (
                (idx > 0 and source[idx - 1].isalnum()) or
                (end < len(source) and source[end].isalnum())
            ):
                continue
            if canonical not in seen:
                found.append(canonical)
                seen.add(canonical)
            idx = end
            matched = True
            break
        if not matched:
            idx += 1
    return found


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
            if extra.get('failed_windows'):
                failed=hints.setdefault('failed_windows', [])
                for block in extra['failed_windows']:
                    if block not in failed:
                        failed.append(block)
        elif raw.get('error') and (raw.get('symbols') or raw.get('start_date')):
            failed=hints.setdefault('failed_windows', [])
            attempt={'status':'error','error':raw.get('error')}
            if raw.get('symbols'):
                attempt['symbols']=raw['symbols']
            if raw.get('start_date'):
                attempt['start_date']=raw['start_date']
                attempt['end_date']=raw.get('end_date')
            if attempt not in failed:
                failed.append(attempt)
        for key, value in raw.items():
            if key == '_coverage_hints':
                continue
            _walk_hints(value, hints)
    elif isinstance(raw, list):
        for value in raw:
            _walk_hints(value, hints)


def _looks_like_row_cap(n):
    return n in (100, 200)


def _returned_window_is_range_start(start, end, first_date, last_date):
    """True when returned dates sit at the beginning of the requested range (no extra fetch)."""
    if not (start and end and first_date and last_date):
        return False
    try:
        start_gap=(date.fromisoformat(first_date)-date.fromisoformat(start)).days
        end_gap=(date.fromisoformat(end)-date.fromisoformat(last_date)).days
    except ValueError:
        return False
    return start_gap <= 14 and end_gap > 30


def coverage(raw, data, query=None):
    text=json.dumps(raw,ensure_ascii=False)
    partial=bool(re.search(r'以下为部分数据|仅[展示返回]+前\s*\d+|部分数据展示|数据已截断',text))
    counts=[int(n) for n in re.findall(r'(?:找到|共计|共)\s*(\d+)\s*条数据',text)]
    days=sorted({d for row in data if isinstance(row, dict) and (d:=row_date(row))})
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
        if not data and is_index_symbol((query or {}).get('symbol')):
            result['status']='partial'
            result['note']=(result['note']+' 上游未返回该指数日线，不能视为取数成功或完整。').strip()
    if hints.get('auxiliary_blocks'):
        result['auxiliary_blocks']=hints['auxiliary_blocks']
        result['note']=(result['note']+' 月度或盘中块已隔离，未并入日度收盘价。').strip()
    for key in ('failed_windows','empty_windows','split_attempts'):
        if hints.get(key):
            result[key]=hints[key]
    if hints.get('identity_conflict'):
        result['identity_conflict']=hints['identity_conflict']
        result['status']='partial'
        note=hints['identity_conflict'].get('note') if isinstance(hints['identity_conflict'], dict) else None
        if note:
            result['note']=(result['note']+' '+note).strip()
    if hints.get('cloned_base_row_dropped') or (isinstance(hints.get('cloned_base_row_dropped'), dict)):
        meta=hints['cloned_base_row_dropped'] if isinstance(hints.get('cloned_base_row_dropped'), dict) else hints
        result['cloned_base_row_dropped']=True
        if meta.get('dropped_date'):
            result['dropped_cloned_first_date']=meta.get('dropped_date')
        if meta.get('note'):
            result['note']=(result['note']+' '+meta['note']).strip()
    truncated=bool(hints.get('truncated') or partial or hints.get('failed_windows'))
    cap_hit=bool(hints.get('upstream_row_limit') is not None)
    if not truncated and start and end and result['last_date'] and data:
        end_gap=(date.fromisoformat(end)-date.fromisoformat(result['last_date'])).days
        span=(date.fromisoformat(end)-date.fromisoformat(start)).days+1
        expected=max(1, int(span*5/7))
        short=span>60 and len(data)<expected*0.35 and len(data)>=50
        cut=end_gap>30
        cap_shaped=_looks_like_row_cap(len(data))
        if cut and (short or cap_shaped):
            truncated=True
            cap_hit=cap_hit or cap_shaped
    if truncated:
        result['truncated']=True
        result['status']='partial'
        if cap_hit and not hints.get('failed_windows'):
            result['upstream_row_limit']=hints.get('upstream_row_limit')
            if result['upstream_row_limit'] is None and _looks_like_row_cap(len(data)):
                result['upstream_row_limit']=len(data)
        if hints.get('failed_windows'):
            result['note']='部分拆分窗口取数失败，已保留其余结果；当前结果不是完整时间序列。'
        else:
            result['note']='上游结果被截断或只展示部分数据；当前结果不是完整时间序列。'
            if _returned_window_is_range_start(start, end, result.get('first_date'), result.get('last_date')):
                result['note']+=' 返回行是请求区间起始端，不是区间末尾。'
        if start and end:
            result.setdefault('requested_range', {'start_date':start,'end_date':end})
            result.setdefault('actual_range', {'start_date':result['first_date'],'end_date':result['last_date']})
    elif hints.get('truncated') is False:
        result['truncated']=False
    observed=infer_series_frequency(data) if data else None
    requested_freq=(query or {}).get('frequency') or 'daily'
    if observed:
        result['observed_frequency']=observed
        if requested_freq=='daily' and observed!='daily':
            result['frequency_downgraded']=True
            result['status']='partial'
            result['note']=(result['note']+f' 请求日频，实际上游返回 {observed}，不能当作完整日线序列。').strip()
    if query:
        requested=list(query.get('fields') or [])
        empty=[field for field in requested if not data or all(not _row_has_field(row, field) for row in data)]
        result['empty_requested_fields']=empty
        key_empty=sorted({'close','conversion_value','conversion_price','outstanding'} & set(empty))
        if key_empty and data:
            if query.get('dataset')=='cb_daily':
                result['note']=(result['note']+' 请求的 '+', '.join(key_empty)+' 仍为空，不能视为已取到日度价格/平价/余额/转股价。').strip()
            elif 'close' in key_empty:
                result['note']=(result['note']+' 请求的 close 仍为空，不能视为已取到日度收盘价。').strip()
                result['status']='partial'
    return result


def _column_covers_metric(compact, tokens):
    for token in tokens:
        if token in _EXACT_COLUMN_TOKENS:
            if compact == token:
                return True
            continue
        if token and token in compact:
            return True
    return False


def _row_has_field(row, field):
    if not isinstance(row, dict):
        return False
    if row.get(field) is not None:
        return True
    tokens = _FIELD_COLUMN_TOKENS.get(field)
    close_group = field in _CLOSE_FIELDS
    if tokens is None and not close_group:
        return False
    tokens = tokens or _CLOSE_TOKENS
    for key, val in row.items():
        if val in (None, ''):
            continue
        compact=re.sub(r'\s+', '', str(key))
        if _column_covers_metric(compact, tokens):
            return True
        if close_group and choice_identity(key):
            return True
    return False
