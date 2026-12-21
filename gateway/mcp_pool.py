"""In-process async HTTP MCP client pool with persistent keep-alive and session reuse.

Replaces per-request subprocess spawning + repeated MCP initialize handshakes for
HTTP MCP providers (choice / wind / ifind / tdx) on generic_call, document_call
and probe paths.
Entries are keyed by (loop_id, provider, url, key_tag) so pytest's multiple
asyncio.run() loops never collide on a closed loop.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

import httpx

from . import config

_SESSION_ERROR_RE = re.compile(r'session|not\s+initialized|invalid\s+mcp|expired', re.I)


def _key_tag(key: str) -> str:
    return hashlib.sha256((key or '').encode('utf-8')).hexdigest()[:12]


def _parse_mcp_response(raw_bytes: bytes, seq_id: int) -> dict[str, Any]:
    raw = raw_bytes.decode('utf-8', errors='replace')
    messages: list[dict[str, Any]] = []
    if raw.lstrip().startswith('{'):
        messages = [json.loads(raw)]
    else:
        for event in raw.replace('\r\n', '\n').split('\n\n'):
            payload = '\n'.join(
                line[5:].lstrip()
                for line in event.split('\n')
                if line.startswith('data:')
            )
            if payload:
                try:
                    messages.append(json.loads(payload))
                except ValueError:
                    continue
    msg = next((m for m in messages if isinstance(m, dict) and m.get('id') == seq_id), None)
    if msg is None:
        raise RuntimeError('MCP 未返回匹配的响应')
    if msg.get('error'):
        raise RuntimeError('MCP 请求错误：' + str(msg['error'])[:200])
    result = msg.get('result', {})
    if isinstance(result, dict) and result.get('isError'):
        raise RuntimeError('上游工具执行失败：' + str(result.get('content', ''))[:200])
    return result


class _PooledRemote:
    def __init__(self, name: str, url: str, auth_header: str, auth_value: str, default_timeout: float):
        self.name = name
        self.url = url
        self.default_timeout = float(default_timeout or 60)
        self.base_headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
            auth_header: auth_value,
        }
        self.client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12, keepalive_expiry=120.0),
            timeout=httpx.Timeout(self.default_timeout, connect=15.0),
        )
        self._lock = asyncio.Lock()
        self._seq = 0
        self._initialized = False
        self._session_id: str | None = None
        self._protocol_version: str | None = None

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _headers(self) -> dict[str, str]:
        h = dict(self.base_headers)
        if self._session_id:
            h['Mcp-Session-Id'] = self._session_id
        if self._protocol_version:
            h['MCP-Protocol-Version'] = self._protocol_version
        return h

    def _reset_session(self) -> None:
        self._initialized = False
        self._session_id = None
        self._protocol_version = None

    async def _raw_rpc(self, method: str, params: dict[str, Any], *, timeout: float, notification: bool = False) -> dict[str, Any]:
        seq = self._next_seq()
        body: dict[str, Any] = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if not notification:
            body['id'] = seq
        resp = await self.client.post(
            self.url,
            headers=self._headers(),
            json=body,
            timeout=httpx.Timeout(timeout, connect=min(15.0, float(timeout))),
        )
        if resp.headers.get('Mcp-Session-Id'):
            self._session_id = resp.headers['Mcp-Session-Id']
        if resp.status_code >= 400:
            snippet = (resp.text or '').strip()[:200]
            detail = f'MCP HTTP {resp.status_code}' + (f': {snippet}' if snippet else '')
            raise _HttpRpcError(resp.status_code, detail)
        if notification:
            return {}
        return _parse_mcp_response(resp.content, seq)

    async def ensure_handshake(self, timeout: float) -> None:
        if self.name not in config.HANDSHAKE_MCP or self._initialized:
            return
        async with self._lock:
            if self._initialized:
                return
            r = await self._raw_rpc(
                'initialize',
                {
                    'protocolVersion': '2024-11-05',
                    'capabilities': {},
                    'clientInfo': {'name': 'mcp-traveler', 'version': '0.2.0'},
                },
                timeout=min(20.0, float(timeout)),
            )
            self._protocol_version = r.get('protocolVersion', '2024-11-05') if isinstance(r, dict) else '2024-11-05'
            await self._raw_rpc('notifications/initialized', {}, timeout=min(15.0, float(timeout)), notification=True)
            self._initialized = True

    async def rpc(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        await self.ensure_handshake(timeout)
        try:
            return await self._raw_rpc(method, params, timeout=timeout)
        except _HttpRpcError as exc:
            if self.name in config.HANDSHAKE_MCP and exc.status_code in (400, 401, 404, 410):
                async with self._lock:
                    self._reset_session()
                await self.ensure_handshake(timeout)
                return await self._raw_rpc(method, params, timeout=timeout)
            raise RuntimeError(str(exc)) from exc
        except RuntimeError as exc:
            if self.name in config.HANDSHAKE_MCP and _SESSION_ERROR_RE.search(str(exc)):
                async with self._lock:
                    self._reset_session()
                await self.ensure_handshake(timeout)
                return await self._raw_rpc(method, params, timeout=timeout)
            raise

    async def aclose(self) -> None:
        await self.client.aclose()


class _HttpRpcError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


_POOL: dict[tuple[int, str, str, str], _PooledRemote] = {}


def _get_remote(name: str, server: dict[str, Any], key: str, default_timeout: float) -> _PooledRemote:
    url = str(server.get('url') or '').strip()
    if not url:
        raise ValueError('尚未配置 MCP 地址')
    loop_id = id(asyncio.get_running_loop())
    cache_key = (loop_id, name, url, _key_tag(key))
    entry = _POOL.get(cache_key)
    if entry is None or entry.client.is_closed:
        auth_header = server.get('auth_header') or 'Authorization'
        auth_prefix = server.get('auth_prefix') or ''
        entry = _PooledRemote(name, url, auth_header, auth_prefix + key, default_timeout)
        _POOL[cache_key] = entry
    return entry


def _compact_tool(tool: dict[str, Any]) -> dict[str, Any]:
    return {
        'name': tool['name'],
        'description': tool.get('description', ''),
        'inputSchema': tool.get('inputSchema', {}),
        'annotations': tool.get('annotations', {}),
    }


async def invoke_mcp_fast(name: str, query: dict[str, Any], timeout: float) -> Any:
    """Execute generic_call, document_call or probe for an HTTP MCP provider via the persistent async pool."""
    from .providers import resolve_mcp_call

    p = config.load()['providers'][name]
    key = config.secrets().get(config.KEYS.get(name, ''), '')
    servers = p.get('mcp_servers') or {}
    if not servers:
        raise ValueError('尚未配置 MCP 地址')

    async def _run():
        call = query.get('generic_call') or query.get('document_call') or query.get('native_call')
        if call:
            if query.get('document_call'):
                from .info import is_document_tool
                if not is_document_tool(call.get('tool')):
                    raise ValueError('只能执行已发现的资讯/公告/研报只读工具')
            if query.get('native_call'):
                from .research import assert_native_tool_allowed
                assert_native_tool_allowed(name, call.get('tool'), call.get('arguments'))
            server, tool, args = resolve_mcp_call(name, servers, call.get('tool'), call.get('arguments'))
            remote = _get_remote(name, server, key, p.get('timeout_seconds', 60))
            return await remote.rpc('tools/call', {'name': tool, 'arguments': args}, timeout=timeout)
        if query.get('probe'):
            tools = []
            seen = set()
            errors = []
            for server_key, server in servers.items():
                if not str(server.get('url') or '').strip():
                    continue
                try:
                    remote = _get_remote(name, server, key, p.get('timeout_seconds', 60))
                    result = await remote.rpc('tools/list', {}, timeout=timeout)
                except Exception as exc:
                    errors.append({'server': server_key, 'error': config.redact(str(exc))})
                    continue
                for tool in result.get('tools') or []:
                    tool_name = tool.get('name')
                    if tool_name and tool_name not in seen:
                        seen.add(tool_name)
                        tools.append(_compact_tool(tool))
            if not tools and errors:
                raise RuntimeError(errors[0]['error'])
            payload = {'tools': tools}
            if errors:
                from .providers import _partial_probe_note
                payload['server_errors'] = errors
                payload['note'] = _partial_probe_note(errors)
            return payload
        raise ValueError(f'Unsupported fast MCP query keys: {list(query)}')

    return await asyncio.wait_for(_run(), timeout=timeout)


async def close_all() -> None:
    """Close all pooled httpx clients (called on FastAPI shutdown)."""
    entries = list(_POOL.values())
    _POOL.clear()
    for entry in entries:
        try:
            await entry.aclose()
        except Exception:
            pass
