"""Check task version controls in a browser against an isolated CPU queue."""
import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright, expect

from gpuqueue.control import Control
from gpuqueue.core import Store
from gpuqueue.web import Handler


def replay_close(page, base, store, manifest, home):
    with patch('gpuqueue.core.HOME', home):
        expired, _ = store.submit({**manifest, 'title': 'Synthetic silent expiry'})
        blocked, _ = store.submit({**manifest, 'title': 'Synthetic blocked execution'})
    expired['public']['state'] = 'execution_unknown'
    expired['internal'].update(request_uuid='fixture-allocation', job_uuid='fixture-job',
                               dispatch='submitted', dispatched_at=time.time()-3600)
    blocked['public']['state'] = 'blocked'
    blocked['internal']['dispatch'] = 'unknown'
    for task in (expired, blocked):
        store.save(task)

    page.set_viewport_size({'width': 1400, 'height': 960})
    page.goto(base + '/?task=' + expired['id'])
    attention = page.locator('#stats .attention .stat-value')
    expect(attention).to_have_text('03')
    for task, count in [(expired, '02'), (blocked, '01')]:
        row = page.locator(f'[data-id="{task["id"]}"]')
        row.click()
        page.get_by_role('button', name='异常结案', exact=True).click()
        page.locator('#confirm-stop').click()
        expect(page.locator('#stop-error')).to_have_text('请填写核查依据。')
        page.locator('#stop-evidence').fill('Synthetic runner and allocation records checked')
        with page.expect_response(lambda response: response.url.endswith('/' + task['id'] + '/close')) as result:
            page.locator('#confirm-stop').click()
        assert result.value.status == 200
        expect(attention).to_have_text(count)
        expect(row.locator('.badge')).to_have_text('已异常结案')
        expect(page.locator('#detail .badge')).to_have_text('已异常结案')
        expect(row.locator('xpath=preceding-sibling::div[contains(@class,"section-label")][1]')).to_contain_text('已归档')

    page.locator('[data-filter="history"]').click()
    expect(page.locator('#cleanup-history')).to_have_text('清理历史（2）')
    page.set_viewport_size({'width': 320, 'height': 844})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.set_viewport_size({'width': 1400, 'height': 960})
    page.once('dialog', lambda dialog: dialog.accept())
    page.get_by_role('button', name='删除任务记录').click()
    expect(page.locator(f'[data-id="{blocked["id"]}"]')).to_have_count(0)
    expect(page.locator('#cleanup-history')).to_have_text('清理历史（1）')
    page.once('dialog', lambda dialog: dialog.accept())
    page.locator('#cleanup-history').click()
    expect(page.locator(f'[data-id="{expired["id"]}"]')).to_have_count(0)
    expect(page.locator('#cleanup-history')).to_be_hidden()
    expect(attention).to_have_text('01')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', choices=['chromium', 'webkit'], default='chromium')
    parser.add_argument('--executable', help='Path to an existing Playwright browser binary')
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        project = home / 'project'
        project.mkdir()
        source = project / 'test.py'
        source.write_text('print("original")\n')
        store = Store(home / 'state')
        manifest = dict(title='Synthetic draft', project=str(project), code_files=['test.py'],
                        steps=[{'name': 'Fixture step', 'argv': ['/usr/bin/python3', '{code}/test.py']}])
        with patch('gpuqueue.core.HOME', home):
            old, _ = store.submit(manifest)
            failed, _ = store.submit({**manifest, 'title': 'Synthetic failed'})
        failed['public'].update(state='failed', failureReason='Synthetic failure', gpu_handoff='awaiting_receipt',
                                step_records=[{'name': 'Fixture step', 'state': 'failed', 'log': 'synthetic log'}])
        store.save(failed)
        with patch('gpuqueue.core.HOME', home):
            retry, _ = store.submit({**manifest, 'title': 'Synthetic retry'}, retry_of=failed['id'])
        # Speculative browser connections must not block application requests.
        with (ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server,
              patch.object(Control, 'owner', return_value={'uid': 1000, 'account': 'fixture-owner'})):
            server.control = Control(store)
            server.assets = Path(__file__).resolve().parents[1] / 'web'
            server.host_monitor = Mock()
            server.host_monitor.state.return_value = {'available': False, 'text': ''}
            worker = Thread(target=server.serve_forever)
            worker.start()
            base = 'http://127.0.0.1:' + str(server.server_port)
            try:
                with sync_playwright() as player:
                    browser_type = getattr(player, args.browser)
                    browser = browser_type.launch(executable_path=args.executable)
                    page = browser.new_page(viewport={'width': 1400, 'height': 960})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    # Keep the first tab on its old snapshot until the Start request.
                    page.add_init_script('window.setInterval = () => 0')
                    page.goto(base + '/?task=' + old['id'], wait_until='domcontentloaded')
                    start = page.get_by_role('button', name='开始这一版任务')
                    expect(start).to_be_visible()
                    expect(page.locator('#account-summary')).to_have_text('采集暂不可用')
                    with patch('gpuqueue.core.HOME', home):
                        source.write_text('print("corrected")\n')
                        revised, _ = store.submit({**manifest, 'title': 'Synthetic revised'}, replaces=old['id'])
                    with page.expect_response(lambda response: response.request.method == 'POST' and
                                              response.url.endswith('/' + old['id'] + '/start')) as result:
                        start.click()
                    assert result.value.status == 409
                    old_row = page.locator('[data-id="' + old['id'] + '"]')
                    expect(old_row.locator('.badge')).to_have_text('已被替代')
                    expect(old_row.locator('[data-start]')).to_have_count(0)
                    page.get_by_role('button', name='最新可启动版本 · ' + revised['id']).click()
                    expect(page.locator('#detail h2')).to_have_text('Synthetic revised')
                    page.get_by_role('button', name='撤回草稿', exact=True).click()
                    expect(page.get_by_role('dialog', name='撤回草稿？')).to_be_visible()
                    expect(page.locator('#stop-context')).to_contain_text(revised['digest'][:12])
                    with page.expect_response(lambda response: response.request.method == 'POST' and
                                              response.url.endswith('/' + revised['id'] + '/withdraw')) as result:
                        page.get_by_role('button', name='确认撤回草稿').click()
                    assert result.value.status == 200
                    assert result.value.json()['receipt']['outcome'] == 'withdrawn'
                    request = result.value.request.post_data_json
                    assert request['digest'] == revised['digest'] and len(request['confirmation']) == 64
                    expect(page.locator('#detail .badge')).to_have_text('已撤回')
                    expect(page.locator('#detail [data-detail-start]')).to_have_count(0)
                    revised_row = page.locator('[data-id="' + revised['id'] + '"]')
                    page.locator('[data-filter="ready"]').click()
                    expect(old_row).to_have_count(0)
                    expect(revised_row).to_have_count(0)
                    page.locator('[data-filter="history"]').click()
                    expect(old_row.locator('.badge')).to_have_text('已被替代')
                    expect(revised_row.locator('.badge')).to_have_text('已撤回')
                    expect(revised_row.locator('[data-start]')).to_have_count(0)

                    failed_title = page.locator('[data-id="' + failed['id'] + '"] .task-title')
                    latest_retry = page.get_by_role('button', name='最新可启动版本 · ' + retry['id'])
                    failed_title.click()
                    expect(page.get_by_text('等待执行器确认归还 GPU 设备', exact=True)).to_be_visible()
                    latest_retry.click()
                    expect(page.locator('#detail [data-detail-start]')).to_be_visible()
                    page.get_by_role('button', name='原失败任务 · ' + failed['id']).click()
                    page.get_by_role('button', name='步骤日志').click()
                    expect(page.locator('.log-box')).to_contain_text('synthetic log')
                    for width in [1400, 390, 320]:
                        page.set_viewport_size({'width': width, 'height': 960})
                        if width == 390:
                            failed_title.click()
                        expect(latest_retry).to_be_visible()
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
                    replay_close(page, base, store, manifest, home)
                    assert not errors, errors
                    browser.close()
            finally:
                server.shutdown()
                worker.join()
    print(f'{args.browser} passed: task versions, owner closure, attention counts, single deletion and history cleanup.')


if __name__ == '__main__':
    main()
