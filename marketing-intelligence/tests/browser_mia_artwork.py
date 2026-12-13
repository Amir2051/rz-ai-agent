from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
import os
src=Path(__file__).resolve().parents[1]/'control-center/index.html'
calls=[]
def route(r):
    path=urlsplit(r.request.url).path
    if r.request.method!='GET':
        calls.append((path,r.request.method))
        return r.fulfill(status=405,json={'detail':'Test request denied'})
    if path=='/': return r.fulfill(path=src,content_type='text/html')
    if path=='/v1/workspaces': return r.fulfill(json=[{'id':'demo','name':'Demo'},{'id':'other','name':'Other'}])
    if path.endswith('/image-creation'): return r.fulfill(json={'ai_enabled':False})
    if path.endswith('/channel-overview'): return r.fulfill(json={'reports':[]})
    if path.endswith('/hubspot'): return r.fulfill(json={'configured':False})
    return r.fulfill(json=[])
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('MIA_TEST_CHROMIUM','/usr/bin/chromium'),args=['--no-sandbox'])
    page=browser.new_page(viewport={'width':390,'height':844},accept_downloads=True)
    page.route('https://marketing.test/**',route)
    page.goto('https://marketing.test/')
    page.get_by_role('button',name='MIA',exact=True).click()
    page.get_by_role('button',name='Create post artwork',exact=True).click()
    page.get_by_role('heading',name='Create post artwork',exact=True).wait_for(state='visible')
    assert page.get_by_role('button',name='Generate AI image',exact=True).is_disabled()
    page.get_by_role('textbox',name='Image headline (optional)',exact=True).fill('Pause before you pay')
    page.get_by_role('button',name='Create free preview',exact=True).click()
    page.get_by_role('img',name='Private square artwork: Pause before you pay').wait_for(state='visible')
    with page.expect_download() as d:
        page.get_by_role('button',name='Download PNG').click()
    assert d.value.suggested_filename.endswith('.png')
    assert Path(d.value.path()).read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.get_by_role('button',name='Other',exact=True).click()
    page.get_by_role('button',name='Download PNG').wait_for(state='hidden')
    assert calls==[],calls
    browser.close()
print('PASS: MIA handoff, free preview, PNG export, mobile layout, view isolation, no paid POST.')
