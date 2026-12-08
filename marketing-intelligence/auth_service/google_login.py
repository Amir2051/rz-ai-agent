"""Prepare Google OIDC requests for the configured Marketing origin."""
import json,os,stat,secrets,hashlib,base64
from pathlib import Path
from urllib.parse import urlencode, urlsplit
CALLBACK_PATH = '/oauth/google/callback'
DEFAULT_ORIGIN = 'https://marketing.safenestt.com'
CALLBACK = DEFAULT_ORIGIN + CALLBACK_PATH


def callback():
    origin = os.getenv('MI_APP_ORIGIN', DEFAULT_ORIGIN).rstrip('/')
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError('Invalid Marketing origin')
    return origin + CALLBACK_PATH

def config(path):
    p=Path(path)
    if p.is_symlink() or stat.S_IMODE(p.stat().st_mode)!=0o600 or p.stat().st_uid!=os.getuid():raise ValueError('Unsafe credential file')
    d=json.loads(p.read_text())['web']
    if callback() not in d.get('redirect_uris',[]) or not d.get('client_id') or not d.get('client_secret'):raise ValueError('Invalid Google configuration')
    return d

def prepare(client_id):
    state,nonce,verifier=(secrets.token_urlsafe(32) for _ in range(3))
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    url='https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(dict(client_id=client_id,redirect_uri=callback(),response_type='code',scope='openid email profile',state=state,nonce=nonce,code_challenge=challenge,code_challenge_method='S256'))
    return dict(url=url,state=state,nonce=nonce,verifier=verifier)
