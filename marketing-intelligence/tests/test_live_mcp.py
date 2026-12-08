from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from starlette.testclient import TestClient

from gateway import runtime

USER = '11111111-1111-4111-8111-111111111111'
WORKSPACE = '22222222-2222-4222-8222-222222222222'
ACCOUNT = 'sample-tiktok-account'


class RuntimeFixture:
    def __init__(self, seed_token):
        self.token = seed_token
        self.audit = []
        self.metric_reads = []
        self.openseo_reads = []
        self.usage = (0, 0)

    @contextmanager
    def db(self):
        def execute(sql, parameters):
            assert parameters[-1] == WORKSPACE
            return SimpleNamespace(fetchone=lambda: self.usage)

        yield SimpleNamespace(execute=execute, transaction=self.transaction)

    @contextmanager
    def transaction(self):
        yield

    def resolve(self, _connection, token):
        if token == self.token:
            return USER, WORKSPACE, 'fixture-client', 4_102_444_800, runtime.resource_url(), ['marketing:read']
        if token == 'wrong-audience':
            return USER, WORKSPACE, 'fixture-client', 4_102_444_800, 'https://other.invalid/mcp', ['marketing:read']
        return None

    def append(self, _connection, user, workspace, _client, tool, outcome):
        assert user == USER and workspace == WORKSPACE
        self.audit.append((tool, outcome))

    def accounts(self, workspace, user):
        assert str(workspace) == WORKSPACE and user == {'id': USER}
        return [{'platform':'tiktok', 'id':ACCOUNT, 'name':'Test account', 'last_sync':None}]

    def metrics(self, workspace, platform, account, days, user):
        assert str(workspace) == WORKSPACE and user == {'id': USER}
        self.metric_reads.append((platform, account, days))
        if account != ACCOUNT:
            raise HTTPException(404, 'Account not connected')
        yesterday = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
        return {'metrics':{'view_count':30}, 'has_more':False, 'videos':[
            {'id':'first', 'create_time':yesterday, 'view_count':10},
            {'id':'second', 'create_time':yesterday, 'view_count':20},
        ]}

    def openseo_projects(self, workspace, user):
        assert str(workspace) == WORKSPACE and user == USER
        self.openseo_reads.append(('projects',))
        return {'projects':[{'id':'33333333-3333-4333-8333-333333333333','name':'SafeNestT','domain':'safenestt.com'}]}

    def openseo_search_performance(self, workspace, user, project_id, date_range):
        assert str(workspace) == WORKSPACE and user == USER
        self.openseo_reads.append(('performance', project_id, date_range))
        return {'project_id':project_id,'data':{'totals':{'clicks':12,'impressions':300}}}

    def openseo_saved_keywords(self, workspace, user, project_id, limit):
        assert str(workspace) == WORKSPACE and user == USER
        self.openseo_reads.append(('keywords', project_id, limit))
        return {'project_id':project_id,'data':{'keywords':[{'keyword':'digital investigations'}]}}

    @contextmanager
    def patched(self):
        with patch.object(runtime, 'resolve', self.resolve), patch.object(runtime, 'append', self.append):
            yield runtime.build(self.db, {
                'accounts':self.accounts, 'metrics':self.metrics,
                'openseo_projects':self.openseo_projects,
                'openseo_search_performance':self.openseo_search_performance,
                'openseo_saved_keywords':self.openseo_saved_keywords,
            }).http_app(
                path='/mcp', stateless_http=True, json_response=True,
            )


def test_streamable_http_mcp_bound_to_grant_and_audited():
    from secrets import token_urlsafe
    fixture = RuntimeFixture(token_urlsafe(32))
    with fixture.patched() as app, TestClient(app) as browser:
        def rpc(method, params=None, bearer=fixture.token):
            headers = {'Accept':'application/json, text/event-stream'}
            if bearer:
                headers['Authorization'] = 'Bearer ' + bearer
            return browser.post('/mcp', headers=headers,
                json={'jsonrpc':'2.0', 'id':1, 'method':method, 'params':params or {}})

        def call(name, **arguments):
            response = rpc('tools/call', {'name':name, 'arguments':arguments})
            assert response.status_code == 200
            return response.json()['result']

        assert rpc('tools/list', bearer=None).status_code == 401
        assert rpc('tools/list', bearer='wrong-audience').status_code == 401
        tools = rpc('tools/list').json()['result']['tools']
        assert {'list_connected_accounts', 'get_account_overview', 'get_metrics', 'get_top_posts',
                'list_openseo_projects', 'get_openseo_search_performance', 'get_openseo_saved_keywords'} <= {
            tool['name'] for tool in tools}
        assert all(tool['annotations']['readOnlyHint'] for tool in tools)
        result = call('list_connected_accounts', platform='facebook')
        assert result['structuredContent']['accounts'] == []
        result = call('list_openseo_projects')
        assert result['structuredContent']['projects'][0]['domain'] == 'safenestt.com'
        result = call('get_openseo_search_performance', project_id='33333333-3333-4333-8333-333333333333')
        assert result['structuredContent']['data']['totals']['clicks'] == 12
        result = call('get_openseo_saved_keywords', project_id='33333333-3333-4333-8333-333333333333', limit=20)
        assert result['structuredContent']['data']['keywords'][0]['keyword'] == 'digital investigations'
        assert fixture.audit[-3:] == [
            ('list_openseo_projects', 'success'),
            ('get_openseo_search_performance', 'success'),
            ('get_openseo_saved_keywords', 'success'),
        ]
        result = call('get_top_posts', platform='tiktok', account_id=ACCOUNT, date_range=7, limit=1)
        assert result['structuredContent']['posts'][0]['id'] == 'second'
        result = call('get_metrics', platform='tiktok', account_id=ACCOUNT, date_range=91)
        assert result['isError']
        result = call('get_metrics', platform='tiktok', account_id='other-workspace-account')
        assert result['isError']
        assert fixture.audit[-1] == ('get_metrics', 'denied')
        fixture.usage = (0, 200)
        assert call('get_account_overview', platform='tiktok', account_id=ACCOUNT)['isError']
        assert fixture.audit[-1] == ('get_account_overview', 'denied')
        assert len(fixture.metric_reads) == 2


def test_deployed_route_mount_uses_exact_mcp_path():
    from auth_service.app import app
    with TestClient(app, base_url='https://marketing.safenestt.com') as browser:
        response = browser.post('/mcp', headers={'Accept':'application/json, text/event-stream'},
            json={'jsonrpc':'2.0', 'id':1, 'method':'tools/list'}, follow_redirects=False)
        assert response.status_code == 401
        assert '/.well-known/oauth-protected-resource/mcp' in response.headers['WWW-Authenticate']
