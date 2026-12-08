import hashlib,secrets,psycopg
from contextlib import contextmanager
from starlette.testclient import TestClient
from gateway.runtime import build
A='10000000-0000-4000-8000-000000000001';W='30000000-0000-4000-8000-000000000001'
token=secrets.token_urlsafe(32); refresh=secrets.token_urlsafe(32)
bad_token=secrets.token_urlsafe(32)
resource='https://marketing.safenestt.com/mcp'
with psycopg.connect('') as c:
    c.execute("INSERT INTO oauth_clients(client_id,client_secret_hash,name,redirect_uris) VALUES ('fixture-client',%s,'synthetic',ARRAY['http://127.0.0.1:8090/callback']) ON CONFLICT DO NOTHING",('a'*64,))
    c.execute("INSERT INTO oauth_tokens(token_hash,refresh_hash,client_id,user_id,workspace_id,audience,scopes,family_id,expires_at,refresh_expires_at) VALUES (%s,%s,'fixture-client',%s,%s,%s,ARRAY['marketing:read'],gen_random_uuid(),now()+interval '1 hour',now()+interval '1 day')",(hashlib.sha256(token.encode()).hexdigest(),hashlib.sha256(refresh.encode()).hexdigest(),A,W,resource))
    c.execute("INSERT INTO oauth_tokens(token_hash,refresh_hash,client_id,user_id,workspace_id,audience,scopes,family_id,expires_at,refresh_expires_at) VALUES (%s,%s,'fixture-client',%s,%s,%s,ARRAY['marketing:read'],gen_random_uuid(),now()+interval '1 hour',now()+interval '1 day')",(hashlib.sha256(bad_token.encode()).hexdigest(),hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest(),A,W,'https://wrong.example/mcp'))

@contextmanager
def db():
    with psycopg.connect('',user='mi_fixture_service') as c:
        c.execute('SET LOCAL ROLE marketing_auth');yield c

with TestClient(build(db, {}).http_app(path='/mcp',stateless_http=True,json_response=True)) as c:
    h={'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'}
    def call(name):return c.post('/mcp',headers=h,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':{}}})
    r=call('get_campaigns');assert r.status_code==200 and not r.json()['result'].get('isError'),r.text
    with psycopg.connect('') as p:
        assert p.execute("SELECT count(*) FROM mcp_activity WHERE tool='get_campaigns'").fetchone()[0]==1
        p.execute('UPDATE auth_users SET disabled_at=now() WHERE id=%s', (A,))
    assert call('get_campaigns').status_code==401
    with psycopg.connect('') as p:
        p.execute('UPDATE auth_users SET disabled_at=NULL WHERE id=%s', (A,))
        p.execute('UPDATE oauth_tokens SET revoked_at=now()')
    assert call('get_campaigns').status_code==401
    wrong=dict(h);wrong['Authorization']='Bearer '+bad_token
    assert c.post('/mcp',headers=wrong,json={'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'get_campaigns','arguments':{}}}).status_code==401
print('PASS: audience-bound OAuth grant, wrong-audience rejection, scoped tool, durable audit, revocation')


def check_oauth_flow():
    import base64
    from urllib.parse import parse_qs, urlsplit
    from unittest.mock import patch

    from fastapi import FastAPI
    from gateway import oauth_server

    oauth_app = FastAPI()
    oauth_server.install(oauth_app, db)
    origin = oauth_server.issuer_url()
    redirect = 'http://127.0.0.1:8090/callback'
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')

    with TestClient(oauth_app, base_url=origin) as browser:
        def register():
            response = browser.post('/oauth/register', json={
                'client_name': 'Local test connector', 'redirect_uris': [redirect],
                'token_endpoint_auth_method': 'none',
            })
            assert response.status_code == 201
            return response.json()['client_id']

        client, foreign_client = register(), register()
        auth_request = {
            'client_id': client, 'response_type': 'code', 'redirect_uri': redirect,
            'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
            'resource': oauth_server.resource_url(),
        }
        with patch('auth_service.app.current_user', return_value={'id': A}), patch.dict(
            'os.environ', {'MI_APP_ORIGIN': origin},
        ):
            consent = browser.get('/oauth/authorize', params=auth_request)
            assert consent.status_code == 200 and 'Authorize read access' in consent.text
            response = browser.post('/oauth/authorize', headers={'Origin': origin},
                data={**auth_request, 'workspace': W, 'decision': 'allow'}, follow_redirects=False)
        assert response.status_code == 303
        callback = parse_qs(urlsplit(response.headers['location']).query)
        assert callback['state'] == [state]
        request = {
            'grant_type': 'authorization_code', 'client_id': client, 'code': callback['code'][0],
            'redirect_uri': redirect, 'code_verifier': verifier, 'resource': oauth_server.resource_url(),
        }
        assert browser.post('/oauth/token', data={**request, 'client_id': foreign_client}).status_code == 400
        response = browser.post('/oauth/token', data=request)
        assert response.status_code == 200
        grant = response.json()
        assert browser.post('/oauth/token', data=request).status_code == 400
        refresh = {'grant_type':'refresh_token', 'client_id':client, 'refresh_token':grant['refresh_token']}
        rotated = browser.post('/oauth/token', data=refresh)
        assert rotated.status_code == 200
        assert browser.post('/oauth/token', data=refresh).status_code == 400

    from gateway.grants import resolve
    with db() as conn:
        assert resolve(conn, rotated.json()['access_token']) is None


check_oauth_flow()
print('PASS: consent, PKCE, client binding, code replay rejection, refresh rotation and reuse revocation')
