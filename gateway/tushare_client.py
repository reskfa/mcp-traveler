"""Tushare Pro client with HTTPS-first failover and strict HTTP errors.

tushare 1.4.x ``DataApi`` hardcodes ``http://api.waditu.com/dataapi``. On some
hosts that HTTP endpoint returns HTTP 500 with an empty body; ``query()`` then
treats the falsy ``requests.Response`` as an empty DataFrame. Other machines
still reach waditu successfully. Official HTTPS
``https://api.tushare.pro/dataapi`` is tried first so a box that only fails on
waditu does not pay a guaranteed 500 on every call.

Both bases keep the ``/dataapi`` suffix because the SDK appends ``/{api_name}``.
Do not use the bare host ``https://api.tushare.pro``: that posts to ``/daily``
and 404s.

``query()`` is replaced so a non-OK response, invalid JSON, or missing
``code`` / ``data`` is never an empty success. Transport / non-OK HTTP failures
retry the other base once. If both fail, the error names both attempts. A
genuine HTTP 200 / ``code=0`` payload with zero ``items`` still returns an
empty frame and does not fall over.
"""
from __future__ import annotations

import json
from typing import Any

import pandas as pd
import requests

TUSHARE_HTTP_BASES = (
    'https://api.tushare.pro/dataapi',
    'http://api.waditu.com/dataapi',
)
TUSHARE_HTTP_BASE = TUSHARE_HTTP_BASES[0]
_HTTP_URL_ATTR = '_DataApi__http_url'
_TOKEN_ATTR = '_DataApi__token'
_TIMEOUT_ATTR = '_DataApi__timeout'
_BASES_ATTR = '_mcp_traveler_http_bases'


class TushareHttpError(RuntimeError):
    """Transport, HTTP, or envelope failure talking to Tushare. Not an empty table."""


def tushare_http_base(pro: Any) -> str:
    return str(getattr(pro, _HTTP_URL_ATTR, '') or '')


def tushare_http_bases(pro: Any) -> tuple[str, ...]:
    stored = pro.__dict__.get(_BASES_ATTR) if getattr(pro, '__dict__', None) is not None else None
    if stored:
        return tuple(stored)
    primary = tushare_http_base(pro).rstrip('/')
    return (primary,) if primary else TUSHARE_HTTP_BASES


def configure_tushare_client(pro: Any, http_base: str | None = None,
                             http_bases: tuple[str, ...] | list[str] | None = None) -> Any:
    """Install both DataApi bases (HTTPS first) and a strict ``query`` wrap.

    Name-mangled ``_DataApi__http_url`` is the 1.4.x private class attribute;
    it is set to the preferred (first) base. Bases are stored on ``__dict__``
    so ``DataApi.__getattr__`` cannot swallow the list.
    """
    if pro is None:
        raise TushareHttpError('Tushare client is None')
    bases = _normalize_bases(http_base=http_base, http_bases=http_bases)
    setattr(pro, _HTTP_URL_ATTR, bases[0])
    pro.__dict__[_BASES_ATTR] = bases

    def query(api_name, fields='', **kwargs):
        return _strict_query(pro, api_name, fields=fields, **kwargs)

    # Instance ``query`` shadows DataApi.query. ``__getattr__`` builds
    # ``partial(self.query, api_name)``, so daily()/index_daily() follow this wrap.
    pro.query = query
    return pro


def pro_api(token: str, timeout: int = 30, http_base: str | None = None,
            http_bases: tuple[str, ...] | list[str] | None = None):
    """``ts.pro_api(token)`` then :func:`configure_tushare_client`."""
    import tushare as ts
    pro = ts.pro_api(token, timeout=timeout)
    return configure_tushare_client(pro, http_base=http_base, http_bases=http_bases)


def _normalize_bases(http_base: str | None = None,
                     http_bases: tuple[str, ...] | list[str] | None = None) -> tuple[str, ...]:
    if http_bases:
        raw = list(http_bases)
    elif http_base:
        preferred = str(http_base).rstrip('/')
        raw = [preferred, *(b for b in TUSHARE_HTTP_BASES if b != preferred)]
    else:
        raw = list(TUSHARE_HTTP_BASES)
    out: list[str] = []
    for item in raw:
        base = str(item or '').rstrip('/')
        if base and base not in out:
            out.append(base)
    if not out:
        raise TushareHttpError('Tushare HTTP base is empty')
    return tuple(out)


def _strict_query(pro: Any, api_name: str, fields='', **kwargs):
    bases = tushare_http_bases(pro)
    errors: list[str] = []
    last_http_error: TushareHttpError | None = None
    for index, base in enumerate(bases):
        try:
            return _query_once(pro, api_name, fields=fields, http_url=base, kwargs=kwargs)
        except TushareHttpError as exc:
            last_http_error = exc
            errors.append(f'{base}: {exc}')
            if index < len(bases) - 1:
                continue
            break
    if len(errors) > 1:
        raise TushareHttpError(
            f'Tushare {api_name} failed on all bases (' + '; '.join(errors) + ')'
        )
    if last_http_error is not None:
        raise last_http_error
    raise TushareHttpError(f'Tushare {api_name} failed with no HTTP base')


def _query_once(pro: Any, api_name: str, fields, http_url: str, kwargs: dict):
    timeout = getattr(pro, _TIMEOUT_ATTR, 30)
    token = getattr(pro, _TOKEN_ATTR, '')
    params = dict(kwargs)
    params.setdefault('ts_type_name', http_url)
    req_params = {
        'api_name': api_name,
        'token': token,
        'params': params,
        'fields': fields,
    }
    url = f'{http_url}/{api_name}'
    try:
        res = requests.post(url, json=req_params, timeout=timeout)
    except requests.RequestException as exc:
        raise TushareHttpError(f'Tushare HTTP 请求失败 ({api_name} @ {http_url}): {exc}') from exc
    body = res.text if res.text is not None else ''
    if not res.ok or res.status_code >= 400:
        snippet = body.strip()[:240] or '(empty body)'
        raise TushareHttpError(f'Tushare HTTP {res.status_code} ({api_name} @ {http_url}): {snippet}')
    if not str(body).strip():
        raise TushareHttpError(f'Tushare HTTP {res.status_code} ({api_name} @ {http_url}): (empty body)')
    try:
        result = json.loads(body)
    except ValueError as exc:
        raise TushareHttpError(
            f'Tushare 返回无效 JSON ({api_name} @ {http_url}): {body.strip()[:240]}'
        ) from exc
    if not isinstance(result, dict):
        raise TushareHttpError(f'Tushare 返回非对象 JSON ({api_name} @ {http_url})')
    if 'code' not in result:
        raise TushareHttpError(f'Tushare 响应缺少 code ({api_name} @ {http_url})')
    if result['code'] != 0:
        raise Exception(result.get('msg') or f"Tushare code={result['code']}")
    data = result.get('data')
    if not isinstance(data, dict) or 'fields' not in data or 'items' not in data:
        raise TushareHttpError(f'Tushare 响应缺少 data.fields/items ({api_name} @ {http_url})')
    columns = data['fields']
    items = data['items']
    if items is None:
        raise TushareHttpError(f'Tushare 响应 data.items 为空值 ({api_name} @ {http_url})')
    return pd.DataFrame(items, columns=columns)
