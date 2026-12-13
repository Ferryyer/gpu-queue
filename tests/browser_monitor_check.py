"""CPU fixture browser check for monitor freshness, reflow and JSON export."""
from pathlib import Path
import json
import os
import subprocess
import time
from urllib.request import urlopen
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'build' / 'monitor'
OUT.mkdir(parents=True, exist_ok=True)
BASE = f"http://127.0.0.1:{int(os.environ.get('GPUQ_FIXTURE_PORT', '8765'))}"
server = subprocess.Popen(['node', 'tests/local_server.mjs'], cwd=ROOT,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    for _ in range(100):
        if server.poll() is not None:
            raise RuntimeError(server.stderr.read().decode())
        try:
            urlopen(BASE, timeout=1).close()
            break
        except OSError:
            time.sleep(.1)
    else:
        raise RuntimeError('Fixture did not start')
    with sync_playwright() as p:
        engine = os.environ.get('GPUQ_TEST_BROWSER', 'chromium')
        browser = getattr(p, engine).launch(args=['--no-sandbox'] if engine == 'chromium' else [])
        page = browser.new_page(viewport={'width':1440, 'height':1100})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        sample_at = time.time() - 30
        host_age = 0
        usage, memory = 65, 40960
        release_reason = '释放意图已保存；等待平台回收回执'
        def state(route):
            data = route.fetch().json()
            data['heartbeat']['resource_policy'] = {'release_when_queue_idle': True}
            data['heartbeat']['resources'] = [dict(id='fixture-instance', status='online',
                ownership='queue', release=dict(state='pending_interface', reason=release_reason),
                telemetry=dict(
                at=sample_at, host='fixture-gpu-host', gpus=[dict(index=0, name='H100',
                used_mb=memory, total_mb=81920, utilization=usage, temperature_c=61)]))]
            route.fulfill(json=data)
        page.route('**/api/state', state)
        page.route('**/api/host', lambda route: route.fulfill(json={'available':True,'at':time.time()-host_age,'text':'42 个线程\n8 个进程 · fixture-user'}))
        page.goto(BASE)
        page.locator('.full-monitor>summary').click()
        expect(page.locator('#account-summary')).to_contain_text('42 个线程')
        page.locator('.account-monitor summary').click()
        expect(page.locator('#account-threads')).to_contain_text('fixture-user')
        expect(page.locator('#server-resources')).to_contain_text('61 °C')
        expect(page.locator('#server-resources')).to_contain_text('任务台申请')
        expect(page.locator('#server-resources')).to_contain_text(release_reason)
        expect(page.locator('#server-resources')).to_contain_text('40.0 / 80.0 GiB')
        expect(page.locator('#memory-value')).to_contain_text('GiB')
        sample_at += 25
        page.locator('#refresh').click()
        expect(page.locator('.monitor-trend svg')).to_be_visible()
        for width in [1440, 800, 390, 320]:
            page.set_viewport_size({'width':width, 'height':1100})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
            if width in [1440, 390]:
                page.screenshot(path=str(OUT / f'monitor-{width}.png'), full_page=True)
        with page.expect_download() as download:
            page.locator('#export-monitor').click()
        download.value.save_as(OUT / 'fixture-monitor.json')
        exported = json.loads((OUT / 'fixture-monitor.json').read_text())
        assert len(exported['resources'][0]['history']) == 2
        sample_at = time.time() - 135
        page.locator('#refresh').click()
        expect(page.locator('.monitor-status.fresh')).to_have_text('在线')
        expect(page.locator('#server-resources')).to_contain_text('61 °C')
        expect(page.locator('#gpu-value')).to_have_text('65%')
        sample_at = time.time() - 181
        page.locator('#refresh').click()
        expect(page.locator('.monitor-status')).to_have_text('在线 · 采样更新等待中')
        expect(page.locator('#server-resources')).not_to_contain_text('61 °C')
        expect(page.locator('#gpu-value')).to_have_text('—')
        expect(page.locator('#resource-policy')).to_be_visible()
        expect(page.locator('#resource-policy')).to_have_text(release_reason)
        expect(page.locator('#server-resources')).to_contain_text('任务台申请')
        expect(page.locator('#server-resources')).to_contain_text(release_reason)
        sample_at = time.time()
        host_age = 30
        usage, memory = None, None
        page.locator('#refresh').click()
        expect(page.locator('.monitor-status.fresh')).to_have_text('在线')
        expect(page.locator('#gpu-value')).to_have_text('—')
        expect(page.locator('#memory-value')).to_have_text('— GiB')
        expect(page.locator('#account-summary')).to_contain_text('非实时')
        expect(page.locator('#account-threads')).to_contain_text('上次成功（非实时）')
        with page.expect_download() as incomplete:
            page.locator('#export-monitor').click()
        incomplete.value.save_as(OUT / 'incomplete.json')
        resource = json.loads((OUT / 'incomplete.json').read_text())['resources'][0]
        assert resource['gpus'][0]['utilization'] is None and resource['gpus'][0]['used'] is None
        assert all(point['at'] != sample_at for point in resource['history'])
        host_age = 0
        usage, memory = 0, 0
        page.locator('#refresh').click()
        expect(page.locator('#gpu-value')).to_have_text('0%')
        expect(page.locator('#memory-value')).to_have_text('0.0 / 80 GiB')
        expect(page.locator('#account-summary')).to_contain_text('42 个线程')
        page.unroute('**/api/state')
        page.route('**/api/state', lambda route: route.abort())
        page.locator('#refresh').click()
        expect(page.locator('#account-summary')).to_contain_text('非实时')
        expect(page.locator('#account-threads')).to_contain_text('上次成功（非实时）')
        assert not errors, errors
        browser.close()
        print('Monitor browser checks passed: metrics, trend, JSON export, stale sample, 320–1440px reflow.')
finally:
    server.terminate()
    server.communicate(timeout=10)
