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
    monkeypatch.setenv('MI_OPENSEO_MCP_URL', 'https://app.openseo.so/mcp')
    owner_sessions = {'owner-session': 'owner', 'other-session': 'other'}
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers['authorization'] == 'Bearer ' + API_KEY
        body = request.read()
        import json
        message = json.loads(body)
        if message['method'] == 'initialize':
            return httpx.Response(200, headers={'content-type':'application/json','MCP-Session-Id':'test-session'},
                                  json={'jsonrpc':'2.0','id':message['id'],'result':{'protocolVersion':'2025-03-26','capabilities':{},'serverInfo':{'name':'OpenSEO','version':'test'}}})
        if message['method'] == 'notifications/initialized':
            return httpx.Response(202)
        assert request.headers['mcp-session-id'] == 'test-session'
        name = message['params']['name']
        args = message['params']['arguments']
        if name == 'whoami':
            result = {'userEmail':'owner@example.com','mode':'hosted','scopes':['read']}
        elif name == 'list_projects':
            result = {'projects':[{'id':PROJECT,'name':'SafeNestT','domain':'safenestt.com','locationCode':2840,'languageCode':'en'}]}
        elif name == 'get_search_console_performance':
            assert args['dateRange'] == 'last_28_days'
            result = {'ok':True,'rowCount':1,'rows':[{'keys':['digital investigations'],'clicks':12,'impressions':300,'ctr':0.04,'position':5.2}]}
        elif name == 'list_saved_keywords':
            result = {'totalCount':1,'rows':[{'id':'kw1','keyword':'digital investigations','searchVolume':100}]}
        else:
            return httpx.Response(200, headers={'content-type':'application/json'}, json={'jsonrpc':'2.0','id':message['id'],'error':{'code':-32601,'message':'unknown tool'}})
        return httpx.Response(200, headers={'content-type':'application/json'},
                              json={'jsonrpc':'2.0','id':message['id'],'result':{'content':[{'type':'text','text':json.dumps(result)}],'structuredContent':result,'isError':False}})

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
    assert [__import__('json').loads(call.content).get('method') for call in calls if __import__('json').loads(call.content).get('method') == 'tools/call'] == ['tools/call', 'tools/call']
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
    assert performance.json()['data']['keywords'][0]['clicks'] == 12
    keywords = client.get(base + f'/projects/{PROJECT}/saved-keywords')
    assert keywords.json()['data']['keywords'][0]['keyword'] == 'digital investigations'
    assert all(call.url == 'https://app.openseo.so/mcp' for call in calls)


def test_keyword_ideas_endpoint_only_requests_a_free_estimate(monkeypatch, tmp_path):
    client, _, calls, _ = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.post(base + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 200
    response = client.post(base + f'/projects/{PROJECT}/keyword-ideas/estimate',
                           headers={'origin': ORIGIN}, json={'keyword': 'digital investigations'})
    assert response.status_code == 501
    assert 'disabled' in response.json()['detail'].lower()


def test_mcp_handlers_use_workspace_bound_read_only_open_seo_access(monkeypatch, tmp_path):
    client, _, calls, live_tools = make_client(monkeypatch, tmp_path)
    base = f'/v1/workspaces/{WORKSPACE}/open-seo'
    assert client.post(base + '/connect', headers={'origin': ORIGIN}, json={'api_key': API_KEY}).status_code == 200
    assert live_tools['openseo_projects'](WORKSPACE, 'owner')['projects'][0]['domain'] == 'safenestt.com'
    assert live_tools['openseo_search_performance'](WORKSPACE, 'owner', PROJECT)['data']['keywords'][0]['clicks'] == 12
    assert live_tools['openseo_saved_keywords'](WORKSPACE, 'owner', PROJECT, 20)['data']['keywords'][0]['keyword'] == 'digital investigations'
    assert all(call.url == 'https://app.openseo.so/mcp' for call in calls)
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
