import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import httpx

from auth_service import google_sources, tiktok_sources


class TikTokConnectorTest(unittest.TestCase):
    def test_selection_is_session_bound_and_refresh_rotation_is_persisted(self):
        origin = 'https://marketing-stage.safenestt.com'
        workspace = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        address = '/v1/workspaces/' + workspace + '/tiktok'
        session = '__Host-mi_session'
        refreshes = []
        video_responses = []

        @contextmanager
        def db(role):
            assert role == 'marketing_reader'

            def execute(query, params):
                return SimpleNamespace(fetchone=lambda: (1,) if len(params) == 2 and str(params[0]) == workspace else None)
            yield SimpleNamespace(execute=execute)

        def user(request: Request):
            if request.cookies.get(session) not in {'first', 'other'}:
                raise HTTPException(401)
            return {'id': 'owner'}

        def check_origin(request):
            if request.headers.get('origin') != origin:
                raise HTTPException(403)

        def provider(request):
            if request.url.path == '/v2/oauth/token/':
                params = parse_qs(request.content.decode())
                assert params['client_secret'] == ['fixture-secret']
                refresh = params['grant_type'] == ['refresh_token']
                if refresh:
                    refreshes.append(params['refresh_token'][0])
                else:
                    assert params['redirect_uri'] == [origin + tiktok_sources.CALLBACK_PATH]
                return httpx.Response(200, json={
                    'open_id': 'fake-account', 'scope': 'user.info.basic,video.list',
                    'access_token': 'access-after-rotation' if refresh else 'access-before-rotation',
                    'refresh_token': 'fixture-rotated' if refresh else 'fixture-original',
                    'expires_in': 900 if refresh else 15, 'refresh_expires_in': 3600,
                })
            if request.url.path == '/v2/user/info/':
                return httpx.Response(200, json={'data': {'user': {'open_id': 'fake-account', 'display_name': 'Test channel'}}})
            if request.url.path == '/v2/oauth/revoke/':
                assert parse_qs(request.content.decode())['token'] == ['access-after-rotation']
                return httpx.Response(200)
            assert request.headers['Authorization'] == 'Bearer access-after-rotation'
            if video_responses:
                return video_responses.pop(0)
            return httpx.Response(200, json={'data': {'videos': [
                {'id': 'one', 'view_count': 5, 'share_count': 2},
                {'id': 'two', 'view_count': 10},
            ]}, 'error': {'code': 'ok'}})

        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            credential = root / 'tiktok.json'
            credential.write_text(json.dumps({'client_key': 'fixture-key', 'client_secret': 'fixture-secret'}))
            credential.chmod(0o600)
            env = {'MI_SOURCE_STORE': str(root / 'connections.sqlite3'), 'MI_APP_ORIGIN': origin,
                   'MI_TIKTOK_CLIENT_JSON': str(credential), 'MI_TOKEN_ENCRYPTION_KEY': base64.urlsafe_b64encode(b'z'*32).decode()}
            with patch.dict(os.environ, env), patch.object(tiktok_sources, 'client', lambda: httpx.Client(transport=httpx.MockTransport(provider))):
                app = FastAPI()
                router, _ = google_sources.routes(db, user, check_origin, session)
                app.include_router(router)
                with TestClient(app, base_url=origin) as browser, TestClient(app, base_url=origin) as other:
                    self.assertEqual(browser.get(address).status_code, 401)
                    browser.cookies.set(session, 'first')
                    other.cookies.set(session, 'other')
                    self.assertEqual(browser.get(address).json(), {'configured':True,'accounts':[]})
                    start = browser.post(address+'/start', headers={'Origin':origin})
                    self.assertEqual(start.status_code, 200)
                    query = parse_qs(urlsplit(start.json()['url']).query)
                    self.assertEqual(set(query['scope'][0].split(',')), set(tiktok_sources.SCOPES))
                    state, = query['state']
                    callback = {'state':state, 'code':'fixture-code'}
                    other.cookies.set(tiktok_sources.COOKIE, state)
                    denied = other.get(tiktok_sources.CALLBACK_PATH, params=callback, follow_redirects=False)
                    self.assertIn('expired', denied.headers['location'])
                    finish = browser.get(tiktok_sources.CALLBACK_PATH, params=callback, follow_redirects=False)
                    grant = finish.headers['location'].split('/')[-1]
                    replay = browser.get(tiktok_sources.CALLBACK_PATH, params=callback, follow_redirects=False)
                    self.assertIn('expired', replay.headers['location'])
                    selection = browser.get('/v1/google-source-selection/'+grant).json()
                    self.assertEqual(selection['source'], 'TikTok')
                    self.assertEqual(selection['properties'], [{'id':'fake-account','name':'Test channel'}])
                    result = browser.post('/v1/google-source-selection', headers={'Origin':origin},
                                          json={'grant':grant,'properties':['fake-account']})
                    self.assertEqual(result.json(), {'connected':1})
                    self.assertEqual(browser.get(address+'/report?account=not-saved').status_code, 404)
                    live = '/v1/workspaces/' + workspace + '/live'
                    report_url = live+'/tiktok/metrics?account=fake-account'
                    self.assertIsNone(browser.get(live+'/accounts').json()[0]['last_sync'])
                    self.assertEqual(browser.get(live+'/tiktok/metrics?account=not-saved').status_code, 404)
                    video_responses.append(httpx.Response(503))
                    failed = browser.get(report_url)
                    self.assertEqual(failed.status_code, 502)
                    self.assertIn('unavailable', failed.json()['detail'])
                    self.assertIsNone(browser.get(live+'/accounts').json()[0]['last_sync'])
                    video_responses.append(httpx.Response(200, json={'data':{'videos':[]}}))
                    empty = browser.get(report_url).json()
                    self.assertEqual(empty['videos'], [])
                    self.assertEqual(empty['metrics'], {'videos_sampled':0})
                    self.assertEqual(browser.get(live+'/accounts').json()[0]['last_sync'], empty['last_sync'])
                    foreign = live.replace(workspace, 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
                    self.assertEqual(browser.get(foreign+'/accounts').status_code, 404)
                    for _ in range(2):
                        result = browser.get(address+'/report?account=fake-account')
                        self.assertEqual(result.json()['metrics'], {'videos_sampled':2, 'view_count':15})
                        self.assertEqual(result.json()['profile']['display_name'], 'Test channel')
                        self.assertFalse(result.json()['profile_stats_scope_granted'])
                        self.assertEqual(result.json()['videos'][0], {'id':'one', 'view_count':5, 'share_count':2})
                    self.assertEqual(refreshes, ['fixture-original'])
                    disconnect = address + '/accounts/fake-account'
                    self.assertEqual(browser.delete(disconnect).status_code, 403)
                    self.assertEqual(browser.delete(disconnect, headers={'Origin':origin}).json(), {'disconnected':True})
                    self.assertEqual(browser.get(address+'/report?account=fake-account').status_code, 404)


def test_approved_profile_scope_requests_provider_follower_stat():
    def provider(request):
        assert request.url.path == '/v2/user/info/'
        assert 'follower_count' in request.url.params['fields'].split(',')
        return httpx.Response(200, json={'data':{'user':{
            'open_id':'test-account','display_name':'Test','follower_count':47,'likes_count':'invalid',
        }}})

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        profile = tiktok_sources.profile(client, {
            'open_id':'test-account','access_token':'fixture','scopes':[tiktok_sources.STATS_SCOPE],
        })
    assert profile['follower_count'] == 47
    assert 'likes_count' not in profile
