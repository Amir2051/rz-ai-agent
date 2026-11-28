import base64
from contextlib import contextmanager
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import httpx

from auth_service import facebook_sources, google_sources


def test_facebook_consent_only_saves_selected_pages(monkeypatch, tmp_path):
    origin = 'https://marketing-stage.safenestt.com'
    workspace = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
    base = f'/v1/workspaces/{workspace}/facebook'
    session = '__Host-mi_session'
    tmp_path.chmod(0o700)
    token_file = tmp_path / 'meta.json'
    token_file.write_text(json.dumps(dict(app_id='123456', config_id='654321', app_secret='fake-secret-value-123')))
    token_file.chmod(0o600)
    monkeypatch.setenv('MI_META_CLIENT_JSON', str(token_file))
    monkeypatch.setenv('MI_APP_ORIGIN', origin)
    monkeypatch.setenv('MI_SOURCE_STORE', str(tmp_path / 'sources.sqlite3'))
    monkeypatch.setenv('MI_TOKEN_ENCRYPTION_KEY', base64.urlsafe_b64encode(b'z'*32).decode())

    @contextmanager
    def db(role):
        assert role == 'marketing_reader'
        def execute(query, params):
            return SimpleNamespace(fetchone=lambda: (1,) if len(params)==2 and str(params[0])==workspace else None)
        yield SimpleNamespace(execute=execute)

    def current_user(request: Request):
        if request.cookies.get(session) not in {'first','other'}:
            raise HTTPException(401)
        return {'id':'owner'}

    def validate_origin(request):
        if request.headers.get('origin') != origin:
            raise HTTPException(403)

    def provider(request):
        if request.url.path.endswith('/oauth/access_token'):
            if request.url.params.get('grant_type'):
                return httpx.Response(200, json={'access_token':'extended-fixture-token'})
            assert request.url.params['redirect_uri']==origin+'/oauth/facebook/callback'
            return httpx.Response(200, json={'access_token':'short-fixture-token'})
        if request.url.path.endswith('/me/accounts'):
            return httpx.Response(200, json={'data':[
                {'id':'123','name':'Selected Page','tasks':['ANALYZE'],'access_token':'page-token'},
                {'id':'456','name':'Unselected Page','tasks':['ANALYZE'],'access_token':'unselected-token'},
                {'id':'789','name':'Restricted Page','tasks':[],'access_token':'restricted-token'},
            ]})
        assert request.headers['Authorization']=='Bearer page-token'
        assert request.url.params['appsecret_proof']
        return httpx.Response(200, json={'id':'123','followers_count':18})

    monkeypatch.setattr(facebook_sources,'client',lambda: httpx.Client(transport=httpx.MockTransport(provider)))
    app = FastAPI()
    router,_ = google_sources.routes(db,current_user,validate_origin,session)
    app.include_router(router)
    with TestClient(app,base_url=origin) as browser, TestClient(app,base_url=origin) as other:
        assert browser.get(base).status_code==401
        browser.cookies.set(session,'first')
        other.cookies.set(session,'other')
        assert browser.get(base).json()=={'configured':True,'pages':[]}
        assert browser.post(base+'/start').status_code==403
        start = browser.post(base+'/start',headers={'Origin':origin})
        query = parse_qs(urlsplit(start.json()['url']).query)
        assert query['config_id']==['654321'] and query['response_type']==['code']
        assert 'fake-secret' not in start.text
        state,=query['state']
        callback = {'state':state,'code':'fixture-code'}
        other.cookies.set(facebook_sources.COOKIE,state)
        assert 'expired' in other.get('/oauth/facebook/callback',params=callback,follow_redirects=False).headers['location']
        finish = browser.get('/oauth/facebook/callback',params=callback,follow_redirects=False)
        grant = finish.headers['location'].split('/')[-1]
        assert 'expired' in browser.get('/oauth/facebook/callback',params=callback,follow_redirects=False).headers['location']
        selection = browser.get('/v1/google-source-selection/'+grant).json()
        assert selection['source']=='Facebook Pages'
        assert selection['properties']==[{'id':'123','name':'Selected Page'},{'id':'456','name':'Unselected Page'}]
        save = '/v1/google-source-selection'
        assert browser.post(save,headers={'Origin':origin},json={'grant':grant,'properties':['789']}).status_code==422
        assert browser.post(save,headers={'Origin':origin},json={'grant':grant,'properties':['123']}).json()=={'connected':1}
        assert browser.post(save,headers={'Origin':origin},json={'grant':grant,'properties':['456']}).status_code==404
        assert browser.get(base+'/report?page=456').status_code==404
        assert browser.get(base+'/report?page=123').json()=={'metrics':{'followers':18}}
        assert browser.get(base).json()['pages']==[{'id':'123','name':'Selected Page'}]
