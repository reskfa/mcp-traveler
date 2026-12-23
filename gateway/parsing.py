import json
import math
from decimal import Decimal
import re
from datetime import date, datetime, timedelta, timezone

from .dictionary import DICTIONARY
ALIASES = {ds:{f:m['aliases'] for f,m in g['fields'].items()} for ds,g in DICTIONARY['datasets'].items()}

# Longest-first: matching only 万|亿 drops 万元/亿元 (fullmatch fails, values look missing).
_UNIT_TOKEN = r'(万亿元|亿元|万元|万股|亿股|万份|亿份|万亿|亿|万|千元|人民币|元|股|手|份|倍|%)'
_NUMBER_RE = re.compile(r'^([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*' + _UNIT_TOKEN + r'?(?:人民币)?$')
_YUAN_UNITS = {
    '万亿元': 10**12, '万亿': 10**12,
    '亿元': 10**8, '亿': 10**8,
    '万元': 10**4, '万': 10**4,
    '千元': 10**3,
    '元': 1, '人民币': 1,
}

def scale_factor(unit):
    u = str(unit or '')
    if '万亿' in u: return 10**12
    if '亿' in u: return 10**8
    if '万' in u: return 10**4
    if '千' in u: return 10**3
    return 1

def number(value, unit=''):
    if value is None: return None
    if isinstance(value, (int,float)):
        if not math.isfinite(value): return None
        n = float(value)
        return float(Decimal(str(n)) * scale_factor(unit))
    s = str(value).strip().replace(',','')
    if s in ('','--','—','None','nan','N/A'): return None
    m = _NUMBER_RE.fullmatch(s)
    if not m: return None
    scale = m[2] or unit
    return float(Decimal(m[1]) * scale_factor(scale))

def parse_yuan(value, unit='', require_unit=False):
    """Parse mixed 万元/亿元/万/亿/元 amounts to yuan. Returns None for 万股/非金额."""
    if value is None: return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value): return None
        token = str(unit or '').strip()
        if token in _YUAN_UNITS:
            return float(Decimal(str(value)) * _YUAN_UNITS[token])
        if require_unit:
            return None
        if token and not any(k in token for k in _YUAN_UNITS):
            return None
        return float(value)
    s = str(value).strip().replace(',','')
    if s in ('','--','—','None','nan','N/A'): return None
    m = _NUMBER_RE.fullmatch(s)
    if not m: return None
    token = m[2] or str(unit or '').strip()
    if token in _YUAN_UNITS:
        return float(Decimal(m[1]) * _YUAN_UNITS[token])
    if not token and not require_unit:
        return float(m[1])
    return None

def norm_date(value):
    if value is None: return None
    s = str(value)
    if re.match(r'^\d{8}$', s): return f'{s[:4]}-{s[4:6]}-{s[6:8]}'
    if re.match(r'^\d{4}-\d{2}-\d{2}',s): return s[:10]
    return None

def cn_today_iso():
    """Asia/Shanghai calendar date (exchange timezone), not the process-local date."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    except Exception:
        return datetime.now(timezone(timedelta(hours=8))).date().isoformat()

def json_objects(text):
    dec = json.JSONDecoder(); pos = 0
    while pos < len(text):
        candidates = [x for x in [text.find('{',pos),text.find('[',pos)] if x >= 0]
        if not candidates: break
        start = min(candidates)
        try:
            obj, end = dec.raw_decode(text[start:]); yield obj; pos = start+end
        except ValueError: pos = start+1

def markdown_rows(text):
    # Each table owns its header, including adjacent tables with no blank line.
    lines=[line.strip() for line in text.splitlines()];result=[];columns=None;i=0
    def cells(line):return [x.strip() for x in line.strip('|').split('|')]
    while i<len(lines):
        line=lines[i]
        if not line.startswith('|'):columns=None;i+=1;continue
        if i+1<len(lines) and lines[i+1].startswith('|') and all(re.fullmatch(r':?-{3,}:?',x) for x in cells(lines[i+1])):
            columns=cells(line);i+=2;continue
        values=cells(line)
        if columns is not None and len(values)==len(columns):result.append(dict(zip(columns,values)))
        i+=1
    return result

def choice_identity(text):
    m=re.search(r'(\d{6}[A-Z]?\.(?:SWI|CNI|CSI|SH|SZ|BJ|TI|SI|EI))',str(text or ''),re.I)
    return m.group(1).upper() if m else None

def choice_date(header):
    s=re.sub(r'[（(]日[）)]$','',str(header).strip())
    if s in ('','值','最新','-','--'):return None
    if re.match(r'^\d{4}-\d{2}-\d{2}',s):return s[:10]
    rules=[(r'^(20\d{2})(?:年)?年报$','12-31'),(r'^(20\d{2})(?:年)?(?:一季报|一季度|Q1)$','03-31'),
           (r'^(20\d{2})(?:年)?(?:中报|半年报|二季报|二季度|Q2)$','06-30'),(r'^(20\d{2})(?:年)?(?:三季报|三季度|Q3)$','09-30')]
    for pattern,month_day in rules:
        m=re.match(pattern,s,re.I)
        if m:return f'{m[1]}-{month_day}'
    return norm_date(s)

def choice_timestamp(header):
    s=str(header or '').strip()
    if re.search(r'\d{1,2}:\d{2}', s) or any(k in s for k in ('实时','快照','时间戳')):
        return s
    if s in ('时间','最新','值'):
        return s
    return None

CHOICE_ROW_TABLE_COLUMNS = {'序号', '代码', '证券代码', '股票代码', '债券代码', '基金代码', '指数代码', '产品代码', '名称', '股票简称', '证券简称', '债券简称', '基金简称', '基金名称', '指数名称', '指数简称', '产品简称'}
_WIDE_META_KEYS = CHOICE_ROW_TABLE_COLUMNS | {
    'symbol', 'ts_code', 'code', 'security_code', 'date', 'trade_date', 'end_date', '日期', '交易日期',
    '数据日期', '时间', '时间戳', 'row_kind', 'snapshot_time', 'frequency', 'is_intraday',
    'market_cap_status', 'flow_status', 'availability_note', 'Wind代码',
}

def is_choice_row_table(block):
    columns=block.get('columns') if isinstance(block,dict) else None
    items=block.get('items') if isinstance(block,dict) else None
    if not (isinstance(columns,list) and len(columns)>=2 and all(isinstance(c,str) for c in columns)
            and isinstance(items,list) and items and all(isinstance(item,list) for item in items)):
        return False
    if choice_identity(columns[0]):
        return False
    if any(choice_date(h) for h in columns[1:]):
        return False
    return bool(set(columns) & CHOICE_ROW_TABLE_COLUMNS)

def is_choice_sheet(block):
    columns=block.get('columns') if isinstance(block,dict) else None
    items=block.get('items') if isinstance(block,dict) else None
    return bool(isinstance(columns,list) and columns and isinstance(columns[0],str) and isinstance(items,list)
                and all(isinstance(item,list) and item for item in items))

def _header_is_intraday(header):
    return bool(re.search(r'\d{1,2}:\d{2}', str(header or '')))

def _choice_header_frequency(headers):
    days=[]
    for header in headers or []:
        if _header_is_intraday(header):
            continue
        day=choice_date(header)
        if day:days.append(day)
    uniq=sorted(set(days))
    if len(uniq)<3:
        return 'daily'
    gaps=[(date.fromisoformat(b)-date.fromisoformat(a)).days for a,b in zip(uniq,uniq[1:])]
    if gaps and (sum(gaps)/len(gaps))>=20:
        return 'monthly'
    return 'daily'

def _choice_label_row(identity=None, day=None, row_kind='history', snapshot_time=None, frequency=None, is_intraday=False):
    row={}
    if identity:row['证券代码']=identity
    if day:row['date']=day
    row['row_kind']=row_kind
    if snapshot_time:row['snapshot_time']=snapshot_time
    if frequency:row['frequency']=frequency
    if is_intraday:row['is_intraday']=True
    return row

def unpivot_choice_sheet(sheet):
    """Turn Choice data-browser sheets into long records.

    Align values to the column-header symbol (or date), never by row-major flatten
    or by copying a single sheetName/columns[0] identity onto every column.
    Snapshot sheets (timestamp / no dates) are marked row_kind=snapshot.
    """
    if is_choice_row_table(sheet):
        columns=list(sheet.get('columns') or [])
        return explode_wide_symbol_columns([dict(zip(columns, item)) for item in (sheet.get('items') or [])])
    columns=list(sheet.get('columns') or [])
    items=list(sheet.get('items') or [])
    if not columns:
        return []
    sheet_identity=choice_identity(columns[0]) or choice_identity(sheet.get('sheetName',''))
    headers=columns[1:] if len(columns)>1 else []
    n_date_headers=sum(1 for h in headers if choice_date(h))
    n_symbol_headers=sum(1 for h in headers if choice_identity(h))
    n_date_items=sum(1 for item in items if item and choice_date(item[0]))
    snapshot_time=choice_timestamp(columns[0])
    # Date columns + at most one identity → classic indicator-row × date-column sheet.
    if n_date_headers and n_date_headers>=n_symbol_headers:
        rows=[]
        freq=_choice_header_frequency(headers)
        for i,header in enumerate(headers or ['值']):
            day=choice_date(header)
            is_intraday=_header_is_intraday(header)
            kind='snapshot' if is_intraday else 'history'
            row=_choice_label_row(sheet_identity, day, kind, str(header).strip() if is_intraday else None,
                                  'intraday' if is_intraday else freq, is_intraday)
            col_index=i+1 if headers else 0
            for item in items:
                if col_index<len(item):row[str(item[0])]=item[col_index]
            if any(k not in ('证券代码','date','row_kind','snapshot_time','frequency','is_intraday') for k in row):
                rows.append(row)
        return explode_wide_symbol_columns(rows)
    # Symbol columns: each header is a security. Values in that column belong to that code.
    if n_symbol_headers:
        rows=[]
        if n_date_items and n_date_items>=max(1, len(items)//2):
            for item in items:
                if not item:continue
                day=choice_date(item[0])
                if not day:continue
                for i,header in enumerate(headers):
                    code=choice_identity(header)
                    if not code or i+1>=len(item):continue
                    row=_choice_label_row(code, day, 'history', None, 'daily', False)
                    row['value']=item[i+1]
                    metric=str(columns[0]).strip() if columns[0] and not choice_identity(columns[0]) and not snapshot_time else None
                    if metric and metric not in ('日期','时间','时间戳'):
                        row[metric]=row.pop('value')
                    rows.append(row)
            return explode_wide_symbol_columns(rows)
        is_snapshot=bool(snapshot_time) or n_date_items==0
        row_kind='snapshot' if is_snapshot else 'history'
        snap_intraday=bool(snapshot_time and _header_is_intraday(snapshot_time))
        for i,header in enumerate(headers):
            code=choice_identity(header)
            if not code:continue
            row=_choice_label_row(code, choice_date(columns[0]) if not snapshot_time else None, row_kind,
                                  snapshot_time if is_snapshot else None,
                                  'intraday' if snap_intraday else ('daily' if row_kind=='history' else None),
                                  snap_intraday)
            if snapshot_time and not row.get('date'):
                day=choice_date(columns[0])
                if day:row['date']=day
            for item in items:
                if i+1<len(item):row[str(item[0])]=item[i+1]
            if any(k not in ('证券代码','date','row_kind','snapshot_time','frequency','is_intraday') for k in row):
                rows.append(row)
        return explode_wide_symbol_columns(rows)
    # Fallback: original single-identity × header columns behaviour.
    identity=sheet_identity
    rows=[]
    use_headers=headers or ['值']
    freq=_choice_header_frequency(use_headers)
    for i,header in enumerate(use_headers):
        day=choice_date(header)
        is_intraday=_header_is_intraday(header) or bool(snapshot_time and not day and _header_is_intraday(snapshot_time))
        kind='snapshot' if (is_intraday or (snapshot_time and not day)) else 'history'
        row=_choice_label_row(identity, day, kind,
                              (str(header).strip() if _header_is_intraday(header) else snapshot_time) if kind=='snapshot' else None,
                              'intraday' if is_intraday else freq, is_intraday)
        col_index=i+1 if headers else 0
        for item in items:
            if col_index<len(item):row[str(item[0])]=item[col_index]
        if any(k not in ('证券代码','date','row_kind','snapshot_time','frequency','is_intraday') for k in row):
            rows.append(row)
    return explode_wide_symbol_columns(rows)


def _row_symbol_columns(row):
    cols = []
    if not isinstance(row, dict):
        return cols
    for key in row:
        if key in _WIDE_META_KEYS:
            continue
        ident = choice_identity(key)
        if ident:
            cols.append((str(key), ident))
    return cols


def explode_wide_symbol_columns(rows):
    """Split leftover Choice wide rows so each security is its own record.

    A batch sheet may keep 证券代码 as the first name and put the rest in
    「名称(代码)」 columns. Coverage, cache and missing_symbols must see every code.
    """
    if not rows:
        return list(rows or [])
    if not any(_row_symbol_columns(row) for row in rows if isinstance(row, dict)):
        return list(rows)
    out = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(row)
            continue
        symbol_cols = _row_symbol_columns(row)
        if not symbol_cols:
            out.append(row)
            continue
        symbol_keys = {key for key, _ in symbol_cols}
        day = row.get('date') or choice_date(row.get('时间') or row.get('日期') or row.get('trade_date') or row.get('交易日期'))
        metric_keys = [key for key in row if key not in _WIDE_META_KEYS and key not in symbol_keys]
        close_like = next(
            (key for key in metric_keys
             if compact(key) in {'收盘', 'close', '收盘价'} or '收盘价' in compact(key)),
            None,
        )
        metric = close_like or (metric_keys[0] if len(metric_keys) == 1 else None)
        base_ident = choice_identity(row.get('证券代码') or row.get('symbol'))
        slim = {key: val for key, val in row.items() if key not in symbol_keys}
        if day and not slim.get('date'):
            slim['date'] = day
        if base_ident:
            slim.setdefault('证券代码', base_ident)
        if any(key not in _WIDE_META_KEYS for key in slim):
            out.append(slim)
        emitted = {choice_identity(slim.get('证券代码'))} if any(key not in _WIDE_META_KEYS for key in slim) else set()
        emitted.discard(None)
        for col, code in symbol_cols:
            val = row.get(col)
            if val in (None, ''):
                continue
            if code in emitted and metric_keys:
                continue
            new = {key: val for key, val in row.items() if key in _WIDE_META_KEYS and key not in symbol_keys}
            new['证券代码'] = code
            if day:
                new['date'] = day
            new[metric or 'value'] = val
            new.setdefault('row_kind', row.get('row_kind') or 'history')
            out.append(new)
            emitted.add(code)
    return out


def tables(obj):
    """Read actual data blocks, excluding vendor UI/presentation metadata."""
    result=[]
    def visit(x):
        if isinstance(x,dict):
            data=x.get('data')
            if isinstance(data,list) and data and all(is_choice_sheet(sheet) for sheet in data):
                rows=[]
                for sheet in data:
                    part=unpivot_choice_sheet(sheet)
                    sheet_codes={row.get('证券代码') for row in part if row.get('证券代码')}
                    if len(sheet_codes)==1:
                        code=next(iter(sheet_codes))
                        for row in part:row.setdefault('证券代码',code)
                    rows.extend(part)
                codes={row.get('证券代码') for row in rows if row.get('证券代码')}
                if len(codes)==1:
                    code=next(iter(codes))
                    for row in rows:row.setdefault('证券代码',code)
                result.extend((row,{}) for row in explode_wide_symbol_columns(rows));return
            if is_choice_sheet(x):
                result.extend((row,{}) for row in unpivot_choice_sheet(x));return
            if isinstance(x.get('columns'),list) and 'rows' in x:
                if not isinstance(x.get('rows'),list):
                    return
                cols=x['columns']; units={c['name']:c.get('unit','') for c in cols if isinstance(c,dict) and c.get('name')}
                indicator_units=x.get('indicator_units')
                if isinstance(indicator_units,dict):
                    for k,v in indicator_units.items(): units[str(k).split(' ')[0]]=v
                col_names=[c['name'] if isinstance(c,dict) else c for c in cols]
                mapped=[dict(zip(col_names,r)) for r in x['rows'] if isinstance(r,(list,tuple))]
                result.extend((row,units) for row in explode_wide_symbol_columns(mapped));return
            if 'Rows' in x and isinstance(x['Rows'],list):
                result.extend((r,{}) for r in explode_wide_symbol_columns([r for r in x['Rows'] if isinstance(r,dict)]));return
            if 'rows' in x and isinstance(x['rows'],list) and all(isinstance(r,dict) for r in x['rows']):
                result.extend((r,{}) for r in explode_wide_symbol_columns(x['rows']));return
            if isinstance(x.get('answer'),str): result.extend((r,{'__indicator_params__':x.get('indicators_params') or {}}) for r in markdown_rows(x['answer']));return
            if isinstance(x.get('answer'),dict):
                for key,val in x['answer'].items():
                    if isinstance(val,str) and '|' in val:
                        result.extend((r,{'__sub_answer__':key}) for r in markdown_rows(val))
                return
            if isinstance(x.get('text'),str):
                if x['text'].startswith('[MCP App'):return
                for o in json_objects(x['text']):visit(o)
                return
            for k,v in x.items():
                if k not in ['structuredContent','_meta','dataCard','dataFunction','request','candidateEntities','outputSchema']:visit(v)
        elif isinstance(x,list):
            if x and all(isinstance(v,dict) and ('code' in v or '证券代码' in v) for v in x):
                result.extend((v,{}) for v in explode_wide_symbol_columns(x))
            else:
                for v in x:visit(v)
    visit(obj)
    return result

def compact(s):return re.sub(r'[\s（）(),，:：]','',str(s)).lower()

_RANGE_PREFIX=re.compile(r'^20\d{2}年\d{1,2}月\d{1,2}日到20\d{2}年\d{1,2}月\d{1,2}日(?:每[日天]的)?')
_SINGLE_DATE_PREFIX=re.compile(r'^20\d{2}年(?:\d{1,2}月\d{1,2}日|年报)?')

def normalize_column_key(key):
    """Strip Wind/Choice date-range prefixes such as '2026年6月1日到2026年12月4日每天的'."""
    s=_RANGE_PREFIX.sub('',str(key))
    s=_SINGLE_DATE_PREFIX.sub('',s)
    s=re.sub(r'^每[日天]的','',s)
    s=re.sub(r'[（(]复权方式[:：]不复权[,，]交易日[:：]\d{8}[）)]','',s)
    s=re.sub(r'[（(](?:交易日|截止日期|报告期)[:：]\d{8}[）)]','',s)
    return s

def infer_cell_unit(key, val, unit=''):
    if unit:return unit
    if '单位' in str(key):return str(key).split('单位',1)[1].strip(' ：:（）()')
    if isinstance(val,str):
        m=_NUMBER_RE.fullmatch(val.strip().replace(',',''))
        if m and m[2]:return m[2]
    return ''

def map_rows(table_rows, fields, symbol, category, requested_date=None, bindings=None, expected_date=None, require_indicator_date=False, prefer_row_date=False):
    output=[];matched=set()
    date_keys=['date','trade_date','end_date','数据日期','REPORT_DATE','日期','报告期','报告日','截止日期','TIME','Data','交易日期','交易日']
    for raw,units in table_rows:
        d=next((norm_date(raw[k]) for k in date_keys if k in raw and norm_date(raw[k])),None)
        if not d:
            dates={m.group(1) for k in raw for m in re.finditer(r'交易日[:：](\d{8})',str(k))}
            if len(dates)==1:d=norm_date(next(iter(dates)))
        if not d:
            dated_keys=[k for k in raw if not _RANGE_PREFIX.match(str(k))]
            dates={f'{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d}' for k in dated_keys for m in re.finditer(r'(20\d{2})年(\d{1,2})月(\d{1,2})日',str(k))}
            if len(dates)==1:d=next(iter(dates))
        row={'symbol':symbol,'date':d or requested_date};row_matched=False
        for field in fields:
            value=None
            for key,val in raw.items():
                # A row can contain multiple years. A neighbouring column cannot date this value.
                stamp=re.match(r'^(20\d{2})年(?:(\d{1,2})月(\d{1,2})日)?',str(key))
                if stamp and expected_date and not _RANGE_PREFIX.match(str(key)):
                    column_date=f'{int(stamp[1]):04d}-{int(stamp[2] or 12):02d}-{int(stamp[3] or 31):02d}'
                    if column_date!=expected_date:continue
                column_stamp=re.search(r'(?:交易日|截止日期|报告期)[:：](\d{8})',str(key))
                column_day=norm_date(column_stamp[1]) if column_stamp else None
                if column_day and expected_date and column_day!=expected_date:continue
                clean=compact(normalize_column_key(key))
                aliases=(bindings[field]['columns']+bindings[field].get('extra_columns',[]) if bindings is not None else ALIASES.get(category,{}).get(field,[field]))
                exact=any(clean==compact(a) or clean.startswith(compact(a)+'单位') for a in aliases)
                if exact and (bindings is not None or not any(x in clean for x in ['同比','增长','报表类型','单季度'])):
                    if column_day:row['date']=column_day
                    if require_indicator_date:
                        params=units.get('__indicator_params__') if isinstance(units.get('__indicator_params__'),dict) else {}
                        own=[v for k,v in params.items() if clean==compact(k) or clean.startswith(compact(k)+'单位')]
                        dates={norm_date(v) for p in own if isinstance(p,dict) for k,v in p.items() if any(w in k for w in ['日期','报告期']) and norm_date(v)}
                        if not (prefer_row_date and d==expected_date) and dates!={expected_date}:continue
                        if row['date'] is None:row['date']=expected_date
                    unit=infer_cell_unit(key,val,units.get(key,''))
                    rule=bindings[field] if bindings is not None else {}
                    if 'accepted_units' in rule and unit not in rule['accepted_units']:
                        continue
                    value=number(val,unit)
                    if value is not None and 'unit_multipliers' in rule:
                        if unit not in rule['unit_multipliers']:continue
                        value=float(Decimal(str(value))*Decimal(str(rule['unit_multipliers'][unit])))
                    matched.add(field);row_matched=True;break
            if bindings is not None and value is not None:
                rule=bindings[field]
                value=float(Decimal(str(value))*Decimal(str(rule.get('multiplier',1))))
                if 'round_digits' in rule:value=round(value,rule['round_digits'])
            row[field]=value
        if row_matched:output.append(row)
    return output,matched

_SKIP_AMOUNT_KEYS = CHOICE_ROW_TABLE_COLUMNS | {
    'symbol', 'ts_code', 'code', 'date', 'trade_date', 'end_date', '日期', '交易日期', '报告期', '截止日期',
    'row_kind', 'snapshot_time', 'frequency', 'is_intraday', 'market_cap_status', 'flow_status', 'availability_note',
}
_MV_KEYS=('总市值','流通市值','基金规模','资产净值','fundscale','total_mv','circ_mv')
_FLOW_KEYS=('净流入','流入资金','流出资金','小单','资金流','净申赎')

def _is_mv_key(key):
    k=compact(key)
    return any(compact(n) in k for n in _MV_KEYS)

def _is_flow_key(key):
    k=compact(key)
    return any(compact(n) in k for n in _FLOW_KEYS)

_MISSING_NUM_RE = re.compile(r'^(?:[-—–]+|N/?A|null|none|nan|暂无|无数据)(?:[（(][^）)]*[）)])?$', re.I)

def normalize_exploration_rows(rows):
    """Convert mixed 万元/亿元/万/亿/元 cells to yuan; annotate flow vs market-cap availability."""
    # Only normalize columns that actually contain explicit yuan/万/亿 unit suffixes,
    # so unitless numeric strings (codes with leading zeros, PE/PB, dates, ranks) are untouched.
    amount_cols=set()
    for raw in rows:
        for key,val in raw.items():
            if key in _SKIP_AMOUNT_KEYS or val is None or isinstance(val,(int,float,list,dict,bool)):
                continue
            if parse_yuan(val, require_unit=True) is not None:
                amount_cols.add(key)
    units={}
    out=[]
    by_symbol={}
    for raw in rows:
        row=dict(raw)
        for key in amount_cols:
            if key not in row:
                continue
            val=row[key]
            if val is None or isinstance(val,(int,float,list,dict,bool)):
                continue
            yuan=parse_yuan(val)
            if yuan is None:
                s=str(val).strip()
                if not s or _MISSING_NUM_RE.fullmatch(s):
                    row[key]=None
                continue
            row[key]=yuan
            units[key]='元'
        out.append(row)
        code=row.get('证券代码') or row.get('symbol')
        if code:by_symbol.setdefault(str(code).upper(),[]).append(row)
    missing_mv=[]
    for code, group in by_symbol.items():
        has_flow=False;has_mv=False
        for row in group:
            for k,v in row.items():
                if v in (None,''):continue
                if _is_flow_key(k):has_flow=True
                if _is_mv_key(k):
                    num=v if isinstance(v,(int,float)) else parse_yuan(v)
                    if num not in (None,0):has_mv=True
        if has_flow and not has_mv:
            missing_mv.append(code)
            for row in group:
                row['market_cap_status']='unpublished_or_unlisted'
                row['flow_status']='available'
                row['availability_note']='有资金流、无总市值（未上市或尚未公布），勿直接计算资金流/市值比'
        elif has_flow and has_mv:
            for row in group:
                row.setdefault('market_cap_status','available')
                row.setdefault('flow_status','available')
    return out, units, missing_mv
