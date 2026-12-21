import json
import requests
from . import config

WIND_TOOLS_META = {'market_search_tools', 'market_call_tool'}
IFIND_MARKET_SERVER = {
    'A股': 'stock_data', '股票': 'stock_data', '债券': 'bond_data',
    '基金': 'fund_data', '指数': 'index_data',
}
IFIND_TOOL_SERVER = {
    'search_stocks': 'stock_data', 'get_stock_summary': 'stock_data', 'get_stock_performance': 'stock_data',
    'get_stock_info': 'stock_data', 'get_stock_shareholders': 'stock_data', 'get_stock_financials': 'stock_data',
    'get_risk_indicators': 'stock_data', 'get_stock_events': 'stock_data', 'get_esg_data': 'stock_data',
    'stock_highfreq_quotes': 'stock_data', 'get_stock_sections': 'stock_data',
    'get_security_sections': 'stock_data', 'get_help_info': 'stock_data', 'security_market_judge': 'stock_data',
    'bond_basic_info': 'bond_data', 'bond_market_data': 'bond_data', 'bond_financial_data': 'bond_data',
    'bond_special_data': 'bond_data', 'bond_highfreq_quotes': 'bond_data', 'market_statistics': 'bond_data',
    'search_funds': 'fund_data', 'get_fund_profile': 'fund_data', 'get_fund_market_performance': 'fund_data',
    'get_fund_ownership': 'fund_data', 'get_fund_portfolio': 'fund_data', 'get_fund_financials': 'fund_data',
    'get_fund_company_info': 'fund_data', 'fund_highfreq_quotes': 'fund_data', 'get_fund_sections': 'fund_data',
    'index_data': 'index_data', 'sector_data': 'index_data', 'index_highfreq_quotes': 'index_data',
    'search_news': 'news_data', 'search_notice': 'news_data', 'search_trending_news': 'news_data',
    'search_edb': 'edb_data', 'fetch_edb': 'edb_data', 'get_edb_data': 'edb_data',
}
IFIND_COMPAT_TOOLS = {
    'get_security_indicators': {
        'stock_data': 'get_stock_info',
        'bond_data': 'bond_market_data',
        'fund_data': 'get_fund_market_performance',
        'index_data': 'index_data',
    },
    'search_securities': {
        'stock_data': 'search_stocks',
        'bond_data': 'bond_basic_info',
        'fund_data': 'search_funds',
    },
    # Live bond host has no market_statistics; bond_basic_info returned the convertible-bond list + CSV.
    'market_statistics': {
        'bond_data': 'bond_basic_info',
    },
    # Split edb host names the tool get_edb_data while the aggregated host calls it fetch_edb.
    'fetch_edb': {
        'edb_data': 'get_edb_data',
    },
}


def resolve_mcp_call(name, servers, tool, args):
    """Pick the MCP server and compatibility tool for this provider call.

    Wind routes meta tools (market_search_tools / market_call_tool) to the
    unified `wind_tools` server while keeping legacy stock tools on `stock_data`.
    iFinD is split across stock/bond/fund/index/news/edb hosts. Gateway recipes
    still call get_security_indicators / search_securities / market_statistics
    with a market argument; those names are rewritten to the live tool on the
    matching host. Non-empty custom single-server configs keep the first entry.
    """
    servers = servers or {}
    args = dict(args or {})
    if name == 'wind' and servers:
        if tool in WIND_TOOLS_META:
            server = servers.get('wind_tools')
            if not server or not str(server.get('url') or '').strip():
                raise ValueError('尚未配置 Wind 全域工具 MCP 地址（wind_tools）')
            return server, tool, args
        server = servers.get('stock_data') or next(iter(servers.values()), None)
        if not server or not str(server.get('url') or '').strip():
            raise ValueError('尚未配置 MCP 地址')
        return server, tool, args
    if name != 'ifind' or not servers:
        server = next(iter(servers.values()), None)
        if not server or not str(server.get('url') or '').strip():
            raise ValueError('尚未配置 MCP 地址')
        return server, tool, args
    market = str(args.get('market') or '')
    server_key = IFIND_MARKET_SERVER.get(market) or IFIND_TOOL_SERVER.get(tool)
    if server_key not in servers:
        server_key = next(iter(servers))
    server = servers[server_key]
    server_url = str(server.get('url') or '').strip()
    if not server_url:
        raise ValueError('尚未配置 MCP 地址')
    # Aggregated iFinD host (`hexin-ifind-ds-mcp`) exposes get_security_indicators /
    # search_securities / market_statistics natively; only rewrite for split hosts.
    is_aggregated_ifind = server_key == 'stock_data' and server_url.rstrip('/').endswith('/hexin-ifind-ds-mcp')
    mapped = None if is_aggregated_ifind else (IFIND_COMPAT_TOOLS.get(tool) or {}).get(server_key)
    if mapped:
        tool = mapped
        args.pop('market', None)
    return server, tool, args


class Remote:
    def __init__(self,name,p,key):
        self.name=name
        self.servers=p['mcp_servers']
        self.key=key
        self.timeout=p.get('timeout_seconds',60)
        self._clients={}
        default=next(iter(self.servers.values()))
        self._bind(default)

    def _bind(self,server):
        url=str(server.get('url') or '').strip()
        if not url:raise ValueError('尚未配置 MCP 地址')
        if url not in self._clients:
            session=requests.Session()
            session.headers.update({'Content-Type':'application/json','Accept':'application/json, text/event-stream',server['auth_header']:server['auth_prefix']+self.key})
            self._clients[url]={'s':session,'seq':0}
            self.url=url;self.s=session;self.seq=0
            if self.name in config.HANDSHAKE_MCP:
                r=self.rpc('initialize',{'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'mcp-traveler','version':'0.2.0'}})
                self.s.headers['MCP-Protocol-Version']=r.get('protocolVersion','2024-11-05')
                self.rpc('notifications/initialized',{},notification=True)
            return
        state=self._clients[url]
        self.url=url;self.s=state['s'];self.seq=state['seq']

    def rpc(self,method,params,notification=False):
        self.seq+=1
        body={'jsonrpc':'2.0','method':method,'params':params}
        if not notification:body['id']=self.seq
        r=self.s.post(self.url,json=body,timeout=self.timeout)
        if r.status_code>=400:raise RuntimeError(f'MCP HTTP {r.status_code}')
        if r.headers.get('Mcp-Session-Id'):self.s.headers['Mcp-Session-Id']=r.headers['Mcp-Session-Id']
        self._clients[self.url]['seq']=self.seq
        if notification:return {}
        raw=r.content.decode('utf-8');messages=[]
        if raw.lstrip().startswith('{'):messages=[json.loads(raw)]
        else:
            for event in raw.replace('\r\n','\n').split('\n\n'):
                payload='\n'.join(line[5:].lstrip() for line in event.split('\n') if line.startswith('data:'))
                if payload:
                    try:messages.append(json.loads(payload))
                    except ValueError:continue
        msg=next((m for m in messages if m.get('id')==self.seq),None)
        if msg is None:raise RuntimeError('MCP 未返回匹配的响应')
        if msg.get('error'):raise RuntimeError('MCP 请求错误：'+str(msg['error'])[:200])
        result=msg.get('result',{})
        if result.get('isError'):raise RuntimeError('上游工具执行失败：'+str(result.get('content',''))[:200])
        return result
    def call(self,tool,args):
        server,tool,args=resolve_mcp_call(self.name,self.servers,tool,args)
        self._bind(server)
        return self.rpc('tools/call',{'name':tool,'arguments':args})

    def list_tools(self):
        tools=[];seen=set();errors=[]
        for key, server in self.servers.items():
            if not str(server.get('url') or '').strip():
                continue
            try:
                self._bind(server)
                result=self.rpc('tools/list',{})
            except Exception as exc:
                errors.append({'server': key, 'error': config.redact(str(exc))})
                continue
            for tool in result.get('tools') or []:
                name=tool.get('name')
                if name and name not in seen:
                    seen.add(name);tools.append(tool)
        if not tools and errors:
            raise RuntimeError(errors[0]['error'])
        return tools, errors


def _partial_probe_note(errors):
    parts=[f"{item['server']}：{item['error']}" for item in errors if isinstance(item, dict)]
    return '连接成功（部分失败：'+'；'.join(parts)+'）' if parts else '连接成功'


def records(df):return json.loads(df.to_json(orient='records',date_format='iso',force_ascii=False))
def compact_date(s):return s.replace('-','') if s else None

def fetch(name,q,p,key):
    if q.get('market_call'):
        from .market_provider import fetch as market_fetch
        return market_fetch(name,p,key,q['market_call'])
    if q.get('generic_call'):
        from .generic_data import fetch_remote
        return fetch_remote(name,p,key,q['generic_call'])
    if q.get('document_call'):
        from .info import fetch_document
        return fetch_document(name,p,key,q['document_call'])
    if q.get('native_call'):
        from .research import fetch_native
        return fetch_native(name,p,key,q['native_call'])
    if q.get('sdk_probe'):
        return _sdk_probe(name,q['sdk_probe'],key)
    if q.get('probe'):
        if name in config.MCP_PROVIDERS:
            tools, errors = Remote(name,p,key).list_tools()
            payload={'tools':[{'name':t['name'],'description':t.get('description',''),'inputSchema':t.get('inputSchema',{}),'annotations':t.get('annotations',{})} for t in tools]}
            if errors:
                payload['server_errors']=errors
                payload['note']=_partial_probe_note(errors)
            return payload
        if name=='tushare':
            from .tushare_client import pro_api
            df=pro_api(key).trade_cal(exchange='SSE',start_date='20251105',end_date='20251105')
            return {'rows':len(df)}
        import akshare as ak
        return {'version':ak.__version__,'note':'本地库可用；网络取数请到试查验证'}
    if name=='tushare':return tushare_fetch(q,key)
    if name=='akshare':return akshare_fetch(q)
    return remote_fetch(name,q,p,key)


def tushare_fetch(q,key):
    from .acquisition import acquire
    from .tushare_client import pro_api
    return acquire('tushare',q,sdk=pro_api(key))


def akshare_fetch(q):
    import akshare as ak
    from .acquisition import acquire
    return acquire('akshare',q,sdk=ak)


def remote_fetch(name,q,p,key):
    from .acquisition import acquire
    return acquire(name,q,remote=Remote(name,p,key))


def _sdk_probe(name, call, key):
    api_name = str(call.get('api_name') or '')
    if not api_name.isidentifier() or api_name.startswith('_'):
        raise ValueError(f'非法的 SDK 接口名：{api_name}')
    kwargs = dict(call.get('kwargs') or {})
    if name == 'tushare':
        from .tushare_client import pro_api
        pro = pro_api(key)
        fn = getattr(pro, api_name, None)
        if not callable(fn):
            raise ValueError(f'Tushare 不存在接口：{api_name}')
        df = fn(**kwargs)
        rows = records(df) if df is not None and hasattr(df, 'to_json') else []
        return {'rows': rows, 'columns': list(df.columns) if hasattr(df, 'columns') else [], 'row_count': len(rows)}
    if name == 'akshare':
        import akshare as ak
        fn = getattr(ak, api_name, None)
        if not callable(fn):
            raise ValueError(f'AKShare 不存在函数：{api_name}')
        df = fn(**kwargs)
        rows = records(df) if df is not None and hasattr(df, 'to_json') else []
        return {'rows': rows, 'columns': list(df.columns) if hasattr(df, 'columns') else [], 'row_count': len(rows)}
    raise ValueError(f'{name} 不支持 SDK 探查')
