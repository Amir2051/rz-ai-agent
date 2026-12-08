"""Run explicitly with Playwright and Chromium. All browser responses are isolated test fixtures."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def test_dashboard_empty_error_retry_theme_and_small_screen():
    html = (Path(__file__).resolve().parents[1] / 'control-center/index.html').read_text()
    workspace = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
    provider_path = f'/v1/workspaces/{workspace}/live/tiktok/metrics'
    calls = 0
    accounts = []
    timestamp = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())

    def provider(route):
        nonlocal calls
        path = urlsplit(route.request.url).path
        if path == '/':
            route.fulfill(body=html, content_type='text/html')
        elif path == '/v1/workspaces':
            route.fulfill(json=[{'id':workspace, 'name':'Test workspace'}])
        elif path.endswith('/live/accounts'):
            route.fulfill(json=accounts)
        elif path == provider_path:
            calls += 1
            if calls == 1:
                route.fulfill(status=502, json={'detail':'TikTok temporarily unavailable'})
            else:
                route.fulfill(json={'metrics':{'videos_sampled':1,'view_count':10},
                    'videos':[{'id':'one', 'title':'Workspace video', 'create_time':timestamp, 'view_count':10}],
                    'metric_basis':'Lifetime engagement', 'last_sync':'2026-11-27T22:00:00Z'})
        else:
            route.abort()

    with sync_playwright() as playwright:
        options = {}
        if binary := os.getenv('MI_TEST_CHROMIUM'):
            options['executable_path'] = binary
        browser = playwright.chromium.launch(headless=True, **options)
        page = browser.new_page(viewport={'width':390, 'height':844})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', lambda route: route.abort())
        page.route('https://marketing.test/**', provider)
        page.goto('https://marketing.test/', wait_until='domcontentloaded')
        expect(page.get_by_text('Not connected', exact=True)).to_be_visible()
        accounts.append({'platform':'tiktok','id':'tiktok-account','name':'Creator account','last_sync':None})
        page.get_by_role('button',name='Refresh data').click()
        expect(page.get_by_text('Error: TikTok temporarily unavailable')).to_be_visible()
        page.get_by_role('button',name='Retry',exact=True).click()
        expect(page.get_by_text('Last synced',exact=False)).to_be_visible()
        page.get_by_role('button',name='Posts',exact=True).click()
        expect(page.get_by_role('cell',name='Workspace video')).to_be_visible()
        page.get_by_label('Sort by').select_option('view_count')
        expect(page.get_by_role('cell',name='Workspace video')).to_be_visible()
        page.get_by_label('Platform',exact=True).select_option('youtube')
        expect(page.get_by_text('Post-level reporting is unavailable for the selected platform.')).to_be_visible()
        page.get_by_role('button',name='Light theme',exact=True).click()
        expect(page.locator('html')).to_have_attribute('data-theme','light')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.set_viewport_size({'width':1440,'height':900})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not errors, errors
        browser.close()
