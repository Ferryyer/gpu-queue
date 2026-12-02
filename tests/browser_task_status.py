"""Replay task status in Chromium or macOS WebKit using synthesized responses."""

import argparse
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def replay(browser_name):
    assets = Path(__file__).resolve().parents[1] / 'web'
    origin = 'http://gpuq.test'
    types = {'.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript'}
    stamp = '2026-12-01T12:00:00+00:00'
    task = {
        'id': 'GQ-0000000000000001', 'name': 'Synthetic training', 'description': '',
        'project': 'synthetic', 'agent': 'Codex', 'stage': 0, 'steps': ['train'],
        'step_records': [], 'events': [], 'checks': [], 'resources': {'gpus': 1},
        'state': 'dispatching', 'phase': '等待 GPU 执行入口领取任务', 'queue_stage': 'waiting_claim',
        'created_at': stamp, 'phase_updated_at': stamp,
    }

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == '/api/state':
            route.fulfill(json={'tasks': [task], 'revision': 1, 'heartbeat': {'at': stamp}})
        elif path == '/api/host':
            route.fulfill(json={'available': False})
        else:
            asset = assets / (path[1:] or 'index.html')
            if asset.parent == assets and asset.suffix in types and asset.is_file():
                route.fulfill(path=asset, content_type=types[asset.suffix]+'; charset=utf-8')
            else:
                route.fulfill(status=404)

    with sync_playwright() as playwright:
        browser = getattr(playwright, browser_name).launch()
        page = browser.new_page(viewport={'width': 1280, 'height': 1000})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', lambda route: respond(route) if route.request.url.startswith(origin+'/') else route.abort())
        page.goto(origin+'/')
        row = page.locator('.task-row')
        detail = page.locator('#detail')
        expect(row).to_contain_text('等待 GPU 执行入口领取任务')
        expect(detail).to_contain_text('等待 GPU 执行入口领取任务')

        task.pop('queue_stage')
        task.update(state='running', phase='正在执行任务步骤', progress={
            'source': 'training_log', 'step': 803, 'total_steps': 850, 'step_index': 0, 'updated_at': stamp,
        })
        page.locator('#refresh').click()
        page.locator('[data-filter="queue"]').click()
        for target in (row, detail):
            expect(target).to_contain_text('Step 803/850')
            expect(target).to_contain_text('日志更新时间')
            expect(target).to_contain_text('20:00:00')
            expect(target).not_to_contain_text('等待 GPU 执行入口领取任务')

        task['progress'] = {'source': 'step_log', 'updated_at': stamp, 'step_index': 0}
        page.locator('#refresh').click()
        for target in (row, detail):
            expect(target).to_contain_text('暂无结构化训练进度 · 步骤日志 · 最近更新')
        expect(row.locator('.row-progress')).to_have_count(0)

        task.update(state='failed', phase='Synthetic training error')
        page.locator('#refresh').click()
        page.locator('[data-filter="history"]').click()
        for target in (row, detail):
            expect(target).to_contain_text('Synthetic training error')
            expect(target).not_to_contain_text('等待 GPU 执行入口领取任务')
        page.set_viewport_size({'width': 390, 'height': 844})
        row.click()
        expect(detail).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not errors, errors
        browser.close()
    print(f'{browser_name}: claim, 803/850, evidence time, fallback, failure and history filter passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser', choices=['chromium', 'webkit'], default='chromium')
    replay(parser.parse_args().browser)
