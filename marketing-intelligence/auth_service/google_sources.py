"""Read-only Google data grants, separate from Google identity sign-in."""

import base64
from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from time import time
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
import httpx
from pydantic import BaseModel, Field
from uuid import UUID

from auth_service import activation, channel_director, facebook_sources, google_login, hubspot_sources, openseo_sources, tiktok_sources

STATE_PREFIX = 'mi-source-'
STATE_COOKIE = '__Host-mi_google_source'
GOOGLE_SCOPES = {
    'ga4': 'https://www.googleapis.com/auth/analytics.readonly',
    'search-console': 'https://www.googleapis.com/auth/webmasters.readonly',
    'youtube': ('https://www.googleapis.com/auth/youtube.readonly '
                'https://www.googleapis.com/auth/yt-analytics.readonly'),
}
NAMES = {'ga4': 'Google Analytics 4', 'search-console': 'Google Search Console', 'youtube': 'YouTube'}
TOKEN_URL = 'https://oauth2.googleapis.com/token'
EXPIRY = 600
Platform = Literal['ga4', 'search-console', 'youtube', 'facebook', 'tiktok', 'hubspot']
LIVE_RESOURCE = '/v1/workspaces/{workspace}/live'


def protect(value, label):
    return activation.seal(json.dumps(value, separators=(',', ':')), label.encode())


def reveal(value, label):
    return json.loads(activation.unseal(value, label.encode()))


@contextmanager
def store():
    configured = os.getenv('MI_SOURCE_STORE', '')
    path = Path(configured)
    if not configured or not path.is_absolute():
        raise HTTPException(503, 'Google connections are unavailable')
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir() or parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o077:
        raise HTTPException(503, 'Google connections are unavailable')
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise HTTPException(503, 'Google connections are unavailable')
        finally:
            os.close(fd)
        conn = sqlite3.connect(path, timeout=5)
        try:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS pending (
                    id TEXT PRIMARY KEY, phase TEXT NOT NULL, session_digest TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, payload BLOB NOT NULL)""")
                conn.execute("""CREATE TABLE IF NOT EXISTS connections (
                    workspace TEXT NOT NULL, source TEXT NOT NULL, property_id TEXT NOT NULL,
                    name TEXT NOT NULL, credential BLOB NOT NULL,
                    PRIMARY KEY (workspace,source,property_id))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS connection_sync (
                    workspace TEXT NOT NULL, source TEXT NOT NULL, property_id TEXT NOT NULL,
                    synced_at TEXT NOT NULL, PRIMARY KEY (workspace,source,property_id))""")
                yield conn
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        raise HTTPException(503, 'Google connections are unavailable') from None


def _google_config():
    try:
        return google_login.config(os.environ['MI_GOOGLE_CLIENT_JSON'])
    except (ValueError, OSError, KeyError, TypeError):
        raise HTTPException(503, 'Google source OAuth is not configured') from None


def _authorize(client_id, scope, state, verifier):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    return 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({
        'client_id': client_id, 'redirect_uri': google_login.callback(),
        'response_type': 'code', 'scope': scope, 'state': state, 'code_challenge': challenge,
        'code_challenge_method': 'S256', 'access_type': 'offline', 'prompt': 'select_account consent',
    })


def _properties(client, source, token):
    headers = {'Authorization': 'Bearer ' + token}
    found = {}
    if source == 'search-console':
        result = client.get('https://www.googleapis.com/webmasters/v3/sites', headers=headers)
        result.raise_for_status()
        for site in result.json().get('siteEntry', []):
            value = site['siteUrl']
            if site.get('permissionLevel') != 'siteUnverifiedUser':
                found[value] = value
        return found

    if source == 'youtube':
        page = None
        for _ in range(50):
            params = {'part': 'snippet', 'mine': 'true', 'maxResults': 50}
            if page:
                params['pageToken'] = page
            result = client.get('https://www.googleapis.com/youtube/v3/channels', params=params, headers=headers)
            result.raise_for_status()
            data = result.json()
            for channel in data.get('items', []):
                found[channel['id']] = channel['snippet']['title']
            page = data.get('nextPageToken')
            if not page:
                return found
        raise ValueError('YouTube channel pagination exceeded the request limit')

    page = None
    for _ in range(50):
        params = {'pageSize': 200}
        if page:
            params['pageToken'] = page
        result = client.get('https://analyticsadmin.googleapis.com/v1beta/accountSummaries',
                            params=params, headers=headers)
        result.raise_for_status()
        data = result.json()
        for account in data.get('accountSummaries', []):
            for prop in account.get('propertySummaries', []):
                name = prop['displayName']
                found[prop['property']] = name + ' (' + account['displayName'] + ')'
        page = data.get('nextPageToken')
        if not page:
            return found
    raise ValueError('Google property pagination exceeded the request limit')


def _ga_series(rows, labels, dimension):
    series = []
    for row in rows:
        value = row['dimensionValues'][0]['value']
        if value.startswith('RESERVED_'):
            continue
        if dimension == 'date':
            value = f'{value[:4]}-{value[4:6]}-{value[6:]}'
        series.append({'time': value, **dict(zip(labels, (int(m['value']) for m in row['metricValues'])))})
    return series


def _report(client, source, property_id, refresh, config, *, realtime=False, series=False, days=28):
    response = client.post(TOKEN_URL, data={
        'refresh_token': refresh, 'client_id': config['client_id'],
        'client_secret': config['client_secret'], 'grant_type': 'refresh_token',
    })
    response.raise_for_status()
    token = response.json()['access_token']
    headers = {'Authorization': 'Bearer ' + token}
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    if source == 'youtube':
        if not re.fullmatch(r'UC[A-Za-z0-9_-]{22}', property_id) or realtime:
            raise ValueError('Invalid YouTube report')
        params = {'ids': 'channel==' + property_id, 'startDate': str(start), 'endDate': str(end),
                  'metrics': 'views,estimatedMinutesWatched'}
        if series:
            params.update(dimensions='day', sort='day')
        response = client.get('https://youtubeanalytics.googleapis.com/v2/reports', headers=headers, params=params)
        response.raise_for_status()
        rows = response.json().get('rows', [])
        labels = ('Views', 'Watch time (min)')
        offset = int(series)
        totals = {label: sum(row[offset+i] for row in rows) for i, label in enumerate(labels)} if rows else {}
        result = {'start': str(start), 'end': str(end), 'metrics': totals}
        if series:
            result['series'] = [{'time': row[0], **dict(zip(labels, row[1:]))} for row in rows]
        return result
    if source == 'ga4':
        if not re.fullmatch(r'properties/[0-9]+', property_id):
            raise ValueError('Invalid GA4 property')
        if realtime:
            response = client.post(
                'https://analyticsdata.googleapis.com/v1beta/' + property_id + ':runRealtimeReport',
                headers=headers, json={
                    'minuteRanges': [{'startMinutesAgo': 29, 'endMinutesAgo': 0}],
                    'metrics': [{'name': 'activeUsers'}, {'name': 'eventCount'}],
                    **({'dimensions': [{'name': 'minutesAgo'}], 'metricAggregations': ['TOTAL']} if series else {}),
                })
            response.raise_for_status()
            data = response.json()
            rows = data.get('rows', [])
            totals = data.get('totals', []) if series else rows
            labels = ('Active users', 'Events')
            metrics = dict(zip(labels, (int(item['value']) for item in totals[0]['metricValues']))) if rows and totals else {}
            result = {'minutes': 30, 'metrics': metrics}
            if series:
                result['series'] = _ga_series(rows, labels, 'minutesAgo')
            return result
        response = client.post(
            'https://analyticsdata.googleapis.com/v1beta/' + property_id + ':runReport',
            headers=headers, json={
                'dateRanges': [{'startDate': str(start), 'endDate': str(end)}],
                'metrics': [{'name': 'sessions'}, {'name': 'screenPageViews'}],
                **({'dimensions': [{'name': 'date'}], 'metricAggregations': ['TOTAL']} if series else {}),
            })
        response.raise_for_status()
        data = response.json()
        rows = data.get('rows', [])
        labels = ('Sessions', 'Views')
        totals = data.get('totals', []) if series else rows
        values = [int(metric['value']) for metric in totals[0]['metricValues']] if rows and totals else []
        points = _ga_series(rows, labels, 'date') if series else []
    else:
        response = client.post(
            'https://www.googleapis.com/webmasters/v3/sites/' + quote(property_id, safe='') + '/searchAnalytics/query',
            headers=headers, json={'startDate': str(start), 'endDate': str(end), 'rowLimit': days,
                                   **({'dimensions': ['date']} if series else {})})
        response.raise_for_status()
        rows = response.json().get('rows', [])
        labels = ('Clicks', 'Impressions')
        values = [sum(row['clicks'] for row in rows), sum(row['impressions'] for row in rows)] if rows else []
        points = [{'time': row['keys'][0], 'Clicks': row['clicks'], 'Impressions': row['impressions']}
                  for row in rows] if series else []
    result = {'start': str(start), 'end': str(end), 'metrics': dict(zip(labels, values))}
    if series:
        result['series'] = points
    return result


def _google_error(error):
    try:
        details = error.response.json().get('error', {})
    except (ValueError, AttributeError):
        details = {}
    if details == 'invalid_grant' or error.response.status_code == 401:
        return 'reconnect'
    if isinstance(details, dict) and (
        any(isinstance(item, dict) and item.get('reason') in ('SERVICE_DISABLED', 'accessNotConfigured')
            for item in details.get('details', []) + details.get('errors', []))
    ):
        return 'api-disabled'
    return 'permission' if error.response.status_code == 403 else 'failed'


def exchange(source, code, verifier, config):
    with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
        response = client.post(TOKEN_URL, data={
            'code': code, 'code_verifier': verifier, 'client_id': config['client_id'],
            'client_secret': config['client_secret'], 'redirect_uri': google_login.callback(),
            'grant_type': 'authorization_code',
        })
        response.raise_for_status()
        response_data = response.json()
        if set(response_data.get('scope', '').split()) != set(GOOGLE_SCOPES[source].split()):
            raise ValueError('Expected exactly the provider read-only scope')
        refresh = response_data.get('refresh_token')
        if not isinstance(refresh, str) or not 1 <= len(refresh) <= 8192:
            raise ValueError('Missing refresh token')
        properties = _properties(client, source, response_data['access_token'])
        return refresh, properties


class Selection(BaseModel):
    grant: str = Field(pattern=r'^[A-Za-z0-9_-]{43}$')
    properties: list[str] = Field(min_length=1, max_length=200)


def routes(db, current_user, origin, session_cookie, live_tools=None):
    router = APIRouter()

    def session(request):
        token = request.cookies.get(session_cookie, '')
        return activation.digest(token)

    def require_manager(workspace, user):
        with db('marketing_reader') as conn:
            conn.execute("SELECT set_config('app.user_id',%s,true)", (user['id'],))
            allowed = conn.execute("""SELECT 1 FROM public.workspaces w
                JOIN public.organization_members m ON m.organization_id=w.organization_id
                WHERE w.id=%s AND m.user_id=%s AND m.role IN ('owner','admin')""",
                                   (workspace, user['id'])).fetchone()
        if not allowed:
            raise HTTPException(404, 'Workspace not available')

    @router.get('/v1/workspaces/{workspace}/google-sources')
    def connected(workspace: UUID, user=Depends(current_user)):
        require_manager(workspace, user)
        with store() as conn:
            rows = conn.execute("""SELECT source,property_id,name FROM connections WHERE workspace=? AND source IN ('ga4','search-console','youtube')
                ORDER BY source,name,property_id""", (str(workspace),)).fetchall()
        return [{'source': source, 'id': prop, 'name': name} for source,prop,name in rows]

    @router.get('/v1/workspaces/{workspace}/google-sources/{source}/report')
    def report(workspace: UUID, source: str, property_id: str, realtime: bool = False, series: bool = False,
               days: int = Query(28, ge=1, le=90), user=Depends(current_user)):
        if realtime and source != 'ga4':
            raise HTTPException(422, 'Realtime reports require a GA4 property')
        if source not in GOOGLE_SCOPES or len(property_id) > 2048:
            raise HTTPException(404, 'Property not connected')
        require_manager(workspace, user)
        workspace_id = str(workspace)
        with store() as conn:
            row = conn.execute("""SELECT credential FROM connections
                WHERE workspace=? AND source=? AND property_id=?""",
                               (workspace_id, source, property_id)).fetchone()
        if not row:
            raise HTTPException(404, 'Property not connected')
        label = json.dumps([workspace_id, source, property_id], separators=(',', ':'))
        try:
            refresh = reveal(row[0], label)
            with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
                options = {'series': True, 'days': days} if series or days != 28 else {}
                return _report(client, source, property_id, refresh, _google_config(), realtime=realtime, **options)
        except httpx.HTTPStatusError as exc:
            raise HTTPException(502, _google_error(exc)) from None
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise HTTPException(502, 'failed') from None

    @router.post('/v1/workspaces/{workspace}/google-sources/{source}/start')
    def start(workspace: UUID, source: str, request: Request, user=Depends(current_user)):
        origin(request)
        if source not in GOOGLE_SCOPES:
            raise HTTPException(404, 'Source not available')
        require_manager(workspace, user)
        config = _google_config()
        state = STATE_PREFIX + secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        key = activation.digest(state)
        sid = session(request)
        now = int(time())
        record = {'workspace': str(workspace), 'source': source, 'verifier': verifier}
        with store() as conn:
            conn.execute('DELETE FROM pending WHERE expires_at <= ? OR (session_digest=? AND phase=?)',
                         (now,sid,'authorize'))
            conn.execute('INSERT INTO pending VALUES (?,?,?,?,?)',
                         (key,'authorize',sid,now+EXPIRY,protect(record,key)))
        from fastapi.responses import JSONResponse
        response = JSONResponse({'url': _authorize(config['client_id'],GOOGLE_SCOPES[source],state,verifier)})
        response.set_cookie(STATE_COOKIE,state,max_age=EXPIRY,secure=True,httponly=True,samesite='lax',path='/')
        return response

    def finish(request):
        def back(result):
            response = RedirectResponse('/?'+urlencode({'google_source':result})+'#connected',status_code=303)
            response.delete_cookie(STATE_COOKIE,path='/',secure=True,httponly=True,samesite='lax')
            return response

        state = request.query_params.get('state', '')
        cookie = request.cookies.get(STATE_COOKIE, '')
        if len(state)!=len(STATE_PREFIX)+43 or not hmac.compare_digest(state.encode(),cookie.encode()):
            return back('expired')
        try:
            user = current_user(request)
            key = activation.digest(state)
            sid = session(request)
            with store() as conn:
                row = conn.execute("""DELETE FROM pending WHERE id=? AND phase='authorize'
                    AND session_digest=? AND expires_at>? RETURNING payload""", (key,sid,int(time()))).fetchone()
            if not row:
                return back('expired')
            record = reveal(row[0],key)
            require_manager(UUID(record['workspace']),user)
            code = request.query_params.get('code', '')
            if not 1 <= len(code) <= 2048 or request.query_params.get('error'):
                return back('denied')
            refresh, properties = exchange(record['source'],code,record['verifier'],_google_config())
            if not properties:
                return back('empty')
            grant = secrets.token_urlsafe(32)
            payload = {k: record[k] for k in ('workspace','source')}
            payload.update(refresh=refresh,properties=properties)
            with store() as conn:
                conn.execute('INSERT INTO pending VALUES (?,?,?,?,?)',
                    (activation.digest(grant),'select',sid,int(time())+EXPIRY,
                     protect(payload,activation.digest(grant))))
        except httpx.HTTPStatusError as exc:
            return back(_google_error(exc))
        except (HTTPException,httpx.HTTPError,ValueError,KeyError,TypeError):
            return back('failed')
        # The grant is session-bound. A fragment keeps it out of HTTP requests.
        response = RedirectResponse('/#connected/'+grant,status_code=303)
        response.delete_cookie(STATE_COOKIE,path='/',secure=True,httponly=True,samesite='lax')
        return response

    @router.get('/v1/google-source-selection/{grant}')
    def selection(grant: str, request: Request, user=Depends(current_user)):
        key = activation.digest(grant)
        with store() as conn:
            row = conn.execute("""SELECT payload FROM pending
                WHERE id=? AND phase='select' AND session_digest=? AND expires_at>?""",
                               (key,session(request),int(time()))).fetchone()
        if not row:
            raise HTTPException(404,'Google selection expired')
        record = reveal(row[0],key)
        require_manager(UUID(record['workspace']),user)
        names = {**NAMES, facebook_sources.SOURCE:facebook_sources.DISPLAY_NAME, tiktok_sources.SOURCE:tiktok_sources.DISPLAY_NAME}
        return {'workspace':record['workspace'],'source':names[record['source']],
                'properties':[{'id':prop,'name':name} for prop,name in record['properties'].items()]}

    @router.post('/v1/google-source-selection')
    def save(payload: Selection, request: Request, user=Depends(current_user)):
        origin(request)
        key = activation.digest(payload.grant)
        sid = session(request)
        with store() as conn:
            row = conn.execute("""SELECT payload FROM pending
                WHERE id=? AND phase='select' AND session_digest=? AND expires_at>?""",
                               (key,sid,int(time()))).fetchone()
        if not row:
            raise HTTPException(404,'Google selection expired')
        record = reveal(row[0],key)
        workspace,source = record['workspace'],record['source']
        require_manager(UUID(workspace),user)
        selected=set(payload.properties)
        if not selected.issubset(record['properties']):
            raise HTTPException(422,'Select only properties returned by the provider')
        with store() as conn:
            claimed = conn.execute("""DELETE FROM pending WHERE id=? AND phase='select'
                AND session_digest=? AND expires_at>? RETURNING id""",(key,sid,int(time()))).fetchone()
            if not claimed:
                raise HTTPException(404,'Google selection expired')
            for prop in selected:
                label=json.dumps([workspace,source,prop],separators=(',',':'))
                if source == facebook_sources.SOURCE:
                    credential = record['page_credentials'][prop]
                elif source == tiktok_sources.SOURCE:
                    credential = record['account_credentials'][prop]
                else:
                    credential = record['refresh']
                conn.execute("""INSERT INTO connections VALUES (?,?,?,?,?)
                    ON CONFLICT(workspace,source,property_id) DO UPDATE
                    SET name=excluded.name,credential=excluded.credential""",
                    (workspace,source,prop,record['properties'][prop],protect(credential,label)))
        return {'connected':len(selected)}

    hubspot_report = hubspot_sources.register(
        router, current_user, origin, require_manager, session, store, protect, reveal)
    facebook_status, facebook_report = facebook_sources.register(
        router, current_user, origin, require_manager, session, store, protect, reveal)

    tiktok_status, tiktok_report = tiktok_sources.register(
        router, current_user, origin, require_manager, session, store, protect, reveal)

    openseo_sources.register(
        router, current_user, origin, require_manager, store, protect, reveal, live_tools)

    def channel_connections(workspace, user):
        records = connected(workspace, user)
        pages = facebook_status(workspace, user)['pages']
        accounts = tiktok_status(workspace, user)['accounts']
        return records + [{**page, 'source':facebook_sources.SOURCE} for page in pages] + [
            {**account, 'source':tiktok_sources.SOURCE} for account in accounts]

    def channel_report(workspace, source, property_id, *, days, user):
        today = datetime.now(timezone.utc).date().isoformat()
        if source == facebook_sources.SOURCE:
            data = facebook_report(workspace, property_id, user)
            basis = 'Current Page follower count as of the report date'
        elif source == tiktok_sources.SOURCE:
            data = tiktok_report(workspace, property_id, user)
            basis = 'Lifetime totals for up to 20 latest public videos, observed on the report date'
        else:
            return report(workspace, source, property_id, days=days, user=user)
        return {**data, 'start':today, 'end':today, 'metric_basis':basis}

    @router.get(LIVE_RESOURCE + '/accounts')
    def live_accounts(workspace: UUID, user=Depends(current_user)):
        require_manager(workspace, user)
        with store() as conn:
            rows = conn.execute("""
                SELECT c.source,c.property_id,c.name,s.synced_at FROM connections c
                LEFT JOIN connection_sync s USING (workspace,source,property_id)
                WHERE c.workspace=? ORDER BY c.source,c.name,c.property_id
            """, (str(workspace),)).fetchall()
        return [
            {'platform': source, 'id': account, 'name': name, 'last_sync': synced}
            for source, account, name, synced in rows
        ]

    @router.get(LIVE_RESOURCE + '/{platform}/metrics')
    def live_metrics(workspace: UUID, platform: Platform,
                     account: str = Query(min_length=1, max_length=2048),
                     days: int = Query(28, ge=1, le=90), user=Depends(current_user)):
        require_manager(workspace, user)
        identity = (str(workspace), platform, account)
        with store() as conn:
            exists = conn.execute(
                'SELECT 1 FROM connections WHERE workspace=? AND source=? AND property_id=?', identity,
            ).fetchone()
        if not exists:
            raise HTTPException(404, 'Account not connected')
        if platform == hubspot_sources.SOURCE:
            data = hubspot_report(workspace, user)
            labels = {'contacts': 'Contacts returned', 'deals': 'Deals returned'}
            metrics = {label: len(data[key]['rows']) for key, label in labels.items() if data[key]['rows']}
            data = {'metrics': metrics, 'metric_basis': 'Latest CRM records returned, up to 10 per type'}
        elif platform in GOOGLE_SCOPES:
            data = report(workspace, platform, account, series=True, days=days, user=user)
        else:
            data = channel_report(workspace, platform, account, days=days, user=user)
        synced = datetime.now(timezone.utc).isoformat()
        with store() as conn:
            conn.execute("""
                INSERT INTO connection_sync (workspace,source,property_id,synced_at)
                SELECT workspace,source,property_id,? FROM connections
                WHERE workspace=? AND source=? AND property_id=?
                ON CONFLICT(workspace,source,property_id) DO UPDATE SET synced_at=excluded.synced_at
            """, (synced, *identity))
        return {**data, 'last_sync': synced}

    @router.delete(LIVE_RESOURCE + '/{platform}/accounts')
    def remove_account(workspace: UUID, platform: Platform, request: Request,
                       account: str = Query(min_length=1, max_length=2048), user=Depends(current_user)):
        origin(request)
        require_manager(workspace, user)
        if platform == tiktok_sources.SOURCE:
            raise HTTPException(400, 'Use TikTok disconnect to revoke the grant')
        identity = (str(workspace), platform, account)
        with store() as conn:
            removed = conn.execute(
                'DELETE FROM connections WHERE workspace=? AND source=? AND property_id=? RETURNING property_id',
                identity,
            ).fetchone()
            conn.execute('DELETE FROM connection_sync WHERE workspace=? AND source=? AND property_id=?', identity)
        if not removed:
            raise HTTPException(404, 'Account not connected')
        return {'disconnected': True}

    if live_tools is not None:
        live_tools.update(accounts=live_accounts, metrics=live_metrics)

    channel_director.register(router, current_user, origin, channel_connections, channel_report)
    return router,finish
