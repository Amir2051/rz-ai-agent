from unittest.mock import patch
from fastapi.testclient import TestClient
from auth_service.app import app

def test_google_disabled():
    with patch.dict('os.environ', {'MI_LOGIN_ENABLED':'0','MI_REGISTRATION_ENABLED':'0'}):
        c=TestClient(app,base_url='https://marketing.safenestt.com')
        assert c.get('/oauth/google/start').status_code==503
        assert c.get('/oauth/google/callback?state=x&code=y').status_code==503

def test_google_browser_state_required():
    with patch.dict('os.environ', {'MI_LOGIN_ENABLED':'1','MI_REGISTRATION_ENABLED':'1'}):
        c=TestClient(app,base_url='https://marketing.safenestt.com')
        assert c.get('/oauth/google/callback?state=x&code=y').status_code==400
        c.cookies.set('__Host-mi_google_state','wrong')
        assert c.get('/oauth/google/callback?state=x&code=y').status_code==400


def test_google_credentials_and_authorization_use_the_staging_callback(monkeypatch, tmp_path):
    import json
    from urllib.parse import parse_qs, urlsplit

    import pytest
    from auth_service import google_login, google_sources

    monkeypatch.setenv('MI_APP_ORIGIN', 'https://marketing-stage.safenestt.com')
    token_file = tmp_path / 'google.json'
    web = {'client_id': 'fixture', 'client_secret': 'fixture',
           'redirect_uris': [google_login.CALLBACK]}
    token_file.write_text(json.dumps({'web': web}))
    token_file.chmod(0o600)
    with pytest.raises(ValueError):
        google_login.config(token_file)

    expected = 'https://marketing-stage.safenestt.com/oauth/google/callback'
    web['redirect_uris'].append(expected)
    token_file.write_text(json.dumps({'web': web}))
    config = google_login.config(token_file)
    login = google_login.prepare(config['client_id'])['url']
    source = google_sources._authorize(config['client_id'], 'fixture', 'state', 'verifier')
    for url in (login, source):
        params = parse_qs(urlsplit(url).query)
        assert params['redirect_uri'] == [expected]
        assert params['code_challenge_method'] == ['S256']


def test_staging_owner_enrollment_requires_valid_password(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from auth_service import app as auth

    origin = 'https://marketing-stage.safenestt.com'
    monkeypatch.setenv('MI_APP_ORIGIN', origin)
    monkeypatch.setenv('MI_STAGING_OWNER_ENROLLMENT', '1')
    monkeypatch.setenv('MI_LOGIN_ENABLED', '1')
    monkeypatch.setattr(auth, 'throttle', lambda _: None)
    monkeypatch.setattr(auth, 'hasher', SimpleNamespace(verify=lambda _, value: value == 'a valid fixture password'))
    monkeypatch.setattr(auth.activation, 'has_confirmed_mfa', lambda *_: False)
    monkeypatch.setattr(auth.activation, 'create_challenge',
                        lambda _, __, *, owner_enrollment: 'enrollment' if owner_enrollment else 'wrong')

    @contextmanager
    def db():
        def execute(_sql, parameters):
            return SimpleNamespace(fetchone=lambda: ('fixture-id', parameters[0], 'fixture-hash'))
        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(auth, 'db', db)
    with TestClient(auth.app, base_url=origin) as client:
        def login(password):
            return client.post('/v1/auth/login', headers={'Origin': origin},
                               json={'email': auth.activation.OWNER, 'password': password})

        rejected = login('an invalid fixture password')
        assert rejected.status_code == 401
        assert 'set-cookie' not in rejected.headers
        pending = login('a valid fixture password')
        assert pending.json() == {'mfa_required': True, 'owner_enrollment': True}
        assert pending.cookies[auth.CHALLENGE] == 'enrollment'
        assert auth.COOKIE not in pending.cookies


def test_disabled_mfa_routes_do_not_accept_existing_challenges(monkeypatch):
    from auth_service import app as auth

    origin = 'https://marketing-stage.safenestt.com'
    monkeypatch.setenv('MI_APP_ORIGIN', origin)
    monkeypatch.setenv('MI_MFA_ENABLED', '0')
    with TestClient(auth.app, base_url=origin) as client:
        client.cookies.set(auth.CHALLENGE, 'previous-challenge')
        for action in ('enroll', 'confirm', 'verify'):
            response = client.post('/v1/auth/mfa/' + action, json={'code': '123456'},
                                   headers={'Origin': origin})
            assert response.status_code == 404
