"""Workspace-scoped, read-only OpenSEO adapter for MIA Marketing.

API keys are verified against OpenSEO, encrypted in the existing private source
store, and never returned to the browser. Paid lookups are estimate-only here:
paid keyword research remains disabled in this adapter until a separately approved
spend workflow is implemented.
"""
from contextlib import contextmanager
import json
import os
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

SOURCE = 'openseo'
ACCOUNT = 'account'
DEFAULT_MCP_URL = 'https://app.openseo.so/mcp'
MCP_PROTOCOL_VERSION = '2025-03-26'


class ConnectInput(BaseModel):
    api_key: str = Field(min_length=12, max_length=512)


class KeywordEstimateInput(BaseModel):
    keyword: str = Field(min_length=2, max_length=100)
    limit: int = Field(default=150, ge=1, le=150)



@contextmanager
def _client():
    with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
        yield client


def _mcp_url():
    raw = os.getenv('MI_OPENSEO_MCP_URL', DEFAULT_MCP_URL).strip()
    parsed = urlsplit(raw)
    if (parsed.scheme != 'https' or parsed.hostname != 'app.openseo.so'
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path != '/mcp'):
        raise HTTPException(503, 'OpenSEO MCP endpoint is not configured safely')
    return raw


def _rpc_data(response):
    content_type = response.headers.get('content-type', '').lower()
    if 'text/event-stream' in content_type:
        payloads = []
        for line in response.text.splitlines():
            if line.startswith('data:'):
                raw = line[5:].strip()
                if raw and raw != '[DONE]':
                    try:
                        payloads.append(json.loads(raw))
                    except ValueError:
                        continue
        if not payloads:
            raise HTTPException(502, 'OpenSEO returned an invalid MCP response')
        return payloads[-1]
    try:
        return response.json()
    except ValueError:
        raise HTTPException(502, 'OpenSEO returned an invalid MCP response') from None


def _post_rpc(client, api_key, message, session_id=None, protocol=None):
    headers = {
        'Authorization': 'Bearer ' + api_key,
        'Accept': 'application/json, text/event-stream',
        'Content-Type': 'application/json',
    }
    if session_id:
        headers['MCP-Session-Id'] = session_id
    if protocol:
        headers['MCP-Protocol-Version'] = protocol
    try:
        response = client.post(_mcp_url(), headers=headers, json=message)
    except httpx.HTTPError:
        raise HTTPException(502, 'OpenSEO MCP service is unavailable') from None
    if response.status_code in (401, 403):
        raise HTTPException(422, 'OpenSEO rejected the API key')
    if response.status_code not in (200, 202):
        raise HTTPException(502, 'OpenSEO MCP request failed')
    return response


def _mcp_call(client, api_key, tool_name, arguments):
    initialized = _post_rpc(client, api_key, {
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {
            'protocolVersion': MCP_PROTOCOL_VERSION,
            'capabilities': {},
            'clientInfo': {'name': 'MIA Marketing', 'version': '1.0.0'},
        },
    })
    init_result = _rpc_data(initialized)
    if init_result.get('error'):
        raise HTTPException(502, 'OpenSEO MCP initialization failed')
    result = init_result.get('result') or {}
    protocol = result.get('protocolVersion') or MCP_PROTOCOL_VERSION
    session_id = initialized.headers.get('MCP-Session-Id')
    _post_rpc(client, api_key, {
        'jsonrpc': '2.0', 'method': 'notifications/initialized', 'params': {},
    }, session_id, protocol)
    response = _post_rpc(client, api_key, {
        'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
        'params': {'name': tool_name, 'arguments': arguments},
    }, session_id, protocol)
    envelope = _rpc_data(response)
    if envelope.get('error'):
        raise HTTPException(502, 'OpenSEO MCP tool call failed')
    result = envelope.get('result') or {}
    if result.get('isError'):
        raise HTTPException(502, 'OpenSEO could not complete the requested check')
    structured = result.get('structuredContent')
    if isinstance(structured, dict):
        return structured
    blocks = result.get('content') or []
    for block in blocks:
        if block.get('type') == 'text' and isinstance(block.get('text'), str):
            try:
                parsed = json.loads(block['text'])
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return {'content': blocks}


def _label(workspace):
    return f'{workspace}:{SOURCE}:{ACCOUNT}:v1'


def _credential(workspace, store, reveal):
    with store() as conn:
        row = conn.execute(
            'SELECT credential FROM connections WHERE workspace=? AND source=? AND property_id=?',
            (str(workspace), SOURCE, ACCOUNT),
        ).fetchone()
    if not row:
        raise HTTPException(404, 'OpenSEO is not connected')
    try:
        return reveal(row[0], _label(workspace))
    except Exception:
        raise HTTPException(503, 'OpenSEO connection is unavailable') from None



def _projects(data):
    rows = data.get('projects', []) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise HTTPException(502, 'OpenSEO returned an invalid project list')
    result = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
            continue
        result.append({
            'id': row['id'],
            'name': str(row.get('name') or 'Untitled project')[:120],
            'domain': row.get('domain') if isinstance(row.get('domain'), str) else None,
            'location': row.get('locationName') if isinstance(row.get('locationName'), str) else None,
            'language': row.get('languageCode') if isinstance(row.get('languageCode'), str) else None,
        })
    return result


def register(router: APIRouter, current_user, origin, require_manager, store, protect, reveal, live_tools=None):
    def saved_key(workspace):
        return _credential(workspace, store, reveal)

    @router.get('/v1/workspaces/{workspace}/open-seo')
    def status(workspace: UUID, user=Depends(current_user)):
        require_manager(workspace, user)
        with store() as conn:
            row = conn.execute(
                'SELECT name FROM connections WHERE workspace=? AND source=? AND property_id=?',
                (str(workspace), SOURCE, ACCOUNT),
            ).fetchone()
        return {'connected': bool(row), 'account': row[0] if row else None}

    @router.post('/v1/workspaces/{workspace}/open-seo/connect')
    def connect(workspace: UUID, payload: ConnectInput, request: Request,
                user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        key = payload.api_key.strip()
        if key != payload.api_key or not key.startswith('oseo_') or key.startswith('oseo_at_'):
            raise HTTPException(422, 'Enter an OpenSEO API key')
        with _client() as client:
            try:
                data = _mcp_call(client, key, 'whoami', {})
                projects_data = _mcp_call(client, key, 'list_projects', {})
                _projects(projects_data)
            except HTTPException as exc:
                if exc.status_code == 502:
                    raise HTTPException(422, 'OpenSEO could not verify this API key') from None
                raise
        label = data.get('userEmail') or data.get('email') or 'OpenSEO account'
        encrypted = protect(key, _label(workspace))
        with store() as conn:
            conn.execute(
                '''INSERT INTO connections(workspace,source,property_id,name,credential)
                   VALUES (?,?,?,?,?) ON CONFLICT(workspace,source,property_id)
                   DO UPDATE SET name=excluded.name,credential=excluded.credential''',
                (str(workspace), SOURCE, ACCOUNT, str(label)[:200], encrypted),
            )
        return {'connected': True, 'account': str(label)[:200]}

    @router.delete('/v1/workspaces/{workspace}/open-seo/connect')
    def disconnect(workspace: UUID, request: Request, user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        with store() as conn:
            removed = conn.execute(
                'DELETE FROM connections WHERE workspace=? AND source=? AND property_id=? RETURNING property_id',
                (str(workspace), SOURCE, ACCOUNT),
            ).fetchone()
        if not removed:
            raise HTTPException(404, 'OpenSEO is not connected')
        return {'disconnected': True}

    @router.get('/v1/workspaces/{workspace}/open-seo/projects')
    def list_projects(workspace: UUID, user=Depends(current_user)):
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            data = _mcp_call(client, key, 'list_projects', {})
        return {'projects': _projects(data)}

    @router.get('/v1/workspaces/{workspace}/open-seo/projects/{project_id}/search-performance')
    def search_performance(workspace: UUID, project_id: UUID,
                           date_range: Literal['last_7_days', 'last_28_days', 'last_3_months'] = 'last_28_days',
                           device: Literal['mobile', 'desktop'] | None = None,
                           user=Depends(current_user)):
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            projects_data = _mcp_call(client, key, 'list_projects', {})
            if str(project_id) not in {item['id'] for item in _projects(projects_data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            filters = [{'dimension': 'device', 'expression': device}] if device else []
            data = _mcp_call(client, key, 'get_search_console_performance',
                             {'projectId': str(project_id), 'dateRange': {
                                 'last_7_days': 'last_7_days', 'last_28_days': 'last_28_days',
                                 'last_3_months': 'last_3_months'
                             }[date_range], 'dimensions': ['query'], 'filters': filters})
        return {'project_id': str(project_id), 'data': {'keywords': data.get('rows', []), 'total': data.get('rowCount', 0)}}

    @router.get('/v1/workspaces/{workspace}/open-seo/projects/{project_id}/saved-keywords')
    def saved_keywords(workspace: UUID, project_id: UUID,
                       limit: int = Query(default=100, ge=1, le=500),
                       offset: int = Query(default=0, ge=0, le=100000),
                       user=Depends(current_user)):
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            projects_data = _mcp_call(client, key, 'list_projects', {})
            if str(project_id) not in {item['id'] for item in _projects(projects_data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            data = _mcp_call(client, key, 'list_saved_keywords',
                         {'projectId': str(project_id), 'limit': 50 if limit <= 50 else (100 if limit <= 100 else 250)})
        return {'project_id': str(project_id), 'data': {'keywords': data.get('rows', []), 'total': data.get('totalCount', 0)}}

    def tool_projects(workspace, user):
        require_manager(UUID(workspace), {'id': user})
        key = saved_key(workspace)
        with _client() as client:
            data = _mcp_call(client, key, 'list_projects', {})
        return {'projects': _projects(data)}

    def tool_search_performance(workspace, user, project_id, date_range='last_28_days'):
        require_manager(UUID(workspace), {'id': user})
        try:
            project = UUID(str(project_id))
        except (TypeError, ValueError):
            raise HTTPException(404, 'OpenSEO project not available') from None
        key = saved_key(workspace)
        with _client() as client:
            data = _mcp_call(client, key, 'list_projects', {})
            if str(project) not in {item['id'] for item in _projects(data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            result = _mcp_call(client, key, 'get_search_console_performance',
                               {'projectId': str(project), 'dateRange': date_range, 'dimensions': ['query']})
        return {'project_id': str(project), 'data': {'keywords': result.get('rows', []), 'total': result.get('rowCount', 0)}}

    def tool_saved_keywords(workspace, user, project_id, limit=50):
        require_manager(UUID(workspace), {'id': user})
        try:
            project = UUID(str(project_id))
        except (TypeError, ValueError):
            raise HTTPException(404, 'OpenSEO project not available') from None
        key = saved_key(workspace)
        with _client() as client:
            data = _mcp_call(client, key, 'list_projects', {})
            if str(project) not in {item['id'] for item in _projects(data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            result = _mcp_call(client, key, 'list_saved_keywords',
                               {'projectId': str(project), 'limit': 50 if limit <= 50 else 100})
        return {'project_id': str(project), 'data': {'keywords': result.get('rows', []), 'total': result.get('totalCount', 0)}}

    @router.post('/v1/workspaces/{workspace}/open-seo/projects/{project_id}/keyword-ideas/estimate')
    def keyword_ideas_estimate(workspace: UUID, project_id: UUID, payload: KeywordEstimateInput,
                               request: Request, user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            projects_data = _mcp_call(client, key, 'list_projects', {})
            if str(project_id) not in {item['id'] for item in _projects(projects_data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            raise HTTPException(501, 'Paid keyword research is disabled in this connector; use OpenSEO to review pricing before running it')
        return {'project_id': str(project_id), 'keyword': payload.keyword.strip(),
                'estimate': data.get('estimate') if isinstance(data, dict) else data,
                'dry_run': True, 'credits_spent': False}

    if live_tools is not None:
        live_tools.update(
            openseo_projects=tool_projects,
            openseo_search_performance=tool_search_performance,
            openseo_saved_keywords=tool_saved_keywords,
        )

    return router
