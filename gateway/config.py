import json
import os
import tempfile
import threading
from pathlib import Path
from dotenv import dotenv_values

ROOT = Path(os.environ.get('MCP_TRAVELER_HOME', Path(__file__).resolve().parents[1]))
PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOCK = threading.RLock()
PROVIDERS = ['tushare', 'akshare', 'wind', 'ifind', 'tdx', 'choice']
MCP_PROVIDERS = ['wind', 'ifind', 'tdx', 'choice']
HANDSHAKE_MCP = ['tdx', 'choice']
KEYS = {'tushare': 'TUSHARE_TOKEN', 'wind': 'WIND_API_KEY', 'ifind': 'IFIND_API_KEY', 'tdx': 'TDX_API_KEY', 'choice': 'CHOICE_MX_KEY'}
EXTENSION_PROVIDERS = ['htbr', 'efund', 'yingmi']
EXTENSION_KEYS = {'htbr': 'HTBR_API_KEY', 'efund': 'EFUND_API_KEY', 'yingmi': 'YINGMI_API_KEY'}
EXTENSION_META = {
    'htbr': {
        'label': '华泰柏瑞 ETF Skill',
        'short': 'HT',
        'official_url': 'https://esa.huatai-pb.com/',
        'base_url': 'https://esa.huatai-pb.com/api/v1',
        'env_key': 'HTBR_API_KEY',
        'description': '聚源底层 67 个公募/ETF 接口：历史与最新 PCF 申赎清单、ETF 分层资金流与资金报表、融资融券、多周期风险收益与同类排名、持仓估值。',
    },
    'efund': {
        'label': '易方达 Index-Hub v3',
        'short': 'EF',
        'official_url': 'https://www.etf.com.cn/',
        'base_url': 'https://www.etf.com.cn/api/etf-api-service',
        'env_key': 'EFUND_API_KEY',
        'description': '覆盖 ETF / 指数 / 场外指数基金 40+ 接口：股票反查 ETF 持仓、多因子 ETF 筛选、批量深度档案与重仓股、指数估值与股息率历史。',
    },
    'yingmi': {
        'label': '盈米基金 MCP（且慢）',
        'short': 'YM',
        'official_url': 'https://ai.yingmi.com/',
        'base_url': 'https://stargate.yingmi.com/mcp/v2',
        'env_key': 'YINGMI_API_KEY',
        'description': '云托管 MCP Streamable HTTP 71 个财富管理与投研工具：市场温度计、基金诊断与 Brinson/Campisi 归因、组合诊断/回测/相关性/蒙特卡洛、投顾策略、财经资讯与基金经理观点。',
    },
}
OFFICIAL = {
    'tushare': 'https://tushare.pro/user/token',
    'akshare': 'https://akshare.akfamily.xyz/',
    'wind': 'https://market.windalice.com/#/user/overview',
    'ifind': 'https://mcp.51ifind.com/',
    'tdx': 'https://vip.tdx.com.cn/site/app/pc-mall/main.html#/aiKey',
    'choice': 'https://choice.eastmoney.com/mcp/case',
}

def account_sessions_dir():
    return ROOT / 'local/account_sessions'

def browser_profiles_dir():
    return ROOT / 'local/browser_sessions'

def atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def write_json(path, value):
    atomic(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')

def example_config():
    """Tracked project defaults. Independent of MCP_TRAVELER_HOME / config.ROOT."""
    return json.loads((PROJECT_ROOT / 'config.example.json').read_text())


def _copy_mcp_server(src):
    return {field: src[field] for field in ('url', 'auth_header', 'auth_prefix') if field in src}


def _fill_empty_mcp_from_example(c):
    """Copy URL and auth from config.example.json only when the local URL is empty.

    Missing mcp_servers keys (for example iFinD bond/fund after a stock-only local
    config) are added from the project default. Non-empty URLs are never replaced.
    """
    defaults = example_config().get('providers', {})
    for name, p in c.get('providers', {}).items():
        if not isinstance(p, dict):
            continue
        default_servers = (defaults.get(name) or {}).get('mcp_servers') or {}
        if not isinstance(default_servers, dict) or not default_servers:
            continue
        servers = p.get('mcp_servers')
        if not isinstance(servers, dict):
            continue
        for key, src in default_servers.items():
            if not isinstance(src, dict) or not str(src.get('url') or '').strip():
                continue
            current = servers.get(key)
            if not isinstance(current, dict):
                servers[key] = _copy_mcp_server(src)
                continue
            if str(current.get('url') or '').strip():
                continue
            current['url'] = src['url']
            if 'auth_header' in src:
                current['auth_header'] = src['auth_header']
            if 'auth_prefix' in src:
                current['auth_prefix'] = src['auth_prefix']
    return c


def load():
    c=json.loads((ROOT / 'config.json').read_text())
    _fill_empty_mcp_from_example(c)
    if 'global_route' not in c:
        c['global_route']=list(c['routes']['valuations'])
        c['route_overrides']={k:v for k,v in c['routes'].items() if v!=c['global_route']}
    c['routes']={k:c.get('route_overrides',{}).get(k,c['global_route']) for k in ['daily_prices','valuations','financials','technical_indicators','basic_info','cb_basic','cb_daily','cb_clauses','etf_basic','etf_daily']}
    c['market']={'batch_size':50,'max_concurrency':4,'per_provider_concurrency':2,'min_request_interval_seconds':0.25,'max_elapsed_seconds':900,'explicit_symbols_max_elapsed_seconds':90,'max_symbols':10000,'max_symbol_days':250000,'panel_route':['tushare','choice','ifind','tdx','wind','akshare'],**c.get('market',{})}
    return c

def secrets():
    """Read .env, then fill known provider keys from the process environment if the file is empty.

    Cloud/runtime secrets are often injected as env vars without being written to disk.
    Never log or persist those values from this helper.
    """
    out = {k: v or '' for k, v in dotenv_values(ROOT / '.env').items()}
    wanted = set(KEYS.values()) | set(EXTENSION_KEYS.values())
    for key in wanted:
        file_val = str(out.get(key) or '').strip()
        if file_val and '填写' not in file_val:
            continue
        env_val = str(os.environ.get(key) or '').strip()
        if env_val and '填写' not in env_val:
            out[key] = env_val
    return out

def _session_secret_values():
    values = []
    folder = account_sessions_dir()
    if not folder.exists():
        return values
    for path in folder.glob('*.json'):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for k in ('session_id', 'token', 'cookie_header'):
            v = data.get(k)
            if isinstance(v, str) and len(v) >= 8:
                values.append(v)
        headers = data.get('headers')
        if isinstance(headers, dict):
            for v in headers.values():
                if isinstance(v, str) and len(v) >= 8:
                    values.append(v)
        cookies = data.get('cookies')
        if isinstance(cookies, dict):
            for v in cookies.values():
                if isinstance(v, str) and len(v) >= 8:
                    values.append(v)
    return values

def redact(value):
    text = json.dumps(value, ensure_ascii=False, default=str)
    for secret in list(secrets().values()) + _session_secret_values():
        if secret: text = text.replace(secret, '[REDACTED]')
    return json.loads(text)

def public():
    c = load()
    keys = secrets()
    for name, p in c['providers'].items():
        key = keys.get(KEYS.get(name, ''), '')
        p['configured'] = name == 'akshare' or bool(key and '填写' not in key)
        p['key_hint'] = ('••••' + key[-4:]) if p['configured'] and key else ''
        p['official_url'] = OFFICIAL.get(name, '')
    c['extensions'] = {}
    for name in EXTENSION_PROVIDERS:
        meta = dict(EXTENSION_META[name])
        key = keys.get(EXTENSION_KEYS[name], '')
        meta['configured'] = bool(key and '填写' not in key)
        meta['key_hint'] = ('••••' + key[-4:]) if meta['configured'] and key else ''
        c['extensions'][name] = meta
    return redact(c)


def save_extension_key(name, key):
    if name not in EXTENSION_KEYS:
        raise ValueError(f'未知扩展源：{name}')
    key = str(key or '').strip()
    if not key:
        raise ValueError('密钥不能为空')
    if '\n' in key or '\r' in key:
        raise ValueError('密钥不能包含换行')
    with LOCK:
        lines = (ROOT / '.env').read_text().splitlines() if (ROOT / '.env').exists() else []
        prefix = EXTENSION_KEYS[name] + '='
        replacement = prefix + "'" + key.replace('\\', '\\\\').replace("'", "\\'") + "'"
        found = False
        for i, line in enumerate(lines):
            if line.strip().startswith(prefix):
                lines[i] = replacement
                found = True
        if not found:
            lines.append(replacement)
        atomic(ROOT / '.env', '\n'.join(lines) + '\n')
    return public()

def save_provider(name, patch):
    from urllib.parse import urlsplit
    with LOCK:
        c = load()
        p = c['providers'][name]
        if 'enabled' in patch: p['enabled'] = bool(patch['enabled'])
        if 'timeout_seconds' in patch:
            p['timeout_seconds'] = max(5, min(180, int(patch['timeout_seconds'])))
        if 'url' in patch and 'mcp_servers' in p:
            u = patch['url'].strip()
            if u and urlsplit(u).scheme != 'https': raise ValueError('上游 MCP 地址须使用 HTTPS')
            server = next(iter(p['mcp_servers'].values()))
            server['url'] = u
            for field in ['auth_header', 'auth_prefix']:
                if field in patch:
                    if '\n' in patch[field] or '\r' in patch[field]: raise ValueError('请求头不能包含换行')
                    server[field] = patch[field]
        if patch.get('key') and name in KEYS:
            key = patch['key'].strip()
            if '\n' in key or '\r' in key: raise ValueError('密钥不能包含换行')
            # Preserve comments and unrelated variables, replace only the selected key.
            lines = (ROOT / '.env').read_text().splitlines() if (ROOT / '.env').exists() else []
            prefix = KEYS[name] + '='
            replacement = prefix + "'" + key.replace('\\', '\\\\').replace("'", "\\'") + "'"
            found = False
            for i, line in enumerate(lines):
                if line.strip().startswith(prefix): lines[i] = replacement; found = True
            if not found: lines.append(replacement)
            atomic(ROOT / '.env', '\n'.join(lines) + '\n')
        write_json(ROOT / 'config.json', c)
    return public()

def save_routes(routes):
    with LOCK:
        c = load()
        def valid(order):
            return isinstance(order,list) and bool(order) and all(isinstance(n,str) for n in order) and len(order)==len(set(order)) and not set(order)-set(PROVIDERS)
        if 'global_route' in routes:
            order=routes['global_route'];overrides=routes.get('route_overrides',{})
            if not valid(order) or not isinstance(overrides,dict) or any(k not in c['routes'] or not valid(v) for k,v in overrides.items()):raise ValueError('来源顺序无效')
            c['global_route']=order;c['route_overrides']=overrides
        else:
            for category,order in routes.items():
                if category not in c['routes'] or not valid(order):raise ValueError('路由类别或来源顺序无效')
                c['route_overrides'][category]=order
        c['routes']={k:c['route_overrides'].get(k,c['global_route']) for k in c['routes']}
        write_json(ROOT / 'config.json', c)
    return public()

def status():
    p = ROOT / 'local/account_status.json'
    return json.loads(p.read_text()) if p.exists() else {'schema_version': 1, 'providers': {}}

def update_status(name, patch):
    with LOCK:
        s = status()
        s.setdefault('providers', {}).setdefault(name, {}).update(patch)
        write_json(ROOT / 'local/account_status.json', s)
    return s
