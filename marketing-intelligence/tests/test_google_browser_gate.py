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
