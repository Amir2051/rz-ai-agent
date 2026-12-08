"""Workspace-scoped, read-only OpenSEO adapter for MIA Marketing.

API keys are verified against OpenSEO, encrypted in the existing private source
store, and never returned to the browser. Paid lookups are estimate-only here:
all keyword research requests force dryRun=1 until a separately approved spend
workflow is implemented.
"""
from contextlib import contextmanager
import os
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

SOURCE = 'openseo'
ACCOUNT = 'account'
DEFAULT_API_BASE = 'https://api.openseo.gg/api'


class ConnectInput(BaseModel):
    api_key: str = Field(min_length=12, max_length=512)


class KeywordEstimateInput(BaseModel):
    keyword: str = Field(min_length=2, max_length=100)
    limit: int = Field(default=150, ge=1, le=150)


def _api_base():
    raw = os.getenv('MI_OPENSEO_API_BASE_URL', DEFAULT_API_BASE).strip().rstrip('/')
    parsed = urlsplit(raw)
    local_http = parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != 'https' and not local_http)):
        raise HTTPException(503, 'OpenSEO API endpoint is not configured safely')
    return raw


@contextmanager
def _client():
    with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
        yield client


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


def _request(client, api_key, method, path, *, params=None, payload=None):
    try:
        response = client.request(
            method,
            _api_base() + path,
            headers={'Authorization': 'Bearer ' + api_key, 'Accept': 'application/json'},
            params=params,
            json=payload,
        )
    except httpx.HTTPError:
        raise HTTPException(502, 'OpenSEO service is unavailable') from None
    if response.status_code in (401, 403):
        raise HTTPException(502, 'OpenSEO rejected the saved credential')
    if not 200 <= response.status_code < 300:
        raise HTTPException(502, 'OpenSEO request failed')
    try:
        envelope = response.json()
    except ValueError:
        raise HTTPException(502, 'OpenSEO returned an invalid response') from None
    if not isinstance(envelope, dict) or envelope.get('ok') is not True or 'data' not in envelope:
        raise HTTPException(502, 'OpenSEO returned an unsuccessful response')
    return envelope['data']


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
            'language': row.get('language') if isinstance(row.get('language'), str) else None,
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
                data = _request(client, key, 'GET', '/me')
            except HTTPException as exc:
                if exc.status_code == 502:
                    raise HTTPException(422, 'OpenSEO could not verify this API key') from None
                raise
        user_data = data.get('user', {}) if isinstance(data, dict) else {}
        label = (user_data.get('email') if isinstance(user_data, dict) else None) or (
            data.get('email') if isinstance(data, dict) else None) or 'OpenSEO account'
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
            data = _request(client, key, 'GET', '/projects')
        return {'projects': _projects(data)}

    @router.get('/v1/workspaces/{workspace}/open-seo/projects/{project_id}/search-performance')
    def search_performance(workspace: UUID, project_id: UUID,
                           date_range: Literal['last_7_days', 'last_28_days', 'last_3_months'] = 'last_28_days',
                           device: Literal['mobile', 'desktop'] | None = None,
                           user=Depends(current_user)):
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            projects_data = _request(client, key, 'GET', '/projects')
            if str(project_id) not in {item['id'] for item in _projects(projects_data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            params = {'range': date_range}
            if device:
                params['device'] = device
            data = _request(client, key, 'GET', f'/projects/{project_id}/search-performance', params=params)
        return {'project_id': str(project_id), 'data': data}

    @router.get('/v1/workspaces/{workspace}/open-seo/projects/{project_id}/saved-keywords')
    def saved_keywords(workspace: UUID, project_id: UUID,
                       limit: int = Query(default=100, ge=1, le=500),
                       offset: int = Query(default=0, ge=0, le=100000),
                       user=Depends(current_user)):
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            projects_data = _request(client, key, 'GET', '/projects')
            if str(project_id) not in {item['id'] for item in _projects(projects_data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            data = _request(client, key, 'GET', f'/projects/{project_id}/saved-keywords',
                            params={'limit': limit, 'offset': offset})
        return {'project_id': str(project_id), 'data': data}

    def tool_projects(workspace, user):
        require_manager(UUID(workspace), {'id': user})
        key = saved_key(workspace)
        with _client() as client:
            data = _request(client, key, 'GET', '/projects')
        return {'projects': _projects(data)}

    def tool_search_performance(workspace, user, project_id, date_range='last_28_days'):
        require_manager(UUID(workspace), {'id': user})
        try:
            project = UUID(str(project_id))
        except (TypeError, ValueError):
            raise HTTPException(404, 'OpenSEO project not available') from None
        key = saved_key(workspace)
        with _client() as client:
            data = _request(client, key, 'GET', '/projects')
            if str(project) not in {item['id'] for item in _projects(data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            result = _request(client, key, 'GET', f'/projects/{project}/search-performance',
                              params={'range': date_range})
        return {'project_id': str(project), 'data': result}

    def tool_saved_keywords(workspace, user, project_id, limit=50):
        require_manager(UUID(workspace), {'id': user})
        try:
            project = UUID(str(project_id))
        except (TypeError, ValueError):
            raise HTTPException(404, 'OpenSEO project not available') from None
        key = saved_key(workspace)
        with _client() as client:
            data = _request(client, key, 'GET', '/projects')
            if str(project) not in {item['id'] for item in _projects(data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            result = _request(client, key, 'GET', f'/projects/{project}/saved-keywords',
                              params={'limit': limit, 'offset': 0})
        return {'project_id': str(project), 'data': result}

    @router.post('/v1/workspaces/{workspace}/open-seo/projects/{project_id}/keyword-ideas/estimate')
    def keyword_ideas_estimate(workspace: UUID, project_id: UUID, payload: KeywordEstimateInput,
                               request: Request, user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        key = saved_key(workspace)
        with _client() as client:
            projects_data = _request(client, key, 'GET', '/projects')
            if str(project_id) not in {item['id'] for item in _projects(projects_data)}:
                raise HTTPException(404, 'OpenSEO project not available')
            data = _request(
                client, key, 'POST', f'/projects/{project_id}/lookups/keyword_ideas',
                params={'dryRun': '1'}, payload={'keyword': payload.keyword.strip(), 'limit': payload.limit},
            )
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
