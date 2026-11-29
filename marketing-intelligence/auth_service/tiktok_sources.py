"""Workspace-scoped TikTok consent and read-only Display API reporting."""
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
from time import time
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
import httpx

from auth_service import activation

SOURCE = 'tiktok'
DISPLAY_NAME = 'TikTok'
RESOURCE = '/v1/workspaces/{workspace}/tiktok'
CALLBACK_PATH = '/oauth/tiktok/callback'
PHASE = 'tiktok-authorize'
COOKIE = '__Host-mi_tiktok_source'
EXPIRY = 600
SCOPES = ('user.info.basic', 'video.list')
STATS_SCOPE = 'user.info.stats'
PROFILE_METRICS = ('follower_count', 'following_count', 'likes_count', 'video_count')
API = 'https://open.tiktokapis.com'
METRICS = ('view_count', 'like_count', 'comment_count', 'share_count')
IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,200}')
logger = logging.getLogger('uvicorn.error')


def callback():
    origin = os.getenv('MI_APP_ORIGIN', '').rstrip('/')
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment):
        raise HTTPException(503, 'TikTok OAuth origin is not configured')
    return origin + CALLBACK_PATH


def config():
    try:
        path = Path(os.environ['MI_TIKTOK_CLIENT_JSON'])
        if not path.is_absolute():
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 8192):
                raise ValueError
            values = json.load(stream)
        result = {key: values[key] for key in ('client_key', 'client_secret')}
        if not all(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{5,160}', value)
                   for value in result.values()):
            raise ValueError
        return result
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(503, 'TikTok OAuth is not configured') from None


def client():
    return httpx.Client(timeout=8, follow_redirects=False, trust_env=False)


def payload(response):
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError('Invalid TikTok response')
    error = result.get('error')
    if error and (not isinstance(error, dict) or error.get('code') != 'ok'):
        raise ValueError('TikTok API reported an error')
    return result


def token_grant(provider, credentials, **parameters):
    result = payload(provider.post(API + '/v2/oauth/token/', data={**credentials, **parameters}))
    scopes = result['scope'].split(',')
    if not set(SCOPES).issubset(scopes):
        raise ValueError('TikTok did not grant the required read scopes')
    account = result['open_id']
    if not isinstance(account, str) or not IDENTIFIER.fullmatch(account):
        raise ValueError('Invalid TikTok account')
    grant = {'open_id': account, 'scopes': scopes}
    for name in ('access_token', 'refresh_token'):
        token = result[name]
        if not isinstance(token, str) or not 1 <= len(token) <= 8192:
            raise ValueError('Invalid TikTok token')
        grant[name] = token
    for name in ('expires_in', 'refresh_expires_in'):
        if type(result[name]) is not int or result[name] <= 0:
            raise ValueError('Invalid TikTok token expiry')
    now = int(time())
    grant['expires_at'] = now + result['expires_in']
    grant['refresh_expires_at'] = now + result['refresh_expires_in']
    return grant


def bearer(grant):
    return {'Authorization': 'Bearer ' + grant['access_token']}


def profile(provider, grant):
    fields = ('open_id', 'display_name')
    if STATS_SCOPE in grant.get('scopes', ()):
        fields += PROFILE_METRICS
    user = payload(provider.get(API + '/v2/user/info/', headers=bearer(grant),
                                params={'fields': ','.join(fields)}))['data']['user']
    name = user.get('display_name')
    if user.get('open_id') != grant['open_id'] or not isinstance(name, str) or not 1 <= len(name) <= 500:
        raise ValueError('Invalid TikTok profile')
    result = {'open_id': grant['open_id'], 'display_name': name}
    for field in fields[2:]:
        value = user.get(field)
        if type(value) is int and value >= 0:
            result[field] = value
    return result


def video_report(provider, grant):
    fields = ('id', 'title', 'create_time', *METRICS)
    data = payload(provider.post(API + '/v2/video/list/', headers=bearer(grant),
                                 params={'fields': ','.join(fields)},
                                 json={'max_count': 20}))['data']
    videos = data['videos']
    if not isinstance(videos, list) or len(videos) > 20:
        raise ValueError('Invalid TikTok video list')
    rows = []
    for row in videos:
        if not isinstance(row, dict) or not IDENTIFIER.fullmatch(str(row.get('id', ''))):
            raise ValueError('Invalid TikTok video')
        video = {'id': str(row['id'])}
        if isinstance(row.get('title'), str):
            video['title'] = row['title'][:500]
        for field in ('create_time', *METRICS):
            value = row.get(field)
            if type(value) is int and value >= 0:
                video[field] = value
        rows.append(video)
    metrics = {'videos_sampled': len(rows)}
    for metric in METRICS:
        if rows and all(metric in row for row in rows):
            metrics[metric] = sum(row[metric] for row in rows)
    return {'metrics': metrics, 'videos': rows, 'has_more': data.get('has_more') is True}


def register(router, current_user, origin, require_manager, session, store, protect, reveal):
    @router.get(RESOURCE)
    def status(workspace: UUID, user=Depends(current_user)):
        require_manager(workspace, user)
        try:
            config()
            callback()
        except HTTPException:
            return {'configured': False, 'accounts': []}
        with store() as conn:
            rows = conn.execute("""SELECT property_id,name FROM connections
                WHERE workspace=? AND source=? ORDER BY name,property_id""", (str(workspace), SOURCE)).fetchall()
        return {'configured': True, 'accounts': [{'id': account, 'name': name} for account, name in rows]}

    @router.post(RESOURCE + '/start')
    def start(workspace: UUID, request: Request, user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        credentials = config()
        state = secrets.token_urlsafe(32)
        key, sid, now = activation.digest(state), session(request), int(time())
        url = 'https://www.tiktok.com/v2/auth/authorize/?' + urlencode({
            'client_key': credentials['client_key'], 'redirect_uri': callback(),
            'scope': ','.join((*SCOPES, STATS_SCOPE) if os.getenv('MI_TIKTOK_PROFILE_STATS') == '1' else SCOPES), 'state': state, 'response_type': 'code',
        })
        with store() as conn:
            conn.execute('DELETE FROM pending WHERE expires_at<=? OR (session_digest=? AND phase=?)', (now, sid, PHASE))
            conn.execute('INSERT INTO pending VALUES (?,?,?,?,?)',
                         (key, PHASE, sid, now+EXPIRY, protect(str(workspace), key)))
        response = JSONResponse({'url': url}, headers={'Cache-Control': 'no-store'})
        response.set_cookie(COOKIE, state, max_age=EXPIRY, path='/', secure=True, httponly=True, samesite='lax')
        logger.info('TikTok OAuth started')
        return response

    @router.get(CALLBACK_PATH)
    def finish(request: Request):
        def back(path):
            response = RedirectResponse(path, status_code=303, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
            response.delete_cookie(COOKIE, path='/', secure=True, httponly=True, samesite='lax')
            return response

        state, cookie = request.query_params.get('state', ''), request.cookies.get(COOKIE, '')
        if len(state) != 43 or not hmac.compare_digest(state.encode(), cookie.encode()):
            logger.info(
                'TikTok OAuth callback did not match browser state (state_shape=%s, cookie_present=%s)',
                len(state) == 43, bool(cookie),
            )
            return back('/?tiktok=expired#connected')
        step = 'session'
        try:
            user, sid, key = current_user(request), session(request), activation.digest(state)
            step = 'pending_request'
            with store() as conn:
                row = conn.execute("""DELETE FROM pending WHERE id=? AND phase=? AND session_digest=?
                    AND expires_at>? RETURNING payload""", (key, PHASE, sid, int(time()))).fetchone()
            if not row:
                logger.info('TikTok OAuth callback found no unexpired request for this session')
                return back('/?tiktok=expired#connected')
            step = 'workspace'
            workspace = reveal(row[0], key)
            require_manager(UUID(workspace), user)
            if request.query_params.get('error'):
                logger.info('TikTok OAuth provider declined the request')
                return back('/?tiktok=denied#connected')
            code = request.query_params.get('code', '')
            if not 1 <= len(code) <= 4096:
                logger.info('TikTok OAuth callback did not contain an authorization code')
                return back('/?tiktok=failed#connected')
            step = 'token_exchange'
            with client() as provider:
                grant = token_grant(provider, config(), grant_type='authorization_code',
                                    code=code, redirect_uri=callback())
                step = 'profile'
                name = profile(provider, grant)['display_name']
            step = 'account_selection'
            account = grant['open_id']
            pick = secrets.token_urlsafe(32)
            key = activation.digest(pick)
            record = dict(workspace=workspace, source=SOURCE, properties={account: name},
                          account_credentials={account: grant})
            with store() as conn:
                conn.execute('INSERT INTO pending VALUES (?,?,?,?,?)',
                             (key, 'select', sid, int(time())+EXPIRY, protect(record, key)))
            logger.info('TikTok OAuth account selection prepared')
            return back('/#connected/' + pick)
        except (HTTPException, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            logger.info('TikTok OAuth failed during %s', step)
            return back('/?tiktok=failed#connected')

    def credential(workspace, account, provider):
        params = (str(workspace), SOURCE, account)
        label = json.dumps(list(params), separators=(',', ':'))
        query = 'SELECT credential FROM connections WHERE workspace=? AND source=? AND property_id=?'

        def read(conn):
            row = conn.execute(query, params).fetchone()
            if not row:
                raise HTTPException(404, 'TikTok account not connected')
            value = reveal(row[0], label)
            if value['open_id'] != account:
                raise ValueError('TikTok account mismatch')
            return value

        with store() as conn:
            grant = read(conn)
        if grant['expires_at'] > int(time()) + 30:
            return grant

        # The provider rotates refresh tokens. Serialize refreshes across application workers.
        with store() as conn:
            conn.execute('BEGIN IMMEDIATE')
            grant = read(conn)
            if grant['expires_at'] > int(time()) + 30:
                return grant
            if grant['refresh_expires_at'] <= int(time()):
                raise HTTPException(502, 'Reconnect TikTok to refresh access')
            rotated = token_grant(provider, config(), grant_type='refresh_token', refresh_token=grant['refresh_token'])
            if rotated['open_id'] != account:
                raise ValueError('TikTok account mismatch')
            conn.execute('UPDATE connections SET credential=? WHERE workspace=? AND source=? AND property_id=?',
                         (protect(rotated, label), *params))
            return rotated

    @router.delete(RESOURCE + '/accounts/{account}')
    def disconnect(workspace: UUID, account: str, request: Request, user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        params = (str(workspace), SOURCE, account)
        label = json.dumps(list(params), separators=(',', ':'))
        with store() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT credential FROM connections WHERE workspace=? AND source=? AND property_id=?',
                params,
            ).fetchone()
            if not row:
                raise HTTPException(404, 'TikTok account not connected')
            grant = reveal(row[0], label)
            if grant['refresh_expires_at'] > int(time()):
                try:
                    with client() as provider:
                        response = provider.post(API + '/v2/oauth/revoke/', data={
                            **config(), 'token': grant['access_token'],
                        })
                        response.raise_for_status()
                        if response.content:
                            payload(response)
                except (httpx.HTTPError, ValueError):
                    raise HTTPException(502, 'TikTok could not revoke access. Retry or remove access in TikTok.') from None
            conn.execute('DELETE FROM connections WHERE workspace=? AND source=? AND property_id=?', params)
            conn.execute('DELETE FROM connection_sync WHERE workspace=? AND source=? AND property_id=?', params)
            # Discard any already-authorized selection that could restore the revoked grant.
            for key, value in conn.execute("SELECT id,payload FROM pending WHERE phase='select'").fetchall():
                pending = reveal(value, key)
                if pending['workspace'] == str(workspace) and pending['source'] == SOURCE:
                    conn.execute('DELETE FROM pending WHERE id=?', (key,))
        return {'disconnected': True}

    @router.get(RESOURCE + '/report')
    def report(workspace: UUID, account: str, user=Depends(current_user)):
        require_manager(workspace, user)
        if not IDENTIFIER.fullmatch(account):
            raise HTTPException(404, 'TikTok account not connected')
        try:
            with client() as provider:
                grant = credential(workspace, account, provider)
                data = video_report(provider, grant)
                account_profile = profile(provider, grant)
            return {
                **data, 'profile': account_profile,
                'profile_stats_scope_granted': STATS_SCOPE in grant.get('scopes', ()),
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise HTTPException(502, 'TikTok data is unavailable. Reconnect if access expired.') from None

    return status, report
