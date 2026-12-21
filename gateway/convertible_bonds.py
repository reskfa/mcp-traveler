"""Dictionary-driven typed CB snapshots, dated observations and disclosures."""
import hashlib
import json
from calendar import monthrange
from datetime import date,timedelta
from .basic_info import typed,pick
from .dictionary import fields
from .parsing import norm_date


UPSTREAM_ROW_LIMIT = 100


def fetch(recipe,bindings,q,sdk=None,remote=None):
    from .acquisition import context,parameters,records
    ctx=context(q,recipe,bindings);args=parameters(recipe,ctx,q)
    args={k:v for k,v in args.items() if v not in (None,'')}
    # Date and identity columns are evidence, never supplied from the request.
    columns=list(dict.fromkeys(recipe.get('select_columns',[])+recipe.get('date_columns',[])+[c for b in bindings.values() for c in b['columns']]))
    args['fields']=','.join(columns)
    raw=[];out=[];end=q.get('end_date')
    for _ in range(100):
        if end and 'end_date' in args:args['end_date']=end.replace('-','')
        rows=records(getattr(sdk,recipe['method'])(**args));raw.append(rows)
        days=[]
        for item in rows:
            if str(item.get('ts_code','')).upper()!=q['symbol']:raise RuntimeError('转债上游返回证券与请求不一致')
            day=next((norm_date(item.get(c)) for c in recipe.get('date_columns',[]) if norm_date(item.get(c))),None)
            if recipe.get('temporal')!='snapshot' and not day:raise RuntimeError('转债上游未提供可核对的交易／公告日期')
            if day:
                date.fromisoformat(day);days.append(day)
                if q.get('start_date') and day<q['start_date']:continue
                if q.get('end_date') and day>q['end_date']:continue
                if q.get('date') and day!=q['date']:continue
            row={'symbol':q['symbol'],'date':day}
            if q['dataset']=='cb_clauses':row['event_id']=hashlib.sha256(json.dumps(item,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:20]
            for f,b in bindings.items():row[f]=typed(pick(item,b['columns']),fields(q['dataset'])[f].get('data_type','number'),b)
            if q['dataset']=='cb_daily':
                from .market_provider import apply_cb_halt_placeholder
                apply_cb_halt_placeholder(row, source=item)
            out.append(row)
        if not recipe.get('limit') or len(rows)<recipe['limit']:break
        if not days:raise RuntimeError('转债分页缺少日期')
        oldest=min(days)
        if not q.get('start_date') or oldest<=q['start_date']:
            if q['dataset']=='cb_clauses':raise RuntimeError('公告记录达到上游条数上限，请指定更小公告日期范围')
            break
        end=(date.fromisoformat(oldest)-timedelta(days=1)).isoformat()
    else:raise RuntimeError('转债历史分页达到上限，请缩小日期范围')
    return out,raw


def _has_weekday_gap(last, end):
    cur=date.fromisoformat(last)+timedelta(days=1)
    stop=date.fromisoformat(end)
    while cur<=stop:
        if cur.weekday()<5:
            return True
        cur+=timedelta(days=1)
    return False


def _iter_windows(start, end, kind):
    cur=date.fromisoformat(start); last_day=date.fromisoformat(end)
    while cur<=last_day:
        if kind=='month':
            chunk_end=date(cur.year,cur.month,monthrange(cur.year,cur.month)[1])
        elif kind=='half':
            chunk_end=date(cur.year,6,30) if cur.month<=6 else date(cur.year,12,31)
        else:
            chunk_end=date(cur.year,12,31)
        chunk_end=min(chunk_end,last_day)
        yield cur.isoformat(),chunk_end.isoformat()
        if chunk_end>=last_day:break
        cur=chunk_end+timedelta(days=1)


def _partition_cb_rows(table):
    daily=[];monthly=[];intraday=[]
    for row,units in table:
        if row.get('is_intraday') or (row.get('row_kind')=='snapshot' and row.get('snapshot_time') and ':' in str(row.get('snapshot_time'))):
            intraday.append((row,units))
        elif row.get('frequency')=='monthly':
            monthly.append((row,units))
        else:
            daily.append((row,units))
    return daily,monthly,intraday


def _aux_block(kind, rows, mapped):
    days=sorted({r.get('date') for r in mapped if r.get('date')})
    fields_present=sorted({f for r in mapped for f,v in r.items() if f not in {'symbol','date','event_id'} and v is not None})
    block={'frequency':kind,'is_intraday':kind=='intraday','row_count':len(mapped),
           'first_date':days[0] if days else None,'last_date':days[-1] if days else None,'fields':fields_present}
    if kind=='intraday':
        block['snapshot_times']=sorted({str(row.get('snapshot_time')) for row,_ in rows if row.get('snapshot_time')})
    return block


def _merge_rows(parts):
    merged={}
    for row in parts:
        key=(row.get('symbol'),row.get('date'),row.get('event_id'))
        target=merged.setdefault(key,dict(row))
        for field,value in row.items():
            if target.get(field) is None and value is not None:
                target[field]=value
    return list(merged.values())


def _filter_identity(table, symbol):
    allowed={symbol,symbol.split('.')[0]}
    kept=[];saw=False
    for row,units in table:
        identity=pick(row,['Wind代码','证券代码','代码'])
        if not identity:
            kept.append((row,units));continue
        saw=True
        if str(identity).upper() not in allowed:
            raise RuntimeError('转债结果缺少匹配的证券身份')
        kept.append((row,units))
    if saw:
        kept=[(row,units) for row,units in kept if (identity:=pick(row,['Wind代码','证券代码','代码'])) is None or str(identity).upper() in allowed]
    return kept


def _call_cb_history(recipe, bindings, q, remote):
    from .acquisition import context,parameters
    from .parsing import tables,map_rows
    ctx=context(q,recipe,bindings)
    raw=remote.call(recipe['method'],parameters(recipe,ctx,q))
    table=_filter_identity(tables(raw),q['symbol'])
    daily,monthly,intraday=_partition_cb_rows(table)
    primary=daily if (monthly or intraday) else table
    data,_=map_rows(primary,list(bindings),q['symbol'],q['dataset'],bindings=bindings)
    if any(not r.get('date') for r in data):
        raise RuntimeError('Wind转债历史值缺少明确交易日，拒绝用当前快照回填')
    data=[r for r in data if q['start_date']<=r['date']<=q['end_date']]
    aux=[]
    if monthly:
        mapped,_=map_rows(monthly,list(bindings),q['symbol'],q['dataset'],bindings=bindings)
        aux.append(_aux_block('monthly',monthly,mapped))
    if intraday:
        mapped,_=map_rows(intraday,list(bindings),q['symbol'],q['dataset'],bindings=bindings)
        aux.append(_aux_block('intraday',intraday,mapped))
    return data,raw,aux


def fetch_wind(recipe,bindings,q,remote):
    from .acquisition import context,parameters
    from .parsing import tables
    if q['dataset']=='cb_basic':
        ctx=context(q,recipe,bindings)
        raw=remote.call(recipe['method'],parameters(recipe,ctx,q))
        table=tables(raw)
        for row,_ in table:
            identity=pick(row,['Wind代码','证券代码','代码'])
            allowed={q['symbol'],q['symbol'].split('.')[0]}
            if not identity or str(identity).upper() not in allowed:raise RuntimeError('转债结果缺少匹配的证券身份')
        out={'symbol':q['symbol'],'date':None}
        for f,b in bindings.items():out[f]=next((v for row,_ in table if (v:=typed(pick(row,b['columns']),fields(q['dataset'])[f]['data_type'],b)) is not None),None)
        return ([out] if table else []),[raw]
    return fetch_cb_daily_mcp(recipe,bindings,q,remote)


def _window_attempt(provider, start, end, **extra):
    return {'provider':provider,'start_date':start,'end_date':end,**extra}


def fetch_cb_daily_mcp(recipe,bindings,q,remote):
    hints={'truncated':False,'upstream_row_limit':None,'auxiliary_blocks':[],'split':False,
           'failed_windows':[],'empty_windows':[],'split_attempts':[]}
    data,raw,aux=_call_cb_history(recipe,bindings,q,remote)
    raws=[raw];hints['auxiliary_blocks']=list(aux)
    start,end=q['start_date'],q['end_date']
    provider=recipe.get('provider')
    days=sorted({r['date'] for r in data if r.get('date')})
    initial_capped=provider=='wind' and len(data)>=UPSTREAM_ROW_LIMIT
    need_month=initial_capped
    def _fill(windows):
        from . import config
        parts=list(data);capped=False;local_aux=list(aux)
        for chunk_start,chunk_end in windows:
            attempt=_window_attempt(provider,chunk_start,chunk_end)
            try:
                part,praw,paux=_call_cb_history(recipe,bindings,{**q,'start_date':chunk_start,'end_date':chunk_end},remote)
            except Exception as exc:
                attempt['status']='error'
                attempt['error']=config.redact(str(exc) or '请求失败')
                hints['failed_windows'].append(attempt)
                hints['split_attempts'].append(attempt)
                continue
            raws.append(praw);parts.extend(part);local_aux.extend(paux)
            in_range=[r for r in part if r.get('date') and chunk_start<=r['date']<=chunk_end]
            attempt['row_count']=len(in_range)
            attempt['status']='empty' if not in_range else 'success'
            hints['split_attempts'].append(attempt)
            if not in_range:
                hints['empty_windows'].append(attempt)
            if len(part)>=UPSTREAM_ROW_LIMIT:capped=True
        return _merge_rows(parts),local_aux,capped
    if need_month:
        covered_start,covered_end=(days[0],days[-1]) if days else (start,start)
        windows=[(s,e) for s,e in _iter_windows(start,end,'month') if not (s>=covered_start and e<=covered_end)]
        data,aux,month_capped=_fill(windows)
        hints['auxiliary_blocks']=aux
        hints['split']=True
        days=sorted({r['date'] for r in data if r.get('date')})
        short=bool(days) and _has_weekday_gap(days[-1], end)
        failed=bool(hints['failed_windows'])
        hints['truncated']=short or failed or month_capped
        if hints['truncated'] and (initial_capped or month_capped) and not failed:
            hints['upstream_row_limit']=UPSTREAM_ROW_LIMIT
    else:
        mismatch=False
        if days:
            leading=(date.fromisoformat(days[0])-date.fromisoformat(start)).days
            trailing=(date.fromisoformat(end)-date.fromisoformat(days[-1])).days
            mismatch=(leading>14) or (trailing>14)
        span=(date.fromisoformat(end)-date.fromisoformat(start)).days
        if (mismatch or not data) and span>180 and provider=='choice':
            windows=[]
            if not days:
                windows=list(_iter_windows(start,end,'year'))
            else:
                if (date.fromisoformat(days[0])-date.fromisoformat(start)).days>14:
                    windows.extend(_iter_windows(start,(date.fromisoformat(days[0])-timedelta(days=1)).isoformat(),'year'))
                if (date.fromisoformat(end)-date.fromisoformat(days[-1])).days>14:
                    windows.extend(_iter_windows((date.fromisoformat(days[-1])+timedelta(days=1)).isoformat(),end,'year'))
            data,aux,_=_fill(windows)
            hints['auxiliary_blocks']=aux
            hints['split']=True
            days=sorted({r['date'] for r in data if r.get('date')})
            if hints['failed_windows']:
                hints['truncated']=True
    for key in ('failed_windows','empty_windows','split_attempts'):
        if not hints[key]:
            hints.pop(key)
    raws.append({'_coverage_hints':hints})
    return data,raws
