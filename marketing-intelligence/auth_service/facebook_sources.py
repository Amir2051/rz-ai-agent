"""Workspace-scoped Facebook Pages consent and read-only reporting."""
import hmac
import json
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

SOURCE = 'facebook'
DISPLAY_NAME = 'Facebook Pages'
PHASE = 'facebook-authorize'
COOKIE = '__Host-mi_facebook_source'
EXPIRY = 600
GRAPH = 'https://graph.facebook.com/v27.0'
DIALOG = 'https://www.facebook.com/v27.0/dialog/oauth'
CALLBACK_PATH = '/oauth/facebook/callback'
RESOURCE = '/v1/workspaces/{workspace}/facebook'


def callback():
    origin = os.getenv('MI_APP_ORIGIN', '').rstrip('/')
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment):
        raise HTTPException(503, 'Facebook OAuth origin is not configured')
    return origin + CALLBACK_PATH


def config():
    try:
        path = Path(os.environ['MI_META_CLIENT_JSON'])
        if not path.is_absolute():
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 8192):
                raise ValueError
            data = json.load(stream)
        for key, pattern in {'app_id':r'[0-9]{6,30}', 'config_id':r'[0-9]{6,30}',
                             'app_secret':r'[A-Za-z0-9_-]{15,160}'}.items():
            if not re.fullmatch(pattern, data[key]):
                raise ValueError
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(503, 'Facebook OAuth is not configured') from None


def client():
    return httpx.Client(timeout=12, follow_redirects=False, trust_env=False)


def graph_json(response):
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or result.get('error'):
        raise ValueError('Meta request failed')
    return result


def graph_read(provider, path, token, credentials, **params):
    proof = hmac.digest(credentials['app_secret'].encode(), token.encode(), 'sha256').hex()
    return graph_json(provider.get(GRAPH + path, headers={'Authorization':'Bearer '+token},
                                   params={**params,'appsecret_proof':proof}))


def page_choices(provider, credentials, code):
    result = graph_json(provider.get(GRAPH + '/oauth/access_token', params={
        'client_id': credentials['app_id'], 'client_secret': credentials['app_secret'],
        'redirect_uri': callback(), 'code': code,
    }))
    short_token = result['access_token']
    if not isinstance(short_token, str) or not short_token:
        raise ValueError('Meta returned an invalid token')
    extended = graph_json(provider.get(GRAPH + '/oauth/access_token', params={
        'client_id': credentials['app_id'], 'client_secret': credentials['app_secret'],
        'grant_type': 'fb_exchange_token', 'fb_exchange_token': short_token,
    }))
    token = extended['access_token']
    if not isinstance(token, str) or not token:
        raise ValueError('Meta returned an invalid token')
    params = {'fields':'id,name,access_token,tasks','limit':100}
    names, credentials_by_page, seen = {}, {}, set()
    for _ in range(5):
        response = graph_read(provider, '/me/accounts', token, credentials, **params)
        for row in response['data']:
            page, name, page_token = (row.get(key) for key in ('id','name','access_token'))
            if (isinstance(page, str) and re.fullmatch(r'[0-9]{1,30}',page)
                    and isinstance(name,str) and 0<len(name)<=500
                    and isinstance(page_token,str) and 0<len(page_token)<=8192
                    and 'ANALYZE' in (row.get('tasks') or [])):
                names[page], credentials_by_page[page] = name, page_token
        paging = response.get('paging', {})
        if not paging.get('next'):
            return names, credentials_by_page
        cursor = paging.get('cursors', {}).get('after')
        if not isinstance(cursor,str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        params['after'] = cursor
    raise ValueError('Facebook Page list was incomplete')


def register(router, current_user, origin, require_manager, session, store, protect, reveal):
    @router.get(RESOURCE)
    def status(workspace: UUID, user=Depends(current_user)):
        require_manager(workspace,user)
        try:
            config()
            callback()
        except HTTPException:
            return {'configured':False,'pages':[]}
        with store() as conn:
            rows = conn.execute("""SELECT property_id,name FROM connections
                WHERE workspace=? AND source=? ORDER BY name,property_id""",(str(workspace),SOURCE)).fetchall()
        return {'configured':True,'pages':[{'id':page,'name':name} for page,name in rows]}

    @router.post(RESOURCE + '/start')
    def start(workspace: UUID, request: Request, user=Depends(current_user)):
        origin(request)
        require_manager(workspace,user)
        credentials = config()
        state = secrets.token_urlsafe(32)
        key, sid, now = activation.digest(state),session(request),int(time())
        url = DIALOG+'?'+urlencode({
            'client_id':credentials['app_id'],'redirect_uri':callback(),
            'config_id':credentials['config_id'],'state':state,'response_type':'code',
            'override_default_response_type':'true',
        })
        with store() as conn:
            conn.execute('DELETE FROM pending WHERE expires_at<=? OR (session_digest=? AND phase=?)',(now,sid,PHASE))
            conn.execute('INSERT INTO pending VALUES (?,?,?,?,?)',
                         (key,PHASE,sid,now+EXPIRY,protect(str(workspace),key)))
        response = JSONResponse({'url':url},headers={'Cache-Control':'no-store'})
        response.set_cookie(COOKIE,state,max_age=EXPIRY,path='/',secure=True,httponly=True,samesite='lax')
        return response

    @router.get(CALLBACK_PATH)
    def finish(request: Request):
        def back(path):
            response = RedirectResponse(path,status_code=303,headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
            response.delete_cookie(COOKIE,path='/',secure=True,httponly=True,samesite='lax')
            return response
        state, cookie = request.query_params.get('state',''),request.cookies.get(COOKIE,'')
        if len(state)!=43 or not hmac.compare_digest(state.encode(),cookie.encode()):
            return back('/?facebook=expired#connected')
        try:
            user, sid, key = current_user(request),session(request),activation.digest(state)
            with store() as conn:
                row=conn.execute("""DELETE FROM pending WHERE id=? AND phase=? AND session_digest=?
                    AND expires_at>? RETURNING payload""",(key,PHASE,sid,int(time()))).fetchone()
            if not row:
                return back('/?facebook=expired#connected')
            workspace = reveal(row[0],key)
            require_manager(UUID(workspace),user)
            if request.query_params.get('error'):
                return back('/?facebook=denied#connected')
            code = request.query_params.get('code','')
            if not 1<=len(code)<=4096:
                return back('/?facebook=failed#connected')
            with client() as provider:
                names, tokens = page_choices(provider,config(),code)
            if not names:
                return back('/?facebook=no-pages#connected')
            grant = secrets.token_urlsafe(32)
            key = activation.digest(grant)
            record = dict(workspace=workspace,source=SOURCE,properties=names,page_credentials=tokens)
            with store() as conn:
                conn.execute('INSERT INTO pending VALUES (?,?,?,?,?)',
                             (key,'select',sid,int(time())+EXPIRY,protect(record,key)))
            return back('/#connected/'+grant)
        except (HTTPException, httpx.HTTPError, ValueError, KeyError, TypeError):
            return back('/?facebook=failed#connected')

    @router.get(RESOURCE + '/report')
    def report(workspace: UUID, page: str, user=Depends(current_user)):
        require_manager(workspace,user)
        if not re.fullmatch(r'[0-9]{1,30}',page):
            raise HTTPException(404,'Facebook Page not connected')
        with store() as conn:
            row = conn.execute("""SELECT credential FROM connections
                WHERE workspace=? AND source=? AND property_id=?""",(str(workspace),SOURCE,page)).fetchone()
        if not row:
            raise HTTPException(404,'Facebook Page not connected')
        try:
            label=json.dumps([str(workspace),SOURCE,page],separators=(',',':'))
            token=reveal(row[0],label)
            with client() as provider:
                data=graph_read(provider,'/'+page,token,config(),fields='id,followers_count')
            count=data.get('followers_count')
            if str(data.get('id')) != page or type(count) is not int or count < 0:
                raise ValueError
            return {'metrics':{'followers':count}}
        except (httpx.HTTPError,ValueError,KeyError,TypeError):
            raise HTTPException(502,'Facebook Page data is unavailable') from None

    return status,report
