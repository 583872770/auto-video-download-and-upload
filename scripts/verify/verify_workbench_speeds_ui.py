"""Workbench speed totals, session output, instance isolation and unavailable samples."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
from app import create_app
from scripts.verify.support import QuietHandler
from webapp.browser import browser_options


def main():
    output = Path('.runtime/verify/workbench-speeds')
    output.mkdir(parents=True, exist_ok=True)
    environment = {key: value for key, value in os.environ.items() if not key.startswith(('VIDEO_', 'MYSQL_', 'LOGIN_'))}
    with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, environment, clear=True):
        root = Path(temporary)
        config = root / 'config.yaml'
        config.write_text('path: videos\nproxy_mode: direct\nmin_free_gb: 0\n', encoding='utf-8')
        app = create_app(config, root / 'state', start_worker=False, role='hybrid',
                         instance_id='alpha', database_url='sqlite:///' + (root / 'test.db').as_posix())
        store = app.extensions['task_store']
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{server.server_port}'
        state = {'mode': 'normal', 'source': 'youtube'}
        errors, writes = [], []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, **browser_options(pw.chromium))
                page = browser.new_page(viewport={'width': 1440, 'height': 1050}, reduced_motion='reduce')
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('request', lambda request: writes.append(request.url) if request.method in ('POST', 'PUT', 'DELETE') else None)
                page.route('**/api/instances?compact=1', lambda route: route.fulfill(json={'instance_id': 'alpha', 'items': [
                    {'id': name, 'name': name, 'role': 'hybrid', 'online': True, 'running': 2, 'paused': 0, 'stop_requested': 0, 'error': ''}
                    for name in ('alpha', 'beta')]}))
                capacity = app.test_client().get('/api/status').json
                page.route('**/api/status', lambda route: route.fulfill(json=deepcopy(capacity)))

                def status(route):
                    if state['mode'] == 'error':
                        route.abort()
                        return
                    identity = route.request.headers.get('x-instance-id')
                    stamp = time.time() - (30 if state['mode'] == 'stale' else 0)
                    speeds = [8e6, 12e6] if identity == 'alpha' else [3e6]
                    active = [dict(id=f'{identity}-{index}', title=f'视频 {index + 1}', status='running',
                        instance_id=identity, progress=dict(stage='downloading', speed=speed, _reported_at=stamp, last_bytes_at=stamp))
                        for index, speed in enumerate(speeds)]
                    active.append(dict(id='waiting', title='等待请求', status='running', progress=dict(stage='waiting_request', speed=99e6, _reported_at=stamp)))
                    if state['mode'] == 'empty':
                        active = []
                    session = None if state['mode'] == 'empty' else dict(
                        id=identity + '-session', started_at='2026-11-14T00:00:00+00:00', elapsed_seconds=1000,
                        file_bytes_exact='1000000000', test_file_bytes_exact='1000000000', downloaded_file_bytes_exact='2000000000',
                        file_count=10, output_mbps=16 if identity == 'alpha' else 48)
                    job = dict(id=identity + '-job', name='速度图测试任务', customer='测试客户',
                               queued=1, running=len(active), succeeded=0, failed=0, state='queued')
                    if state['source'] == 'huggingface':
                        paused = state['mode'] == 'paused'
                        # 暂停领取保留实例的任务选择，与当前工作台数据合同一致。
                        dataset = dict(id='fixture-hf', task_type='huggingface', customer='测试客户',
                                       name='数据集速度图', source='fixture/bucket', state='transferring',
                                       storage_mode='test', selected_here=True, in_flight=not paused, stopping=False,
                                       total=4, busy=0 if paused else 4, completed=0, failed=0, completed_bytes=0, paused=int(paused))
                        dataset_metrics = dict(download_bps=None, output_mbps=None) if paused else dict(
                            download_bps=12_000_000, output_mbps=24, session_bytes_exact='1200000000')
                        lock = None if paused else dict(job_id=dataset['id'], reason='active')
                        route.fulfill(json=dict(selected_job_id=dataset['id'], job=None, dataset=dataset,
                                                selection_lock=lock, dataset_metrics=dataset_metrics, online=True,
                                                paused=True, running=0, queued=0, error='', session=None))
                        return
                    route.fulfill(json=dict(selected_job_id=job['id'], job=job, online=state['mode'] != 'offline',
                        paused=False, running=len(active), queued=0, active_tasks=active, error='', session=session))

                def delivery_speed(route):
                    assert 'source=' + state['source'] in route.request.url
                    identity = route.request.headers.get('x-instance-id')
                    end = int(time.time() // 600) * 600
                    start = end - 86400
                    points = [dict(start_at=begin, end_at=begin + 600, file_bytes_exact='0',
                                   file_count=0, mbps=0, partial=False) for begin in range(start, end, 600)]
                    if state['source'] == 'huggingface' and identity == 'beta':
                        points[-1].update(file_bytes_exact='900000000', file_count=2, mbps=12)
                    elif identity == 'alpha':
                        points[-1].update(file_bytes_exact='1800000000', file_count=4, mbps=24)
                    route.fulfill(json=dict(start_at=start, end_at=end, interval_seconds=600, points=points))

                def live(route):
                    mode = state['mode']
                    if mode == 'error':
                        route.abort()
                        return
                    identity = route.request.headers.get('x-instance-id')
                    active = 0 if mode == 'empty' else 2 if identity == 'alpha' else 1
                    measured = 0 if mode == 'stale' else active
                    speed = (20e6 if identity == 'alpha' else 3e6) if measured else 0
                    stamp = time.time()
                    route.fulfill(json=dict(time=stamp, paused=False, rows=[],
                        counts=dict(downloading=active, pending_transfer=0, pending_start=0, disk_wait=0, idle=0),
                        disk_waiting=dict(download=0, processing=0), queue=dict(processing=0, retry=0, ready=0),
                        transfer_summary=dict(time=stamp, transferring=active, measured=measured, speed=speed)))

                def update_mode(mode):
                    state['mode'] = mode
                    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

                page.route('**/api/jobs/workbench*', status)
                page.route('**/api/workbench/live', live)
                page.route('**/api/workbench/delivery-speed?source=*', delivery_speed)
                files = [dict(seq=index, path=name, size=size, size_estimated=estimated,
                              downloaded_bytes=downloaded, attempts=1, state='testing',
                              download_bps=1000, started_at=time.time(), logs=[])
                         for index, (name, size, estimated, downloaded) in enumerate([
                             ('known.bin', 10_000_000, False, 2_000_000),
                             ('unknown.bin', 0, True, 3_000_000),
                             ('empty.bin', 0, False, 0),
                             ('waiting.bin', 0, True, None)], start=1)]
                page.route('**/api/workbench/dataset-files?*', lambda route: route.fulfill(
                    json=dict(job_id='fixture-hf', files=[] if state['mode'] == 'paused' else files)))
                page.route('**/api/jobs/datasets/fixture-hf/objects/*/log', lambda route: route.fulfill(
                    json=dict(files[0], state='running', live=True, error=None, retry_at=None,
                              instance_id='beta', finished_at=None)))
                page.goto(base + '/workbench?instance_id=alpha')
                expect(page.get_by_role('heading', name='近 24 小时平均交付速度')).to_be_visible()
                expect(page.locator('.delivery-column')).to_have_count(144)
                page.get_by_text('查看每 10 分钟交付明细').click()
                expect(page.locator('.delivery-details tbody tr').first).to_contain_text('24 Mbps')
                page.get_by_text('查看每 10 分钟交付明细').click()
                download = page.locator('#workbench-download-speed')
                produced = page.locator('#workbench-output-speed')
                panel = page.get_by_role('region', name='下载与产出速度', exact=True)
                expect(download).to_have_text('20.00')
                expect(produced).to_have_text('2.00')
                expect(panel).to_contain_text('160.00 Mbps')
                expect(panel).to_contain_text('16.00 Mbps')
                assert panel.bounding_box()['y'] > page.locator('.download-console').bounding_box()['y']
                page.screenshot(path=str(output / 'speeds-1440.png'), full_page=True)
                nav = page.get_by_role('navigation', name='主导航')
                header_task = page.locator('#header-task')
                header_download = page.locator('#header-download')
                header_output = page.locator('#header-output')
                power = page.locator('#header-power')
                for target in ('任务中心', '下载工作台'):
                    nav.get_by_role('link', name=target, exact=True).click()
                    expect(page.get_by_role('heading', name=target, exact=True)).to_be_visible()
                    expect(header_task).to_have_text('速度图测试任务')
                    expect(header_download).to_have_text('20.00 MB/s')
                    expect(header_output).to_have_text('2.00 MB/s')
                    expect(power).to_have_attribute('aria-checked', 'true')
                    expect(page.locator('#header-cooling')).to_be_visible()
                    expect(page.locator('.buffer-meter')).to_be_visible()
                page.locator('#header-instance').select_option('beta')
                expect(page.get_by_text('近 24 小时暂无交付。')).to_be_visible()
                expect(download).to_have_text('3.00')
                expect(produced).to_have_text('6.00')
                update_mode('stale')
                expect(download).to_have_text('0.00', timeout=12000)
                expect(produced).to_have_text('6.00')
                expect(panel).to_contain_text('0 / 1 个任务有新鲜速度采样')
                update_mode('offline')
                expect(produced).to_have_text('—', timeout=12000)
                expect(panel).to_contain_text('实例离线')
                update_mode('empty')
                expect(download).to_have_text('0.00', timeout=12000)
                expect(produced).to_have_text('—')
                expect(panel).to_contain_text('暂无当前会话')
                update_mode('normal')
                expect(produced).to_have_text('6.00', timeout=12000)
                update_mode('error')
                expect(download).to_have_text('—', timeout=12000)
                expect(panel).to_contain_text('等待实时采样')
                update_mode('normal')
                expect(download).to_have_text('3.00', timeout=12000)
                for width in (768, 390, 360):
                    page.set_viewport_size({'width': width, 'height': 844})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
                    page.screenshot(path=str(output / f'speeds-{width}.png'), full_page=True)
                state['source'] = 'huggingface'
                page.reload()
                expect(page.get_by_role('heading', name='数据集处理进度')).to_be_visible()
                chart = page.locator('section').filter(
                    has=page.get_by_role('heading', name='近 24 小时平均交付速度', exact=True))
                expect(chart).to_contain_text('beta · 数据集')
                expect(page.locator('.delivery-column').last).to_have_attribute(
                    'title', re.compile('12 Mbps.*2 个文件'))
                expect(panel).to_be_visible()
                expect(download).to_have_text('12.00')
                expect(produced).to_have_text('3.00')
                expect(panel).to_contain_text('本会话已产出 1.200000 GB')
                active_files = page.get_by_role('region', name='处理中的文件', exact=True)
                expect(active_files).to_contain_text('已下载 2 MB / 10 MB')
                expect(active_files).to_contain_text('已下载 3 MB / 总大小未知')
                expect(active_files).to_contain_text('已下载 0 B / 0 B')
                expect(active_files.locator('.file-row').last).to_contain_text('待上报')
                for width in (1440, 390, 360):
                    page.set_viewport_size({'width': width, 'height': 1050})
                    assert chart.bounding_box()['y'] + chart.bounding_box()['height'] <= active_files.bounding_box()['y']
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
                    page.screenshot(path=str(output / f'file-progress-{width}.png'), full_page=True)
                active_files.get_by_role('button', name='查看执行详情').first.click()
                dialog = page.get_by_role('dialog')
                expect(dialog).to_contain_text('文件大小：10 MB')
                expect(dialog).to_contain_text('下载进度：已下载 2 MB / 10 MB')
                dialog.get_by_role('button', name='关闭对话框', exact=True).click()
                page.set_viewport_size({'width': 1440, 'height': 1050})
                for target in ('任务中心', '下载工作台'):
                    nav.get_by_role('link', name=target, exact=True).click()
                    expect(page.get_by_role('heading', name=target, exact=True)).to_be_visible()
                    expect(header_task).to_have_text('数据集速度图')
                    expect(header_download).to_have_text('12.00 MB/s')
                    expect(header_output).to_have_text('3.00 MB/s')
                    expect(power).to_have_attribute('aria-checked', 'true')
                    expect(page.locator('#header-cooling')).to_have_count(0)
                    expect(page.locator('.buffer-meter')).to_have_count(0)
                nav.get_by_role('link', name='任务中心', exact=True).click()
                update_mode('paused')
                expect(power).to_have_attribute('aria-checked', 'false')
                expect(power).to_be_enabled()
                expect(header_task).to_have_text('数据集速度图')
                nav.get_by_role('link', name='下载工作台', exact=True).click()
                expect(page.locator('#download-job')).to_have_value('fixture-hf')
                assert not errors, errors
                assert not writes, writes
                browser.close()
            print(json.dumps({'ok': True, 'browser_errors': errors, 'screenshots': str(output)}))
        finally:
            server.shutdown()
            server.server_close()
            store.db.engine.dispose()


if __name__ == '__main__':
    main()
