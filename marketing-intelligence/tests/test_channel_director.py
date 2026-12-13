from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from auth_service import channel_director

WORKSPACE = 'a1b2c3d4-1234-4321-8765-abcd12345678'
PATH = f'/v1/workspaces/{WORKSPACE}'
SITE = {'source':'search-console', 'name':'SafeNestT', 'id':'sc-domain:example.invalid'}
GA = {'source':'ga4', 'name':'SafeNestT', 'id':'properties/123'}
METRICS = {'start':'2026-11-20', 'end':'2026-11-26', 'metrics':{'Clicks':0, 'Impressions':16}}


def test_channel_director_uses_provider_data_and_checks_permission(monkeypatch):
    def current_user(request: Request):
        if request.headers.get('x-test-user') != 'owner':
            raise HTTPException(401)
        return {'id':'owner'}

    def origin(request):
        if request.headers.get('origin') != 'https://example.invalid':
            raise HTTPException(403)

    def connected(workspace, user):
        if workspace != UUID(WORKSPACE) or user['id'] != 'owner':
            raise HTTPException(404)
        return [SITE, GA]

    def report(workspace, source, property_id, *, days, user):
        assert workspace == UUID(WORKSPACE)
        assert days == 7
        assert user['id'] == 'owner'
        if source == 'ga4':
            raise HTTPException(502, 'reconnect')
        assert property_id == SITE['id']
        return METRICS

    calls = []

    def generate(objective, reports, missing, workspace_id=None):
        assert workspace_id == WORKSPACE
        assert reports == [{**SITE, **METRICS, 'status':'available'}]
        assert missing == ['ga4', 'youtube']
        calls.append(objective)
        return {'brief':'Fixture brief', 'next_step':'Fixture next step'}

    monkeypatch.setattr(channel_director, 'generate', generate)
    router = APIRouter()
    channel_director.register(router, current_user, origin, connected, report)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    headers = {'x-test-user':'owner', 'origin':'https://example.invalid'}
    assert client.get(PATH+'/channel-overview').status_code == 401
    assert client.post(PATH+'/channel-brief', json={}, headers={'x-test-user':'owner'}).status_code == 403
    overview = client.get(PATH+'/channel-overview', headers=headers).json()
    assert overview['reports'][0]['metrics']['Clicks'] == 0
    assert overview['reports'][1]['detail'] == 'reconnect'
    assert client.post(PATH+'/channel-brief', json={'objective':'wrong'}, headers=headers).status_code == 422
    assert client.post(PATH+'/channel-brief', json={'objective':'summary','metrics':{}}, headers=headers).status_code == 422
    out = client.post(PATH+'/channel-brief', json={'objective':'summary'}, headers=headers)
    assert out.status_code == 200
    assert out.json()['evidence'] == [{**SITE, **METRICS, 'status':'available'}]
    workflow = client.post(PATH+'/channel-brief', json={'objective':'automation'}, headers=headers)
    assert workflow.status_code == 200
    assert workflow.json()['evidence'] == out.json()['evidence']
    assert calls == ['summary', 'automation']

def test_channel_brief_route_preserves_the_deployed_studio_objective_enum(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    import httpx

    token = tmp_path / 'fixture-mia-service-key'
    token.write_text('c' * 64)
    token.chmod(0o600)
    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'mia-brain')
    monkeypatch.setenv('MI_BRAIN_TOKEN_FILE', str(token))
    studio_objectives = ('summary', 'growth', 'content', 'automation')
    received = []

    def studio(request):
        payload = json.loads(request.content)
        assert str(request.url) == channel_director.MIA_BRAIN_ENDPOINT
        assert request.headers['x-mia-service-key'] == 'c' * 64
        assert set(payload) == {'workspace_id', 'objective', 'verified_reports', 'missing_sources'}
        received.append(payload['objective'])
        if payload['objective'] not in studio_objectives:
            return httpx.Response(422, json={'detail': 'Objective must be a Studio enum value'})
        assert payload['workspace_id'] == WORKSPACE
        assert payload['verified_reports'] == [{
            'source': SITE['source'], **METRICS, 'metric_basis': 'Reporting window',
        }]
        assert payload['missing_sources'] == ['ga4', 'youtube']
        return httpx.Response(200, json={
            'status': 'draft', 'brief': 'Studio fixture', 'next_step': 'Review the evidence',
            'provider': 'MIA shared brain', 'model': 'fixture:free',
            'requires_review': True, 'external_execution': False,
        })

    def inference_client(*, timeout, trust_env):
        assert timeout == 60
        assert trust_env is False
        return httpx.Client(transport=httpx.MockTransport(studio))

    def current_user():
        return {'id': 'testing-owner'}

    def origin(request):
        assert request.headers['origin'] == 'https://example.invalid'

    def connected(workspace, user):
        assert workspace == UUID(WORKSPACE)
        assert user['id'] == 'testing-owner'
        return [SITE, {**SITE, 'source':'meta-ads', 'name':'Not a Google report'}]

    def report(workspace, source, property_id, *, days, user):
        assert workspace == UUID(WORKSPACE)
        assert (source, property_id, days) == (SITE['source'], SITE['id'], 7)
        return METRICS

    monkeypatch.setattr(channel_director, 'httpx', SimpleNamespace(
        Client=inference_client, HTTPError=httpx.HTTPError,
    ))
    router = APIRouter()
    channel_director.register(router, current_user, origin, connected, report)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        for objective in studio_objectives:
            response = client.post(PATH + '/channel-brief', json={'objective': objective},
                                   headers={'origin': 'https://example.invalid'})
            assert response.status_code == 200, response.text
            assert response.json()['brief'] == 'Studio fixture'
            assert response.json()['model'] == 'MIA shared brain'
            assert response.headers['cache-control'] == 'no-store'
    assert received == list(studio_objectives)



def test_workers_ai_inference_sends_only_requested_payload(monkeypatch, tmp_path):
    import json
    import httpx

    token = tmp_path/'inference-token'
    token.write_text('fixture-private-token-example')
    token.chmod(0o600)
    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'workers-ai')
    monkeypatch.setenv('MI_WORKERS_AI_ACCOUNT', 'a'*32)
    monkeypatch.setenv('MI_WORKERS_AI_TOKEN_FILE', str(token))

    def reply(request):
        assert request.url.host == 'api.cloudflare.com'
        assert request.url.path.endswith('/ai/run/'+channel_director.CLOUD_MODEL)
        assert request.headers['authorization'] == 'Bearer fixture-private-token-example'
        body = json.loads(request.content)
        assert body['response_format']['json_schema'] == channel_director.SCHEMA
        assert body['messages'] == [{'role':'user','content':'Fixture'}]
        return httpx.Response(200, json={'success':True,
            'result':{'response':{'brief':'Fixture brief','next_step':'Review next'}}})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert channel_director.inference(client, [{'role':'user','content':'Fixture'}])['next_step'] == 'Review next'


def test_openrouter_inference_stays_on_zero_cost_router(monkeypatch, tmp_path):
    import json
    import httpx
    import pytest

    path = tmp_path/'openrouter-key'
    path.write_text('sk-or-v1-'+'a'*64)
    path.chmod(0o600)
    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'openrouter-free')
    monkeypatch.setenv('MI_OPENROUTER_TOKEN_FILE', str(path))
    message = [{'role':'user','content':'Synthetic fixture'}]

    def reply(cost):
        def handle(request):
            assert str(request.url) == channel_director.OPENROUTER_CHAT
            body = json.loads(request.content)
            assert body['model'] == 'particle-ai/particle-1:free'
            assert 'models' not in body
            assert body['provider']['max_price'] == {'prompt':0,'completion':0,'request':0}
            assert body['provider']['require_parameters'] is True
            assert body['messages'] == message
            return httpx.Response(200, json={'usage':{'cost':cost},
                'choices':[{'message':{'content':'{"brief":"Fixture","next_step":"Review"}'}}]})
        return httpx.MockTransport(handle)

    with httpx.Client(transport=reply(0)) as client:
        assert channel_director.inference(client, message)
    for unverified in (None, '0.01'):
        with httpx.Client(transport=reply(unverified)) as client:
            with pytest.raises(ValueError):
                channel_director.inference(client, message)



def test_mia_brain_inference_uses_private_service_token_and_fixed_endpoint(monkeypatch, tmp_path):
    import json
    import httpx

    token = 'a' * 64
    token_file = tmp_path / 'mia-brain-token'
    token_file.write_text(token)
    token_file.chmod(0o600)
    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'mia-brain')
    monkeypatch.setenv('MI_BRAIN_TOKEN_FILE', str(token_file))
    payload = {
        'workspace_id': WORKSPACE,
        'objective': 'summary',
        'verified_reports': [{
            'source': 'ga4',
            'start': '2026-11-20',
            'end': '2026-11-26',
            'metrics': {'Clicks': 0, 'Impressions': 16},
            'metric_basis': 'Seven-day reporting window',
        }],
        'missing_sources': ['youtube'],
    }
    messages = [
        {'role': 'system', 'content': 'System prompt fixture'},
        {'role': 'user', 'content': json.dumps(payload)},
    ]

    def reply(request):
        assert str(request.url) == channel_director.MIA_BRAIN_ENDPOINT
        assert request.headers['x-mia-service-key'] == token
        assert request.headers['x-mia-client'] == 'safenestt-marketing-intelligence'
        assert json.loads(request.content) == payload
        return httpx.Response(200, json={
            'status': 'draft',
            'brief': 'Verified report brief.',
            'next_step': 'Review the channel landing page.',
            'requires_review': True,
            'external_execution': False,
        })

    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'mia-brain')
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        result = json.loads(channel_director.inference(client, messages))

    assert result == {
        'brief': 'Verified report brief.',
        'next_step': 'Review the channel landing page.',
    }
    assert channel_director.selected_model() == 'MIA shared brain'


def test_mia_brain_inference_rejects_executable_response(monkeypatch, tmp_path):
    import json
    import httpx
    import pytest

    token_file = tmp_path / 'mia-brain-token'
    token_file.write_text('b' * 64)
    token_file.chmod(0o600)
    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'mia-brain')
    monkeypatch.setenv('MI_BRAIN_TOKEN_FILE', str(token_file))
    payload = {
        'workspace_id': WORKSPACE,
        'objective': 'summary',
        'verified_reports': [{'source': 'ga4', 'start': '2026-11-20', 'end': '2026-11-26',
                              'metrics': {'Clicks': 0}}],
        'missing_sources': [],
    }
    messages = [{'role': 'system', 'content': 'fixture'},
                {'role': 'user', 'content': json.dumps(payload)}]

    def reply(_request):
        return httpx.Response(200, json={
            'status': 'draft', 'brief': 'Do it now.', 'next_step': 'Publish automatically.',
            'requires_review': True, 'external_execution': True,
        })

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(ValueError):
            channel_director.inference(client, messages)


def test_mia_failure_returns_labeled_report_template_and_preserves_other_errors(monkeypatch):
    monkeypatch.setenv('MI_INFERENCE_PROVIDER', 'mia-brain')
    def current_user():
        return {'id':'fixture-owner'}
    def origin(request):
        assert request.headers['origin'] == 'https://example.invalid'
    report_enabled = True
    def connected(workspace, user):
        return [SITE] if report_enabled else []
    def report(workspace, source, property_id, *, days, user):
        return METRICS
    def unavailable(*args, **kwargs):
        raise HTTPException(503, 'Unavailable')
    monkeypatch.setattr(channel_director, 'generate', unavailable)
    router = APIRouter()
    channel_director.register(router, current_user, origin, connected, report)
    app = FastAPI()
    app.include_router(router)
    headers = {'origin':'https://example.invalid'}
    with TestClient(app) as client:
        result = client.post(PATH+'/channel-brief', json={'objective':'content'}, headers=headers)
        assert result.status_code == 200
        value = result.json()
        assert value['generation_mode'] == 'report_template'
        assert value['model'] == 'Report template (no AI)'
        assert 'Google Search Console' in value['brief']
        assert 'search impressions and clicks' in value['next_step']
        assert value['missing_sources'] == ['ga4', 'youtube']
        assert value['evidence'][0]['metrics'] == METRICS['metrics']
        invalid = client.post(PATH+'/channel-brief', json={'objective':'unsupported'}, headers=headers)
        assert invalid.status_code == 422
        report_enabled = False
        empty = client.post(PATH+'/channel-brief', json={'objective':'summary'}, headers=headers)
        assert empty.status_code == 409
        report_enabled = True
        monkeypatch.setenv('MI_INFERENCE_PROVIDER','openrouter-free')
        other = client.post(PATH+'/channel-brief', json={'objective':'summary'}, headers=headers)
        assert other.status_code == 503
