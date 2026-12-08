const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
(async()=>{
  const browser=await chromium.launch({executablePath:'/usr/bin/chromium',headless:true});
  try {
    const page=await browser.newPage({viewport:{width:1280,height:900}});
    const errors=[]; page.on('pageerror',e=>errors.push(e.message));
    page.on('dialog',dialog=>dialog.accept());
    let connected=false, savedKey='', paidExecution=false;
    const project='cccccccc-cccc-4ccc-8ccc-cccccccccccc';
    await page.route('https://fixture.invalid/**',async route=>{
      const req=route.request(), url=new URL(req.url()), path=url.pathname;
      if(path==='/') return route.fulfill({contentType:'text/html',body:fs.readFileSync('control-center/index.html','utf8')});
      if(path==='/v1/workspaces') return route.fulfill({json:[{id:'fixture',name:'Synthetic workspace'}]});
      if(path==='/v1/workspaces/fixture/live/accounts') return route.fulfill({json:[]});
      if(path==='/v1/workspaces/fixture/google-sources') return route.fulfill({json:[]});
      if(path==='/v1/workspaces/fixture/hubspot') return route.fulfill({json:{portal_id:null,configured:false}});
      if(path==='/v1/workspaces/fixture/facebook') return route.fulfill({json:{pages:[],configured:false}});
      if(path==='/v1/workspaces/fixture/tiktok') return route.fulfill({json:{accounts:[],configured:false}});
      if(path==='/v1/workspaces/fixture/open-seo' && req.method()==='GET') return route.fulfill({json:{connected,account:connected?'fixture@example.com':null}});
      if(path==='/v1/workspaces/fixture/open-seo/connect' && req.method()==='POST') {
        savedKey=req.postDataJSON().api_key; connected=true;
        return route.fulfill({json:{connected:true,account:'fixture@example.com'}});
      }
      if(path==='/v1/workspaces/fixture/open-seo/connect' && req.method()==='DELETE') {
        connected=false; savedKey=''; return route.fulfill({json:{disconnected:true}});
      }
      if(path==='/v1/workspaces/fixture/open-seo/projects') return route.fulfill({json:{projects:[{id:project,name:'SafeNestT',domain:'safenestt.com',location:'United States',language:'en'}]}});
      if(path.endsWith('/search-performance')) return route.fulfill({json:{project_id:project,data:{totals:{clicks:12,impressions:300}}}});
      if(path.endsWith('/saved-keywords')) return route.fulfill({json:{project_id:project,data:{keywords:[{keyword:'digital investigations',volume:90}]}}});
      if(path.endsWith('/keyword-ideas/estimate') && req.method()==='POST') {
        const body=req.postDataJSON(); assert.equal(body.keyword,'digital investigations');
        return route.fulfill({json:{project_id:project,keyword:body.keyword,estimate:{min:0.02,max:0.04},dry_run:true,credits_spent:false}});
      }
      if(path.endsWith('/lookups/keyword_ideas')) paidExecution=true;
      return route.fulfill({status:404,json:{detail:'Not found'}});
    });
    await page.goto('https://fixture.invalid/');
    await page.getByRole('button',{name:'Connected accounts',exact:true}).click();
    await page.getByRole('heading',{name:'OpenSEO · SEO intelligence'}).waitFor();
    const key=page.getByLabel('OpenSEO API key');
    await key.fill('oseo_fixture_key_for_browser_test');
    await page.getByRole('button',{name:'Connect OpenSEO'}).click();
    await page.getByText('Connected to fixture@example.com.').waitFor();
    assert.equal(savedKey,'oseo_fixture_key_for_browser_test');
    assert.equal(await page.locator('input[aria-label="OpenSEO API key"]').count(),0);
    await page.getByRole('button',{name:'Read Search Console performance'}).click();
    await page.getByText('"clicks": 12').waitFor();
    await page.getByRole('button',{name:'Read saved keywords'}).click();
    await page.getByText('digital investigations · volume 90').waitFor();
    await page.getByLabel('Keyword to estimate').fill('digital investigations');
    await page.getByRole('button',{name:'Preview research cost'}).click();
    await page.getByText('No credits spent. This is a preview only; no keyword research has been run.').waitFor();
    assert.equal(paidExecution,false);
    await page.getByRole('button',{name:'Disconnect OpenSEO'}).click();
    await page.getByLabel('OpenSEO API key').waitFor();
    assert.equal(connected,false); assert.equal(savedKey,''); assert.deepEqual(errors,[]);
    console.log('PASS: OpenSEO connect, secret-field clearing, read-only project reports, dry-run estimate, disconnect, no page errors');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1});
