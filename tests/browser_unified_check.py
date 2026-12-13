"""CPU fixtures: focus survives polling; failure never advertises live GPU; mobile detail."""
from pathlib import Path
import json, subprocess, time
from urllib.request import urlopen
from playwright.sync_api import sync_playwright, expect
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'build/unified'
OUT.mkdir(parents=True, exist_ok=True)
server = subprocess.Popen(['node', 'tests/local_server.mjs'], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    for _ in range(100):
        if server.poll() is not None: raise RuntimeError(server.stderr.read().decode())
        try: urlopen('http://127.0.0.1:8765', timeout=1).close(); break
        except OSError: time.sleep(.1)
    else: raise RuntimeError('Fixture failed to start')
    with sync_playwright() as p:
        browser = p.chromium.launch(args=['--no-sandbox'])
        page = browser.new_page(viewport={'width':1440,'height':1000})
        errors=[]; page.on('pageerror', lambda e: errors.append(str(e)))
        control_posts = []

        def block_control(route):
            control_posts.append(route.request.method)
            route.abort()

        page.route('**/api/tasks/*/stop', block_control)
        sampled=time.time()-35
        auth_blocked=False
        def state(route):
            data=route.fetch().json()
            # The cloud fixture has no local control actions. Supply only the
            # display fields needed to open and cancel a nested confirmation.
            running = next(task for task in data['tasks'] if task['state'] == 'running')
            running['control_action'] = {
                'action': 'stop', 'task': running['id'], 'state': running['state'],
                'digest': running['digest'], 'attempt': {'job': 'example-run'},
                'actor': {'account': 'fixture'},
            }
            data['heartbeat']['resources']=[dict(id='fixture-gpu',status='online',telemetry=dict(at=sampled,host='fixture-host',gpus=[dict(index=0,name='H100',used_mb=40960,total_mb=81920,utilization=65,temperature_c=61)]))]
            if auth_blocked:
                data['heartbeat']['feishu_auth'] = dict(state='blocked', code='token_missing',
                    message='飞书本人登录凭据缺失', checked_at='2026-11-12T10:30:00Z')
                head, *waiting = [task for task in data['tasks'] if task['approved_at'] and not task['claimed_at']
                                  and task['state'] in ('queued','waiting_gpu','checking_resources')]
                head.update(queue_stage='feishu_auth', phase='等待飞书本人授权，尚未投放计算')
                for task in waiting:
                    task.update(queue_stage='predecessor', phase='等待前序任务，前序任务等待飞书本人授权')
            route.fulfill(json=data)
        page.route('**/api/state',state)
        page.route('**/api/host',lambda r:r.fulfill(json={'available':True,'at':time.time(),'text':'42 个线程\n8 个进程 · fixture'}))
        page.goto('http://127.0.0.1:8765',wait_until='networkidle')
        expect(page.locator('.task-row')).to_have_count(4)
        button=page.locator('[data-move="down"]:not([disabled])').first
        button.focus(); before=button.evaluate('(el)=>el.closest("[data-id]").dataset.id')
        page.wait_for_timeout(10500)
        assert page.evaluate('document.activeElement.dataset.move')=='down'
        assert page.evaluate('document.activeElement.closest("[data-id]").dataset.id')==before
        # Keyboard still acts on that task after both polling cycles.
        page.keyboard.press('Enter')
        expect(page.locator(f'[data-id="{before}"] .queue-position')).to_have_text('队列第 2 位')
        page.locator('.full-monitor>summary').click()
        page.locator('#refresh').click()
        expect(page.locator('#server-resources')).to_contain_text('61 °C')
        sampled+=25; page.locator('#refresh').click()
        expect(page.locator('.monitor-trend circle')).to_have_count(2)
        expect(page.locator('.monitor-trend')).to_contain_text('已累计 25 秒')
        expect(page.locator('.monitor-trend')).to_contain_text('真实时间比例')
        page.screenshot(path=str(OUT/'desktop-1440.png'),full_page=True)
        page.unroute('**/api/state');page.route('**/api/state',lambda r:r.abort())
        page.locator('#refresh').click()
        expect(page.locator('.prototype-tag')).to_have_text('连接异常')
        expect(page.locator('.monitor-status')).to_contain_text('非实时')
        expect(page.locator('.monitor-status.fresh')).to_have_count(0)
        expect(page.locator('#server-resources')).not_to_contain_text('61 °C')
        expect(page.locator('#gpu-value')).to_have_text('—')
        page.screenshot(path=str(OUT/'disconnected.png'),full_page=True)
        page.unroute('**/api/state');page.route('**/api/state',state)
        page.locator('#refresh').click();expect(page.locator('.monitor-status.fresh')).to_have_count(1)
        page.locator('.full-monitor>summary').click()
        for width in [320,390,640,800,1024,1440]:
            page.set_viewport_size({'width':width,'height':844})
            page.evaluate('scrollTo(0,0)')
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'),width
            if width==390:
                assert page.locator('.task-row').first.bounding_box()['y']<844
                page.screenshot(path=str(OUT/'mobile-390.png'),full_page=True)
                page.locator('.task-row .task-title').first.click()
                expect(page.locator('#back-to-tasks')).to_be_visible()
                assert page.locator('#back-to-tasks').bounding_box()['y']<100
                page.screenshot(path=str(OUT/'mobile-detail.png'))
                page.locator('#back-to-tasks').click()
                expect(page.locator('.task-row').first).to_be_visible()
        # A narrow detail is a named modal. Walk the entire keyboard order in
        # both directions and repeat while polling destroys/recreates its DOM.
        modal_checks=[]
        for width in [390,640,800]:
            page.set_viewport_size({'width':width,'height':844})
            row=page.locator('.task-row').last
            row.focus();task_id=row.get_attribute('data-id')
            origin_scroll=page.evaluate('scrollY')
            page.keyboard.press('Enter')
            expect(page.get_by_role('dialog',name='任务详情',exact=True)).to_be_visible()
            assert page.locator('.tasks-panel').evaluate('(el)=>el.inert')
            mode=page.locator('body').get_attribute('data-mode')
            count=page.locator('#detail button:not([disabled])').count()
            page.locator('[data-detail-tab="events"]').focus()
            page.keyboard.press('Tab')
            expect(page.locator('#back-to-tasks')).to_be_focused()
            for key in ['Tab','Shift+Tab']:
                for _ in range(count+2):
                    page.keyboard.press(key)
                    assert page.evaluate('document.querySelector("#detail").contains(document.activeElement)'),(width,key)
            assert page.locator('body').get_attribute('data-mode')==mode
            page.locator('[data-detail-tab="events"]').focus()
            page.locator('#detail').evaluate('(el)=>el.scrollTop=el.scrollHeight')
            detail_scroll=page.locator('#detail').evaluate('(el)=>el.scrollTop')
            page.wait_for_timeout(10500)
            expect(page.locator('[data-detail-tab="events"]')).to_be_focused()
            assert page.locator('#detail').evaluate('(el)=>el.scrollTop')==detail_scroll
            assert page.locator('.task-row.selected').get_attribute('data-id')==task_id
            page.screenshot(path=str(OUT/f'modal-{width}.png'))
            page.keyboard.press('Escape')
            expect(page.locator(f'[data-id="{task_id}"]')).to_be_focused()
            assert page.evaluate('scrollY')==origin_scroll
            assert not page.locator('.tasks-panel').evaluate('(el)=>el.inert')
            assert not page.locator('[aria-modal="true"]').count()
            modal_checks.append({'width':width,'tabLoop':True,'reverseTabLoop':True,'focusPolls':2,'scrollRestored':True})
        # Existing confirmation dialogs remain modal above the detail modal.
        page.locator('.task-row').first.focus();page.keyboard.press('Enter')
        page.locator('[data-detail-stop]').click()
        expect(page.locator('#stop-dialog')).to_be_visible()
        page.keyboard.press('Shift+Tab')
        assert page.evaluate('document.querySelector("#stop-dialog").contains(document.activeElement)')
        page.locator('#cancel-stop').click()
        expect(page.locator('#stop-dialog')).to_be_hidden()
        assert not control_posts
        page.keyboard.press('Escape')
        # Resizing back to desktop clears inert/ARIA isolation and page lock.
        page.locator('.task-row').first.focus();page.keyboard.press('Enter')
        page.set_viewport_size({'width':1440,'height':1000})
        expect(page.locator('body')).not_to_have_class('detail-open')
        assert page.locator('[inert]').count()==0
        page.locator('#interaction-mode').focus();page.keyboard.press('Shift+Tab')
        expect(page.locator('body')).to_have_attribute('data-mode','auto')
        # Explicit actions only: toggling modes, failed reads and recovery do
        # not authorize any ready fixture task.
        assert next(t for t in page.request.get('http://127.0.0.1:8765/api/state').json()['tasks'] if t['id']=='GQ-0000000000000004')['approved_at'] is None
        auth_blocked=True
        page.locator('#refresh').click()
        expect(page.locator('#feishu-auth')).to_be_visible()
        expect(page.locator('.task-row .badge',has_text='等待飞书本人授权')).to_have_count(1)
        expect(page.locator('.task-row .badge',has_text='等待前序任务')).to_have_count(1)
        page.locator('#feishu-auth summary').click()
        expect(page.locator('#feishu-auth code')).to_have_text('gpuq auth')
        expect(page.locator('#feishu-auth-reason')).to_contain_text('18:30')
        auth_blocked=False
        page.locator('#refresh').click()
        expect(page.locator('#feishu-auth')).to_be_hidden()
        assert not control_posts
        assert not errors,errors
        browser.close()
        (OUT/'checks.json').write_text(json.dumps({'focusPolls':2,'keyboardActionAfterPoll':True,'widths':[320,390,640,800,1024,1440],'freshnessFailureRecovery':True,'mobileDetail':True,'modalChecks':modal_checks,'nestedStopDialog':True,'resizeClearsIsolation':True,'errors':errors},indent=2))
        print('Unified web checks passed: two polls + Enter, disconnected/recovered metrics, responsive task-first layout, mobile detail + modal keyboard loops at 390/640/800px.')
finally:
    server.terminate();server.communicate(timeout=10)
