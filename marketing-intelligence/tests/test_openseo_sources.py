import base64
from contextlib import contextmanager
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from auth_service import google_sources, openseo_sources

WORKSPACE = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
OTHER = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
PROJECT = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
ORIGIN = 'https://marketing.safenestt.com'
COOKIE = '__Host-mi_session'
API_KEY = 'oseo_fixture_secret_value_123456789'


def make_client(monkeypatch, tmp_path):
    tmp_path.chmod(0o700)
    monkeypatch.setenv('MI_SOURCE_STORE', str(tmp_path / 'sources.sqlite3'))
    monkeypatch.setenv('MI_TOKEN_ENCRYPTION_KEY', base64.urlsafe_b64encode(b'x' * 32).decode())
    monkeypatch.setenv('MI_OPENSEO_API_BASE_URL', 'https://api.openseo.gg/api')
    owner_sessions = {'owner-session': 'owner', 'other-session': 'other'}
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers['authorization'] == 'Bearer ' + API_KEY
        if request.method == 'GET' and request.url.path == '/api/me':
            return httpx.Response(200, json={'ok': True, 'data': {'user': {'email': 'owner@example.com'}}})
        if request.method == 'GET' and request.url.path == '/api/projects':
            return httpx.Response(200, json={'ok': True, 'data': {'projects': [
                {'id': PROJECT, 'name': 'SafeNestT', 'domain': 'safenestt.com',
                 'locationName': 'United States', 'language': 'en'},
            ]}})
        if request.method == 'GET' and request.url.path == f'/api/projects/{PROJECT}/search-performance':
            assert request.url.params['range'] == 'last_28_days'
            return httpx.Response(200, json={'ok': True, 'data': {'totals': {'clicks': 12, 'impressions': 300}}})
        if request.method == 'GET' and request.url.path == f'/api/projects/{PROJECT}/saved-keywords':
            return httpx.Response(200, json={'ok': True, 'data': {'total': 1, 'keywords': [{'keyword': 'digital investigations'}]}})
        if request.method == 'POST' and request.url.path == f'/api/projects/{PROJECT}/lookups/keyword_ideas':
            assert parse_qs(request.url.query.decode()) == {'dryRun': ['1']}
            assert request.read()
            return httpx.Response(200, json={'ok': True, 'data': {'estimate': {'min': 0.02, 'max': 0.04}}})
        return httpx.Response(404, json={'ok': False, 'error': {'code': 'not_found'}})

    @contextmanager
    def fake_client():
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False, trust_env=False) as client:
            yield client

    monkeypatch.setattr(openseo_sources, '_client', fake_client)

    def current_user(request: Request):
        user = owner_sessions.get(request.cookies.get(COOKIE))
        if not user:
            raise HTTPException(401, 'Sign in required')
        return {'id': user}

    def origin(request):
        if request.headers.get('origin') != ORIGIN:
            raise HTTPException(403, 'Origin not allowed')

    def require_manager(workspace, user):
        if str(workspace) != WORKSPACE or user['id'] != 'owner':
            raise HTTPException(404, 'Workspace not available')

    app = FastAPI()
    router = APIRouter()
    live_tools = {}
    openseo_sources.register(router, current_user, origin, require_manager,
                             google_sources.store, google_sources.protect, google_sources.reveal, live_tools)
    app.include_router(router)
    client = TestClient(app, base_url=ORIGIN)
    client.cookies.set(COOKIE, 'owner-session')
    other = TestClient(app, base_url=ORIGIN)
    other.cookies.set(COOKIE, 'other-session')
    return client, other, calls, live_tools


def test_connect_encrypts_key_and_exposes_only_connection_status(monkeypatch, tmp_path):
    client, _, calls, _ = make_client(monkeypatch, tmp_path)
    path = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.get(path).json() == {'connected': False, 'account': None}
    response = client.post(path + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY})
    assert response.status_code == 200
    assert response.json() == {'connected': True, 'account': 'owner@example.com'}
    assert client.get(path).json() == {'connected': True, 'account': 'owner@example.com'}
    raw = (tmp_path / 'sources.sqlite3').read_bytes()
    assert API_KEY.encode() not in raw
    assert len(calls) == 1 and calls[0].url.path == '/api/me'
    assert API_KEY not in response.text


def test_workspace_scope_and_origin_are_enforced(monkeypatch, tmp_path):
    client, other, _, _ = make_client(monkeypatch, tmp_path)
    path = f'/v1/workspaces/{WORKSPACE}/open-seo/connect'
    assert client.post(path, json={'api_key': API_KEY}).status_code == 403
    assert other.post(path, headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 404
    assert other.get(f'/v1/workspaces/{WORKSPACE}/open-seo').status_code == 404
    assert client.get(f'/v1/workspaces/{OTHER}/open-seo').status_code == 404


def test_projects_search_console_and_saved_keywords_are_read_only(monkeypatch, tmp_path):
    client, _, calls, _ = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.post(base + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 200
    projects = client.get(base + '/projects')
    assert projects.status_code == 200
    assert projects.json()['projects'][0]['domain'] == 'safenestt.com'
    performance = client.get(base + f'/projects/{PROJECT}/search-performance')
    assert performance.json()['data']['totals']['clicks'] == 12
    keywords = client.get(base + f'/projects/{PROJECT}/saved-keywords')
    assert keywords.json()['data']['keywords'][0]['keyword'] == 'digital investigations'
    assert all(call.method == 'GET' for call in calls)


def test_keyword_ideas_endpoint_only_requests_a_free_estimate(monkeypatch, tmp_path):
    client, _, calls, _ = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.post(base + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 200
    response = client.post(base + f'/projects/{PROJECT}/keyword-ideas/estimate',
                           headers={'origin': ORIGIN}, json={'keyword': 'digital investigations'})
    assert response.status_code == 200
    assert response.json()['dry_run'] is True
    assert response.json()['credits_spent'] is False
    estimate_calls = [call for call in calls if call.method == 'POST']
    assert len(estimate_calls) == 1
    assert parse_qs(estimate_calls[0].url.query.decode()) == {'dryRun': ['1']}


def test_mcp_handlers_use_workspace_bound_read_only_open_seo_access(monkeypatch, tmp_path):
    client, _, calls, live_tools = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.post(base + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 200
    assert live_tools['openseo_projects'](WORKSPACE, 'owner')['projects'][0]['domain'] == 'safenestt.com'
    assert live_tools['openseo_search_performance'](WORKSPACE, 'owner', PROJECT)['data']['totals']['clicks'] == 12
    assert live_tools['openseo_saved_keywords'](WORKSPACE, 'owner', PROJECT, 20)['data']['keywords'][0]['keyword'] == 'digital investigations'
    assert all(call.method == 'GET' for call in calls)
    try:
        live_tools['openseo_projects'](OTHER, 'owner')
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError('Cross-workspace OpenSEO access was not denied')


def test_disconnect_removes_only_workspace_connection(monkeypatch, tmp_path):
    client, _, _, _ = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.post(base + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 200
    result = client.delete(base + '/connect', headers={'origin': ORIGIN})
    assert result.json() == {'disconnected': True}
    assert client.get(base).json() == {'connected': False, 'account': None}


def test_api_key_format_and_upstream_rejection_fail_closed(monkeypatch, tmp_path):
    client, _, _, _ = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo/connect'
    assert client.post(base, headers={'origin': ORIGIN}, json={'api_key': 'oseo_at_not-an-api-key'}).status_code == 422
    assert client.post(base, headers={'origin': ORIGIN}, json={'api_key': 'not-an-openseo-key'}).status_code == 422


def test_google_source_router_registers_read_only_openseo_mcp_handlers():
    from contextlib import contextmanager

    class DB:
        def execute(self, *_args):
            raise AssertionError('No database query is expected during route registration')

    @contextmanager
    def db(_role='marketing_auth'):
        yield DB()

    def current_user(_request):
        return {'id': 'owner'}

    def origin(_request):
        return None

    live_tools = {}
    google_sources.routes(db, current_user, origin, COOKIE, live_tools)
    assert {
        'openseo_projects', 'openseo_search_performance', 'openseo_saved_keywords',
    } <= set(live_tools)
