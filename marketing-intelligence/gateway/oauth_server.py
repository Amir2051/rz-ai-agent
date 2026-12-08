"""OAuth 2.1 authorization server for the protected MCP resource.

Implements RFC 8414 discovery, RFC 9728 protected-resource metadata, RFC 7591
client registration, authorization-code + PKCE S256, audience-bound opaque
tokens, refresh rotation with reuse detection, and RFC 7009 revocation.
"""
import base64, hashlib, hmac, os, re, secrets
from datetime import datetime, timezone
from html import escape
from uuid import uuid4
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse


LOGIN_RETURN_COOKIE = '__Host-mi_mcp_login'
AUTH_PATH = '/oauth/authorize'
AUTH_PARAMETERS = ('response_type', 'state', 'code_challenge', 'code_challenge_method',
                   'resource', 'scope', 'client_id', 'redirect_uri')
TOKEN_AUTH_METHODS = ('client_secret_post', 'client_secret_basic', 'none')


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issuer_url():
    return (os.getenv('MI_APP_ORIGIN', '').strip() or 'https://marketing.safenestt.com').rstrip('/')


def resource_url():
    return (os.getenv('MI_MCP_RESOURCE', '').strip() or issuer_url() + '/mcp')


def _oauth(conn):
    conn.execute('SET LOCAL ROLE marketing_oauth')


def _valid_redirect(uri):
    try:
        p = urlparse(uri)
    except Exception:
        return False
    if p.fragment or p.username or p.password:
        return False
    if p.scheme == 'https':
        return bool(p.netloc)
    if p.scheme == 'http':
        return p.hostname in ('127.0.0.1', 'localhost', '::1')
    return False


def _client_auth(db, client_id, client_secret, authorization):
    if authorization and authorization.lower().startswith('basic '):
        try:
            encoded = authorization.split(None, 1)[1]
            user, secret = base64.b64decode(encoded, validate=True).decode().split(':', 1)
        except (ValueError, IndexError):
            raise HTTPException(401, 'invalid_client') from None
        if client_secret or (client_id and client_id != user):
            raise HTTPException(401, 'invalid_client')
        client_id, client_secret = user, secret
    if not isinstance(client_id, str) or not 1 <= len(client_id) <= 200:
        raise HTTPException(401, 'invalid_client')
    with db() as conn:
        _oauth(conn)
        row = conn.execute('SELECT client_secret_hash FROM oauth_clients WHERE client_id=%s', (client_id,)).fetchone()
    if not row:
        raise HTTPException(401, 'invalid_client')
    expected = row[0]
    if expected is None and not client_secret and not authorization:
        return client_id
    if (not expected or not isinstance(client_secret, str) or not 1 <= len(client_secret) <= 512
            or not hmac.compare_digest(expected, digest(client_secret))):
        raise HTTPException(401, 'invalid_client')
    return client_id


def _workspaces_for(db, user_id):
    with db() as conn:
        conn.execute('SET LOCAL ROLE marketing_reader')
        conn.execute("SELECT set_config('app.user_id',%s,true)", (str(user_id),))
        return conn.execute("""
            SELECT w.id::text,w.name FROM workspaces w
            JOIN organization_members m ON m.organization_id=w.organization_id
            WHERE m.user_id=%s AND m.role IN ('owner','admin')
            ORDER BY w.name,w.id
        """, (user_id,)).fetchall()


def _consent_page(client_name, parameters, workspaces):
    hidden = ''.join(f'<input type="hidden" name="{name}" value="{escape(value)}">'
                     for name, value in parameters.items())
    options = ''.join(f'<option value="{escape(workspace)}">{escape(name)}</option>'
                      for workspace, name in workspaces)
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Connect to SafeNestT Marketing</title></head><body><main>
        <h1>Authorize a Marketing connector</h1>
        <p>{escape(client_name)} requests read access to one workspace's marketing data.</p>
        <p>Redirect destination: {escape(parameters['redirect_uri'])}</p>
        <form method="post" action="{AUTH_PATH}">{hidden}
        <label>Workspace <select name="workspace">{options}</select></label>
        <button name="decision" value="allow">Authorize read access</button>
        <button name="decision" value="deny">Cancel</button>
        </form></main></body></html>""", headers={'Content-Security-Policy':
        "default-src 'none'; form-action 'self'; frame-ancestors 'none'"})


def install(app, db):
    router = APIRouter()

    @router.get('/.well-known/oauth-protected-resource')
    @router.get('/.well-known/oauth-protected-resource/mcp')
    def protected_resource():
        return {'resource': resource_url(), 'authorization_servers': [issuer_url()],
                'scopes_supported': ['marketing:read'],
                'bearer_methods_supported': ['header']}

    @router.get('/.well-known/oauth-authorization-server')
    def authorization_server():
        issuer = issuer_url()
        return {'issuer': issuer,
                'authorization_endpoint': issuer + '/oauth/authorize',
                'token_endpoint': issuer + '/oauth/token',
                'registration_endpoint': issuer + '/oauth/register',
                'revocation_endpoint': issuer + '/oauth/revoke',
                'response_types_supported': ['code'],
                'grant_types_supported': ['authorization_code', 'refresh_token'],
                'code_challenge_methods_supported': ['S256'],
                'token_endpoint_auth_methods_supported': list(TOKEN_AUTH_METHODS),
                'scopes_supported': ['marketing:read'],
                'authorization_response_iss_parameter_supported': True}

    @router.post('/oauth/register', status_code=201)
    async def register(request: Request):
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, 'invalid_request')
        if not isinstance(body, dict):
            raise HTTPException(400, 'invalid_client_metadata')
        method = body.get('token_endpoint_auth_method', 'client_secret_post')
        if method not in TOKEN_AUTH_METHODS:
            raise HTTPException(400, 'invalid_client_metadata')
        name = body.get('client_name', '')
        uris = body.get('redirect_uris', [])
        if not isinstance(name, str) or not 1 <= len(name) <= 200 or not isinstance(uris, list) or not uris:
            raise HTTPException(400, 'invalid_client_metadata')
        if len(uris) > 10 or any(not isinstance(u, str) or not _valid_redirect(u) for u in uris):
            raise HTTPException(400, 'invalid_redirect_uri')
        client_id = secrets.token_urlsafe(24)
        secret = None if method == 'none' else secrets.token_urlsafe(32)
        with db() as conn:
            _oauth(conn)
            conn.execute('INSERT INTO oauth_clients(client_id,client_secret_hash,name,redirect_uris) VALUES (%s,%s,%s,%s)',
                         (client_id, digest(secret) if secret else None, name, uris))
        return {'client_id': client_id, **({'client_secret': secret} if secret else {}), 'client_name': name,
                'redirect_uris': uris, 'grant_types': ['authorization_code', 'refresh_token'],
                'response_types': ['code'], 'token_endpoint_auth_method': method}

    @router.get(AUTH_PATH)
    @router.post(AUTH_PATH)
    async def authorize(request: Request):
        from auth_service.app import current_user, origin
        submission = request.method == 'POST'
        if submission:
            origin(request)
        params = await request.form() if submission else request.query_params
        q = {name: params[name] for name in AUTH_PARAMETERS if name in params}
        if any(not isinstance(v, str) or len(v) > 2048 for v in q.values()):
            raise HTTPException(400, 'invalid_request')
        try:
            user = current_user(request)
        except HTTPException as exc:
            if submission or exc.status_code != 401:
                raise
            response = RedirectResponse(issuer_url() + '/', status_code=303)
            encoded = urlencode(q)
            if len(encoded) <= 2800:
                response.set_cookie(LOGIN_RETURN_COOKIE, encoded, max_age=600, path='/',
                                    secure=True, httponly=True, samesite='lax')
            return response
        if q.get('response_type') != 'code':
            raise HTTPException(400, 'unsupported_response_type')
        state = q.get('state', '')
        if not isinstance(state, str) or not 20 <= len(state) <= 256:
            raise HTTPException(400, 'invalid_state')
        challenge = q.get('code_challenge', '')
        if q.get('code_challenge_method') != 'S256' or not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', challenge):
            raise HTTPException(400, 'PKCE S256 required')
        resource = q.get('resource', resource_url())
        if resource != resource_url():
            raise HTTPException(400, 'invalid_resource')
        scopes = [s for s in q.get('scope', 'marketing:read').split() if s]
        if not scopes or any(s != 'marketing:read' for s in scopes):
            raise HTTPException(400, 'invalid_scope')
        with db() as conn:
            _oauth(conn)
            row = conn.execute('SELECT redirect_uris,name FROM oauth_clients WHERE client_id=%s', (q.get('client_id', ''),)).fetchone()
        if not row or q.get('redirect_uri') not in list(row[0]):
            raise HTTPException(400, 'invalid_client')
        workspaces = _workspaces_for(db, user['id'])
        if not workspaces:
            raise HTTPException(403, 'No manageable workspace available')
        if not submission:
            return _consent_page(row[1], q, workspaces)
        workspace = params.get('workspace')
        if workspace not in {workspace_id for workspace_id, _ in workspaces}:
            raise HTTPException(403, 'Workspace not available')
        redirect = q['redirect_uri'] + ('&' if '?' in q['redirect_uri'] else '?')
        if params.get('decision') == 'deny':
            return RedirectResponse(redirect + urlencode({
                'error': 'access_denied', 'state': state, 'iss': issuer_url(),
            }), status_code=303)
        if params.get('decision') != 'allow':
            raise HTTPException(400, 'Authorization decision required')
        code = secrets.token_urlsafe(32)
        with db() as conn:
            _oauth(conn)
            conn.execute(
                'INSERT INTO oauth_codes(code_hash,client_id,user_id,workspace_id,redirect_uri,'
                'code_challenge,resource,scopes,expires_at,family_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now()+interval \'5 minutes\',%s)',
                (digest(code), q['client_id'], user['id'], workspace, q['redirect_uri'],
                 challenge, resource, scopes, str(uuid4())),
            )
        return RedirectResponse(redirect + urlencode({
            'code': code, 'state': state, 'iss': issuer_url(),
        }), status_code=303)

    async def _form(request):
        ctype = request.headers.get('content-type', '')
        if 'application/json' in ctype:
            try:
                data = await request.json()
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        form = await request.form()
        return dict(form)

    def _issue(conn, client_id, user_id, workspace, audience, scopes, family_id):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        conn.execute(
            'INSERT INTO oauth_tokens(token_hash,refresh_hash,client_id,user_id,workspace_id,audience,scopes,family_id,'
            'expires_at,refresh_expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now()+interval \'15 minutes\',now()+interval \'30 days\')',
            (digest(access), digest(refresh), client_id, user_id, workspace, audience, scopes, str(family_id)),
        )
        return {'access_token': access, 'refresh_token': refresh, 'token_type': 'Bearer',
                'expires_in': 900, 'scope': ' '.join(scopes)}

    @router.post('/oauth/token')
    async def token(request: Request):
        try:
            result = await issue_token(request)
        except HTTPException as exc:
            if exc.status_code not in (400, 401):
                raise
            result = JSONResponse({'error': exc.detail}, status_code=exc.status_code)
        if isinstance(result, JSONResponse):
            return result
        return JSONResponse(result)

    async def issue_token(request):
        body = await _form(request)
        grant = body.get('grant_type')
        client_id = _client_auth(db, body.get('client_id', ''), body.get('client_secret'),
                                 request.headers.get('authorization'))
        if body.get('resource', resource_url()) != resource_url():
            raise HTTPException(400, 'invalid_target')
        with db() as conn:
            _oauth(conn)
            if grant == 'authorization_code':
                code = body.get('code')
                if not isinstance(code, str) or not 1 <= len(code) <= 512:
                    raise HTTPException(400, 'invalid_grant')
                row = conn.execute(
                    'SELECT code_hash,user_id::text,workspace_id::text,redirect_uri,code_challenge,resource,scopes,family_id '
                    'FROM oauth_codes WHERE code_hash=%s AND client_id=%s AND consumed_at IS NULL AND expires_at>now()',
                    (digest(code), client_id),
                ).fetchone()
                if not row or row[3] != body.get('redirect_uri') or row[5] != resource_url():
                    raise HTTPException(400, 'invalid_grant')
                verifier = body.get('code_verifier', '')
                if not isinstance(verifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', verifier):
                    raise HTTPException(400, 'invalid_grant')
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
                if not hmac.compare_digest(challenge, row[4]):
                    raise HTTPException(400, 'invalid_grant')
                consumed = conn.execute('UPDATE oauth_codes SET consumed_at=now() WHERE code_hash=%s AND consumed_at IS NULL RETURNING code_hash', (row[0],)).fetchone()
                if not consumed:
                    raise HTTPException(400, 'invalid_grant')
                return _issue(conn, client_id, row[1], row[2], row[5], list(row[6]), row[7])
            if grant == 'refresh_token':
                refresh = body.get('refresh_token')
                if not isinstance(refresh, str) or not 1 <= len(refresh) <= 512:
                    raise HTTPException(400, 'invalid_grant')
                row = conn.execute(
                    'SELECT token_hash,user_id::text,workspace_id::text,audience,scopes,family_id,revoked_at,refresh_expires_at '
                    'FROM oauth_tokens WHERE refresh_hash=%s AND client_id=%s FOR UPDATE',
                    (digest(refresh), client_id),
                ).fetchone()
                if not row or row[3] != resource_url():
                    raise HTTPException(400, 'invalid_grant')
                if row[6] is not None or row[7] <= datetime.now(timezone.utc):
                    conn.execute('UPDATE oauth_tokens SET revoked_at=now() WHERE family_id=%s AND revoked_at IS NULL', (row[5],))
                    return JSONResponse({'error': 'invalid_grant'}, status_code=400)
                conn.execute('UPDATE oauth_tokens SET revoked_at=now() WHERE token_hash=%s', (row[0],))
                return _issue(conn, client_id, row[1], row[2], row[3], list(row[4]), row[5])
        raise HTTPException(400, 'unsupported_grant_type')

    @router.post('/oauth/revoke', status_code=200)
    async def revoke(request: Request):
        body = await _form(request)
        token = body.get('token', '')
        if not isinstance(token, str) or not token:
            return JSONResponse({}, status_code=200)
        with db() as conn:
            _oauth(conn)
            conn.execute('UPDATE oauth_tokens SET revoked_at=now() WHERE token_hash=%s OR refresh_hash=%s',
                         (digest(token), digest(token)))
        return JSONResponse({}, status_code=200)

    app.include_router(router)
