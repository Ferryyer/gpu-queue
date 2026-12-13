"""Replay task status in Chromium or macOS WebKit using synthesized responses."""

import argparse
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def check_log_reader(page, first, refresh, narrow):
    detail = page.locator('#detail')
    rows = page.locator('.task-row')
    detail.locator('[data-step="2"]').click()
    log = detail.locator('.log-box')
    expect(log).to_contain_text('third log')
    assert log.evaluate('el=>el.scrollHeight>el.clientHeight && el.clientHeight>100 && el.tabIndex===0')
    bottom = 'el=>Math.abs(el.scrollHeight-el.clientHeight-el.scrollTop)<=1'
    assert log.evaluate(bottom)
    log.focus()
    first['step_records'][2]['log'] += 'newest line\n'
    refresh()
    expect(log).to_be_focused()
    assert log.evaluate(bottom)

    # A poll must not move a reader back to the end or lose a selection.
    log.evaluate("""el=>{
      el.scrollTop=110;
      getSelection().setBaseAndExtent(el.firstChild,59,el.firstChild,50);
    }""")
    first['step_records'][2]['log'] += 'extra line\n'
    refresh()
    expect(log).to_contain_text('extra line')
    assert log.evaluate('el=>el.scrollTop') == 110
    assert page.evaluate('getSelection().toString()') == 'third log'
    assert page.evaluate('getSelection().anchorOffset') == 59

    # A rolling tail can replace the selected text entirely.
    first['step_records'][2]['log'] = 'replacement output\n' * 100
    refresh()
    refresh()
    expect(log).to_contain_text('third log')
    expect(detail.locator('#log-note')).to_contain_text('旧片段')
    assert page.evaluate('getSelection().toString()') == 'third log'
    assert log.evaluate('el=>el.scrollTop') == 110
    latest = detail.get_by_role('button', name='查看最新')
    latest.press('Enter')
    expect(log).to_contain_text('replacement output')
    expect(log).to_be_focused()
    assert log.evaluate(bottom)
    assert not page.evaluate('getSelection().toString()')
    page.keyboard.press('Shift+Tab')
    expect(latest).to_be_focused()
    expect(page.locator('body')).to_have_attribute('data-mode', 'edit')

    # Keep a scrolled fragment local to this step, even without a selection.
    log.evaluate('el=>el.scrollTop=52')
    first['step_records'][2]['log'] = 'another fragment\n' * 100
    refresh()
    expect(log).to_contain_text('replacement output')
    assert log.evaluate('el=>el.scrollTop') == 52
    start = detail.locator('[data-detail-start]')
    start.focus()
    scroll = "document.querySelector('#detail')" if narrow else "document.scrollingElement"
    log.evaluate("el=>el.scrollIntoView({block:'end'})")
    before = page.evaluate(f"{scroll}.scrollTop")
    assert before > 80
    refresh()
    expect(start).to_be_focused()
    assert page.evaluate(f"{scroll}.scrollTop") == before
    detail.locator('[data-step="0"]').click()
    expect(log).to_contain_text('first log')
    expect(detail.locator('#log-note')).not_to_contain_text('旧片段')
    assert log.evaluate(bottom)
    assert page.evaluate(f'{scroll}.scrollTop') < before
    log.evaluate("""el=>{
      const range=document.createRange(),selection=getSelection();
      range.selectNodeContents(el);
      selection.removeAllRanges();
      selection.addRange(range);
    }""")
    selected = page.evaluate('getSelection().toString()')
    assert selected.count('first log') == 100
    refresh()
    assert page.evaluate('getSelection().toString()') == selected
    if narrow:
        detail.locator('#back-to-tasks').click()
        refresh()
        rows.first.click()
        expect(log).to_contain_text('first log')
        assert log.evaluate(bottom)
    detail.locator('[data-step="2"]').click()
    expect(log).to_contain_text('another fragment')
    assert log.evaluate(bottom)
    # A new execution, a different log source and removal all invalidate
    # the previous reading position, even with the same task ID.
    for field in ('job_uuid', 'claimed_at', 'started_at'):
        log.evaluate('el=>el.scrollTop=75')
        record = first['step_records'][2]
        target = record if field == 'started_at' else first
        target[field] = 'synthetic' if field == 'job_uuid' else first['created_at']
        record['log'] = (field + ' changed\n') * 100
        refresh()
        expect(log).to_contain_text(field + ' changed')
        assert log.evaluate(bottom)
    log.evaluate('el=>el.scrollTop=56')
    first['step_records'][2].clear()
    first['entry_log'] = 'entry only\n' * 100
    refresh()
    expect(log).to_contain_text('entry only')
    expect(detail.locator('#log-note')).to_have_text('入口日志')
    log.focus()
    log.evaluate('el=>el.scrollTop=56')
    first.pop('entry_log')
    refresh()
    expect(log).to_have_count(0)
    expect(detail.locator('[data-detail-tab="logs"]')).to_be_focused()


def check_selection(page, tasks, origin):
    def refresh():
        page.evaluate('window.pollTasks()')

    for width in (1280, 390, 320):
        narrow = width < 800
        page.set_viewport_size({'width': width, 'height': 844})
        first = {
            'id': 'GQ-0000000000000011', 'name': 'Long task', 'description': '',
            'digest': 'a' * 64, 'version': 'A', 'agent': 'Codex', 'stage': 0,
            # The first step must be outside the viewport when reading the last.
            'steps': ['first', 'long step name ' * 100, 'last'], 'state': 'ready', 'phase': 'ready',
            'step_records': [{'log': 'first log\n' * 100}, {}, {'log': 'third log\n' * 100}],
            'events': [], 'checks': [], 'resources': {'gpus': 1},
            'created_at': '2026-12-01T12:00:00+00:00', 'project': 'synthetic',
        }
        second = dict(first, id='GQ-0000000000000012', digest='b' * 64, name='Short task',
                      steps=['single'], step_records=[{'log': 'only log'}])
        tasks[:] = [first, second]
        page.goto(origin + '/')
        detail = page.locator('#detail')
        rows = page.locator('.task-row')
        if narrow:
            rows.first.click()
        check_log_reader(page, first, refresh, narrow)
        log = detail.locator('.log-box')
        start = detail.locator('[data-detail-start]')
        start.focus()
        tasks.pop(0)
        refresh()
        expect(detail.locator('h2')).to_have_text('Short task')
        expect(detail.locator('.pipeline-step.active')).to_have_attribute('data-step', '0')
        expect(log).to_have_count(0)
        if narrow:
            expect(page.locator('#refresh')).to_be_focused()
            expect(page.locator('#detail[role=dialog]')).to_have_count(0)
            rows.first.click()
        else:
            expect(detail.locator('h2')).to_be_focused()
            rows.first.locator('[data-start]').focus()
            second['digest'] = 'c' * 64
            refresh()
            expect(rows.first).to_be_focused()

        start.focus()
        second['digest'] = 'd' * 64
        refresh()
        expect(detail.locator('#back-to-tasks' if narrow else 'h2')).to_be_focused()
        detail.locator('[data-step="0"]').click()
        expect(log).to_have_text('only log')
        tasks.clear()
        refresh()
        expect(page.locator('#detail[role=dialog], [inert]')).to_have_count(0)
        expect(page.locator('#refresh')).to_be_focused()
        expect(rows).to_have_count(0)

        # Polling may remove the original while a native dialog owns focus.
        first['version_action'] = 'revise'
        tasks[:] = [first, second]
        refresh()
        if narrow:
            rows.first.click()
        edit = detail.locator('[data-detail-version]')
        edit.click()
        refresh()
        page.locator('#cancel-version').click()
        expect(edit).to_be_focused()
        edit.click()
        tasks.pop(0)
        refresh()
        page.locator('#cancel-version').click()
        expect(page.locator('#refresh') if narrow else detail.locator('h2')).to_be_focused()
        expect(page.locator('#detail[role=dialog], [inert]')).to_have_count(0)


def check_search(page, tasks, origin):
    template = {
        'state': 'completed', 'agent': 'Codex', 'project': 'demo', 'description': '',
        'version': 'one', 'steps': ['first'], 'stage': 0, 'step_records': [],
        'events': [], 'checks': [], 'resources': {'gpus': 1},
    }
    tasks[:] = [dict(template, name=name, id='GQ-' + str(i).zfill(16))
                for i, name in enumerate(('日报', '周报', '月报'), 1)]
    page.set_viewport_size({'width': 320, 'height': 844})
    page.goto(origin + '/')
    page.evaluate('()=>{window.prompts=[];window.confirm=text=>{prompts.push(text);return false}}')
    assert page.evaluate('prompts') == []
    page.locator('[data-filter="history"]').click()
    toggle = page.locator('#search-toggle')
    field = page.locator('#search')
    rows = page.locator('.task-row')
    cleanup = page.locator('#cleanup-history')
    expect(cleanup).to_be_enabled()
    expect(cleanup).to_have_text('清理历史（3）')
    toggle.click()
    field.fill('周报')
    expect(rows).to_have_count(1)
    expect(cleanup).to_be_disabled()
    expect(cleanup).to_contain_text('清空搜索')
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    page.evaluate('window.pollTasks()')
    expect(field).to_be_focused()
    expect(cleanup).to_be_disabled()
    field.fill('no matches')
    expect(rows).to_have_count(0)
    expect(cleanup).to_be_disabled()
    cleanup.dispatch_event('click')
    assert page.evaluate('prompts') == []
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    field.fill('')
    expect(cleanup).to_be_enabled()

    # Keep the last committed filter throughout candidate selection and a poll.
    field.evaluate("el=>el.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}))")
    expect(cleanup).to_be_disabled()
    for candidate in ('y', 'yu', 'yue'):
        field.evaluate("""(el,value)=>{
          el.value=value;
          el.dispatchEvent(new InputEvent('input',{data:value,isComposing:true,bubbles:true}));
        }""", candidate)
        expect(rows).to_have_count(3)
    page.evaluate('window.pollTasks()')
    expect(rows).to_have_count(3)
    expect(cleanup).to_be_disabled()
    field.evaluate("""el=>{
      el.value='月报';
      el.dispatchEvent(new CompositionEvent('compositionend',{data:el.value,bubbles:true}));
    }""")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text('月报')
    expect(cleanup).to_be_disabled()
    # Sending the duplicate final input must leave the committed row intact.
    field.evaluate("""el=>{
      window.matchRow=document.querySelector('.task-row');
      el.dispatchEvent(new InputEvent('input',{data:el.value,bubbles:true}));
    }""")
    assert rows.evaluate('el=>el===matchRow')
    field.fill('')
    field.evaluate("""el=>{
      el.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}));
      el.dispatchEvent(new CompositionEvent('compositionend',{data:'',bubbles:true}));
    }""")
    expect(cleanup).to_be_enabled()
    field.fill('周报')
    toggle.click()
    field.evaluate("""el=>{
      el.value='late';
      el.dispatchEvent(new CompositionEvent('compositionend',{data:el.value,bubbles:true}));
    }""")
    page.evaluate('window.pollTasks()')
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    expect(field).to_have_value('')
    expect(rows).to_have_count(3)
    expect(cleanup).to_be_enabled()
    cleanup.click()
    assert len(page.evaluate('prompts')) == 1
    assert '3 条' in page.evaluate('prompts[0]')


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

    tasks = [task]
    writes = []

    def respond(route):
        if route.request.method != 'GET':
            writes.append(route.request.method)
            return route.abort()
        path = urlsplit(route.request.url).path
        if path == '/api/state':
            route.fulfill(json={'tasks': tasks, 'revision': 1, 'heartbeat': {'at': stamp},
                                'capabilities': {'task_delete': True}})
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
            expect(target).to_contain_text('12-01 20:00')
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

        page.locator('[data-filter="all"]').click()
        task.update(steps=['prepare', 'train', 'report'], stage=1,
                    step_records=[{'state': 'completed'}, {'state': 'running', 'log': 'partial log'}])
        for state in ('execution_unknown', 'blocked'):
            task.update(state=state, phase='等待原任务回执')
            page.locator('#refresh').click()
            expect(detail.locator('.pipeline-step.unknown')).to_have_count(2)
            expect(detail.locator('.pipeline-step.done')).to_have_count(1)
            expect(detail.locator('.pipeline')).not_to_contain_text('执行失败')
            expect(row.locator('.mini-step.unknown')).to_have_count(2)
            expect(detail.locator('[data-detail-start]')).to_have_count(0)
        detail.locator('[data-step="1"]').click()
        expect(detail.locator('.log-box')).to_contain_text('partial log')
        for state, label in [('stopping', '等待停止确认'), ('stopped', '已停止'),
                             ('interrupted', '已中断'), ('failed', '执行失败')]:
            task.update(state=state, phase=label)
            page.locator('#refresh').click()
            expect(detail.locator('[data-step="1"] .step-top')).to_contain_text(label)
            expect(detail.locator('.log-box')).to_contain_text('partial log')
        detail.locator('[data-detail-tab="overview"]').click()
        task.update(steps=['train'], stage=0, step_records=[])

        legacy = 'CPU 准备检查通过，等待你在网页点击开始'
        task.update(state='ready', events=[legacy], checks=[
            '代码快照已校验', '输入路径已检查', '执行入口已检查', 'GPU 兼容性将在运行时验证',
        ], created_at='2026-12-04T04:00:00Z')
        page.locator('#refresh').click()
        page.locator('[data-filter="all"]').click()
        checks = detail.locator('.preflight')
        summary = checks.get_by_text('启动前检查已通过（4 项）', exact=False)
        gpu_check = checks.get_by_text('GPU 兼容性将在运行时验证', exact=True)
        expect(summary).to_be_visible()
        expect(gpu_check).to_be_hidden()
        expect(detail.locator('.lifecycle')).to_have_count(0)
        summary.click()
        expect(gpu_check).to_be_visible()
        page.locator('#refresh').click()
        expect(gpu_check).to_be_visible()
        detail.locator('[data-detail-tab="events"]').click()
        timeline = detail.locator('.lifecycle')
        expect(timeline.locator('li')).to_have_text(['已提交任务 · 12-04 12:00', '准备检查已通过，等待点击开始'])
        expect(checks).to_have_count(0)

        task['control_receipts'] = [{
            'outcome': 'withdrawn', 'actor': {'account': 'alice'},
            'at': '2026-12-04T04:16:25.499541+00:00',
        }]
        task.update(state='withdrawn', phase='已撤回', phase_updated_at=task['control_receipts'][0]['at'])
        page.locator('#refresh').click()
        expect(timeline.locator('li')).to_have_text([
            '已提交任务 · 12-04 12:00', 'CPU 准备检查已通过', '撤单已确认 · 12-04 12:16',
        ])
        task.pop('control_receipts')
        for state, phase in [('completed', '已完成'), ('failed', '运行失败')]:
            task.update(state=state, phase=phase)
            page.locator('#refresh').click()
            expect(detail.locator('.detail-header')).to_contain_text(phase)
            expect(timeline).to_contain_text('CPU 准备检查已通过')
            expect(detail).not_to_contain_text('等待点击开始')

        task.update(state='stopped', phase='任务已停止', approved_at='2026-12-04T04:10:00Z',
                    claimed_at='2026-12-04T04:12:00Z', stopped_at='2026-12-04T04:17:00Z',
                    step_records=[{'started_at': '2026-12-04T04:13:00Z'}], control_receipts=[
                        {'outcome': 'review_closed', 'at': '2026-12-04T04:18:00Z', 'evidence': '合成回执'},
                        {'outcome': 'stop_requested', 'at': '2026-12-04T04:16:25.499541+00:00'},
                    ])
        page.locator('#refresh').click()
        expect(timeline.locator('li')).to_have_text([
            '已提交任务 · 12-04 12:00', 'CPU 准备检查已通过', '已确认启动授权 · 12-04 12:10',
            '正在派发任务 · 12-04 12:12', '任务已开始运行 · 12-04 12:13',
            '已记录停止请求 · 12-04 12:16', '已证实终止 · 12-04 12:17', '已异常结案 · 12-04 12:18 · 合成回执',
        ])
        page.set_viewport_size({'width': 390, 'height': 844})
        row.click()
        expect(detail).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        # Poll without moving focus to the refresh button.
        page.add_init_script("""
          window.setInterval=(callback,ms)=>{if(ms===5000)window.pollTasks=callback;};
        """)
        check_selection(page, tasks, origin)
        check_search(page, tasks, origin)
        assert not writes, writes
        assert not errors, errors
        browser.close()
    print(f'{browser_name}: task progress, checks, lifecycle, focus, log reading, search and history guards passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--browser', choices=['chromium', 'webkit'], default='chromium')
    replay(parser.parse_args().browser)
