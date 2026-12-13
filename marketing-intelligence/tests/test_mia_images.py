from pathlib import Path
from uuid import UUID, uuid4
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from auth_service import mia_images as m

WS='11111111-1111-4111-8111-111111111111'
OTHER='22222222-2222-4222-8222-222222222222'
USER='33333333-3333-4333-8333-333333333333'

def test_owner_controls_and_persistent_reservation(tmp_path, monkeypatch):
    app = FastAPI()
    def check_origin(request):
        if request.headers.get('origin') != 'https://example.invalid':
            raise HTTPException(403)
    m.register(app,lambda:{'id':USER},check_origin,lambda user:[{'id':WS}])
    client=TestClient(app)
    path=f'/v1/workspaces/{WS}/image-creation'
    headers={'origin':'https://example.invalid'}
    payload={'theme':'fraud','request_id':str(uuid4())}
    calls=[]
    monkeypatch.setenv('MI_IMAGE_OPENAI_ENABLED','0')
    monkeypatch.setattr(m,'request_background',lambda *a: calls.append(a) or b'png-fixture')
    assert client.get(path).json()=={'ai_enabled':False}
    assert client.post(path,headers=headers,json=payload).status_code==503
    assert client.post(f'/v1/workspaces/{OTHER}/image-creation',headers=headers,json=payload).status_code==404
    assert not calls
    monkeypatch.setenv('MI_IMAGE_OPENAI_ENABLED','1')
    monkeypatch.setenv('MI_IMAGE_OPERATOR_IDS',USER)
    monkeypatch.setenv('MI_IMAGE_MONTHLY_REQUESTS','1')
    folder=tmp_path/'private';folder.mkdir(mode=0o700)
    key=folder/'key';key.write_text('sk-'+'x'*30);key.chmod(0o600)
    monkeypatch.setenv('MI_IMAGE_OPENAI_KEY_FILE',str(key))
    monkeypatch.setenv('MI_IMAGE_BUDGET_DB',str(folder/'ledger.db'))
    assert client.get(path).json()=={'ai_enabled':True}
    assert client.post(path,json=payload).status_code==403
    assert client.post(path,headers=headers,json={**payload,'caption':'must not be sent'}).status_code==422
    assert not calls
    response=client.post(path,headers=headers,json=payload)
    assert response.status_code==200 and response.headers['cache-control']=='no-store'
    assert response.headers['content-type']=='image/png'
    assert client.post(path,headers=headers,json=payload).status_code==409
    assert client.post(path,headers=headers,json={**payload,'request_id':str(uuid4())}).status_code==429
    assert len(calls)==1 and calls[0][1]=='fraud'
    assert (folder/'ledger.db').stat().st_mode & 0o777==0o600

def test_provider_only_receives_preset_and_one_locked_image(monkeypatch):
    import base64, httpx, json, struct
    from types import SimpleNamespace
    valid_png_header=b'\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR'+struct.pack('>II',1024,1024)+b'1'*16
    seen=[]
    def handler(req):
        seen.append(req)
        assert str(req.url)==m.ENDPOINT
        data=json.loads(req.content)
        assert set(data)=={'model','prompt','size','quality','n','output_format'}
        assert data['prompt']==m.PROMPT+m.THEMES['identity']
        assert (data['model'],data['size'],data['quality'],data['n'],data['output_format'])==(m.MODEL,'1024x1024','medium',1,'png')
        return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(valid_png_header).decode()}]})
    monkeypatch.setattr(m,'httpx',SimpleNamespace(
        Timeout=httpx.Timeout,HTTPError=httpx.HTTPError,
        Client=lambda **kwargs:httpx.Client(transport=httpx.MockTransport(handler))))
    assert m.request_background('fixture','identity')==valid_png_header
    assert len(seen)==1
