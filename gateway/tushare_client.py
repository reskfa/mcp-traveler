"""Tushare Pro client with a known-good HTTPS base and strict HTTP errors.

tushare 1.4.x ``DataApi`` hardcodes ``http://api.waditu.com/dataapi``. That HTTP
endpoint currently returns HTTP 500 with an empty body. ``requests.Response`` is
falsy when ``ok`` is false, so ``DataApi.query()`` returns an empty DataFrame
instead of raising. Callers then treat the failure as ``shape (0, 0)`` success
and (in explorer) as a 权限/积分/Token hint.

This helper patches the name-mangled ``_DataApi__http_url`` onto
``https://api.tushare.pro/dataapi`` — the SDK appends ``/{api_name}``, so the
base must include ``/dataapi``. Do not use the bare host ``https://api.tushare.pro``:
that posts to ``/daily`` and 404s. ``https://api.waditu.com/dataapi`` also works;
the official-style tushare.pro host is the default.

``query()`` is replaced so a non-OK response, invalid JSON, or missing
``code`` / ``data`` raises instead of looking like an empty success. A genuine
HTTP 200 / ``code=0`` payload with zero ``items`` still returns an empty frame.
"""
from __future__ import annotations

import json
from typing import Any

import pandas as pd
import requests

TUSHARE_HTTP_BASE = 'https://api.tushare.pro/dataapi'
_HTTP_URL_ATTR = '_DataApi__http_url'
_TOKEN_ATTR = '_DataApi__token'
_TIMEOUT_ATTR = '_DataApi__timeout'


class TushareHttpError(RuntimeError):
    """Transport, HTTP, or envelope failure talking to Tushare. Not an empty table."""


def tushare_http_base(pro: Any) -> str:
    return str(getattr(pro, _HTTP_URL_ATTR, '') or '')


def configure_tushare_client(pro: Any, http_base: str = TUSHARE_HTTP_BASE) -> Any:
    """Force *pro* onto *http_base* and replace ``query`` with a strict implementation.

    Name-mangled ``_DataApi__http_url`` is the 1.4.x ``DataApi`` private class
    attribute. Patching the instance is enough; we do not vendor tushare.
    """
    if pro is None:
        raise TushareHttpError('Tushare client is None')
    base = str(http_base or TUSHARE_HTTP_BASE).rstrip('/')
    if not base:
        raise TushareHttpError('Tushare HTTP base is empty')
    setattr(pro, _HTTP_URL_ATTR, base)

    def query(api_name, fields='', **kwargs):
        return _strict_query(pro, api_name, fields=fields, **kwargs)

    # Instance ``query`` shadows DataApi.query. ``__getattr__`` builds
    # ``partial(self.query, api_name)``, so daily()/index_daily() follow this wrap.
    # Do not stash a private flag via getattr: DataApi.__getattr__ returns a
    # truthy partial for any unknown name.
    pro.query = query
    return pro


def pro_api(token: str, timeout: int = 30, http_base: str = TUSHARE_HTTP_BASE):
    """``ts.pro_api(token)`` then :func:`configure_tushare_client`."""
    import tushare as ts
    pro = ts.pro_api(token, timeout=timeout)
    return configure_tushare_client(pro, http_base=http_base)


def _strict_query(pro: Any, api_name: str, fields='', **kwargs):
    http_url = tushare_http_base(pro).rstrip('/')
    if not http_url:
        raise TushareHttpError('Tushare client has no HTTP base URL')
    timeout = getattr(pro, _TIMEOUT_ATTR, 30)
    token = getattr(pro, _TOKEN_ATTR, '')
    kwargs.setdefault('ts_type_name', http_url)
    req_params = {
        'api_name': api_name,
        'token': token,
        'params': kwargs,
        'fields': fields,
    }
    url = f'{http_url}/{api_name}'
    try:
        res = requests.post(url, json=req_params, timeout=timeout)
    except requests.RequestException as exc:
        raise TushareHttpError(f'Tushare HTTP 请求失败 ({api_name}): {exc}') from exc
    body = res.text if res.text is not None else ''
    if not res.ok or res.status_code >= 400:
        snippet = body.strip()[:240] or '(empty body)'
        raise TushareHttpError(f'Tushare HTTP {res.status_code} ({api_name}): {snippet}')
    if not str(body).strip():
        raise TushareHttpError(f'Tushare HTTP {res.status_code} ({api_name}): (empty body)')
    try:
        result = json.loads(body)
    except ValueError as exc:
        raise TushareHttpError(f'Tushare 返回无效 JSON ({api_name}): {body.strip()[:240]}') from exc
    if not isinstance(result, dict):
        raise TushareHttpError(f'Tushare 返回非对象 JSON ({api_name})')
    if 'code' not in result:
        raise TushareHttpError(f'Tushare 响应缺少 code ({api_name})')
    if result['code'] != 0:
        raise Exception(result.get('msg') or f"Tushare code={result['code']}")
    data = result.get('data')
    if not isinstance(data, dict) or 'fields' not in data or 'items' not in data:
        raise TushareHttpError(f'Tushare 响应缺少 data.fields/items ({api_name})')
    columns = data['fields']
    items = data['items']
    if items is None:
        raise TushareHttpError(f'Tushare 响应 data.items 为空值 ({api_name})')
    return pd.DataFrame(items, columns=columns)
