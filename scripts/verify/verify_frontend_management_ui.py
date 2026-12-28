"""Vue management workflows against isolated fleet HTTP servers and SQLite.

External database probes, Mihomo and browser login are stubbed; routing,
authentication, versions, forwarding, persistence and CSRF are real.
"""
import base64
from contextlib import ExitStack
from io import BytesIO
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from flask import Flask
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server
from app import create_app
from scripts.verify.support import QuietHandler
from webapp.account_routes import PREFIX
from webapp.browser import browser_options
from webapp.database import instances
from webapp.deployment import DeploymentGateway
from webapp.tasks.datasets.capacity import Capacity, LinkCapacity
from webapp.fleet_routes import rpc as instance_rpc


def token(client):
    return {'X-CSRF-Token': re.search(r'name="csrf-token" content="([^"]+)"', client.get('/login').text)[1]}


def main(*, settings_only=False):
    output = Path('.runtime/verify/frontend-management')
    output.mkdir(parents=True, exist_ok=True)
    environment = {k: v for k, v in os.environ.items() if not k.startswith(('VIDEO_', 'MYSQL_', 'LOGIN_', 'REDIS_'))}
    environment['VIDEO_ACCOUNT_ENCRYPTION_KEY'] = base64.urlsafe_b64encode(b'm' * 32).decode()
    with tempfile.TemporaryDirectory(prefix='vue-management-') as temporary, patch.dict(os.environ, environment, clear=True), ExitStack() as stack:
        root = Path(temporary)
        apps, servers, gateways, proxy_states = {}, [], {}, {}

        def serve(app):
            server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
            return f'http://127.0.0.1:{server.server_port}'

        addresses = {}
        for identity in ('alpha', 'beta'):
            base = root / identity
            base.mkdir()
            config = base / 'config.yaml'
            config.write_text(f'path: videos-{identity}\nproxy_mode: direct\nmin_free_gb: 0\n'
                              'disk_min_free_gb: 0\ndisk_resume_free_gb: 0\n'
                              'dataset_file_concurrency: 0\nnemo_file_concurrency: 0\n', encoding='utf-8')
            app = create_app(config, base / 'state', start_worker=False, role='hybrid', instance_id=identity,
                             instance_name=identity, database_url='sqlite:///' + (root / 'shared.db').as_posix())
            apps[identity] = app
            gateway = DeploymentGateway(config, base / 'state', load_environment=False)
            gateway.profile.update(instance_id=identity, instance_name=identity, mysql_host=f'{identity}.mysql.test',
                                   mysql_port=3306, mysql_database='shared', mysql_user='fixture', mysql_password='mysql-fixture-secret',
                                   redis_url='redis://:redis-fixture-secret@cache.test:6379/1')
            gateway.active = app
            gateway.running_profile = dict(gateway.profile)
            app.extensions['deployment_gateway'] = gateway
            gateways[identity] = gateway
            addresses[identity] = serve(app)
            with app.extensions['task_store'].connect() as db:
                db.execute(instances.update().where(instances.c.id == identity).values(url=addresses[identity]))
            # Deterministic local proxy provider, with the actual Flask APIs and fleet forwarding.
            manager = app.extensions['clash']
            fake = {'installed': True, 'running': False, 'selected': f'{identity}-one',
                    'proxy_url': 'http://127.0.0.1:7890', 'error': '', 'active_subscription_id': '',
                    'subscriptions': [], 'notices': [], 'testing': {'running': False},
                    'nodes': [{'name': f'{identity}-{name}', 'type': 'ss', 'delay': 20, 'cooling_until': 0} for name in ('one', 'two')],
                    'rotation': {'id': '', 'enabled': False, 'nodes': [], 'every': 1, 'count_failures': True, 'start_index': 0}}
            proxy_states[identity] = fake
            stack.enter_context(patch.object(manager, 'status', side_effect=lambda fake=fake: {**fake, 'rotation': dict(fake['rotation'])}))
            stack.enter_context(patch.object(manager, 'rotation', side_effect=lambda fake=fake: dict(fake['rotation'])))
            stack.enter_context(patch.object(manager, 'configure_rotation', side_effect=lambda data, fake=fake: fake.update(rotation={**fake['rotation'], **data, 'id': '', 'start_index': 0})))
            stack.enter_context(patch.object(manager, 'select', side_effect=lambda name, fake=fake: fake.update(selected=name)))
            stack.enter_context(patch.object(manager, 'test_delays', return_value=None))
            def subscription(url, *, identity=None, name=None, activate=True, manager=manager, fake=fake):
                identity=identity or 'fixture-subscription'
                entry={'id':identity,'name':name,'url':url or 'https://subscription.test/fixture'}
                manager.config['subscriptions']=[entry]
                manager.config['active_subscription_id']=identity
                fake.update(active_subscription_id=identity,subscriptions=[{'id':identity,'name':name,'host':'subscription.test','node_count':2,'updated_at':''}])
                return 2
            stack.enter_context(patch.object(manager, 'import_subscription', side_effect=subscription))

        stack.enter_context(patch('webapp.managed_deployment.test_connections'))
        stack.enter_context(patch('webapp.deployment.test_mysql'))
        stack.enter_context(patch('webapp.fleet_routes.rpc', side_effect=lambda fleet, target, path, **kwargs:
                                   {'ready': True} if path == '/api/fleet/preflight' else instance_rpc(fleet, target, path, **kwargs)))
        client = apps['alpha'].test_client()
        headers = token(client)
        response = client.post('/api/auth/setup', headers=headers, json={'username': 'admin', 'password': 'fixture-admin-password',
                              'bootstrap_key': apps['alpha'].extensions['console_auth'].bootstrap_key})
        assert response.status_code == 201, response.json
        headers = token(client)
        accounts = []
        for number, owner in enumerate(('alpha', 'alpha', 'beta')):
            response = client.post(PREFIX, headers=headers, json={'email': f'account{number}@example.com', 'password': 'account-fixture-secret',
                                   'extra': 'private-extra', 'instance_id': owner, 'note': 'Initial note'})
            assert response.status_code == 201, response.json
            identity = response.json['id']
            cookie = f'# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-{number}\n'.encode()
            response = client.post(PREFIX + '/' + identity + '/upload', headers=headers,
                                   data={'cookie': (BytesIO(cookie), 'fixture.txt'), 'confirmed': 'true', 'version': '1'})
            assert response.status_code == 201, response.json
            accounts.append(identity)

        # A separate setup gateway must work without a business application/database.
        recovery = DeploymentGateway(root / 'recovery.yaml', root / 'recovery', load_environment=False)
        recovery.profile.update(instance_id='recovery', instance_name='Recovery', mysql_host='fixture.mysql.test', mysql_port=3306,
                                mysql_database='shared', mysql_user='fixture', mysql_password='recovery-secret', web_hosts='127.0.0.1')
        recovery.startup_error=''
        recovery_url = serve(recovery)
        errors, requests = [], []
        stop=threading.Event()
        def heartbeat():
            while not stop.wait(5):
                for app in apps.values(): app.extensions['fleet'].beat()
        beat=threading.Thread(target=heartbeat,daemon=True)
        beat.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, **browser_options(pw.chromium))
                context = browser.new_context(viewport={'width': 1440, 'height': 1100}, reduced_motion='reduce')
                name = apps['alpha'].config['SESSION_COOKIE_NAME']
                context.add_cookies([{'name': name, 'value': client.get_cookie(name).value, 'url': addresses['alpha']}])
                page = context.new_page()
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append(message.text) if message.type=='error' and ('TypeError' in message.text or 'Content Security Policy' in message.text) else None)
                page.on('request', lambda request: requests.append(request) if '/api/' in request.url else None)
                page.on('dialog', lambda dialog: dialog.accept())
                base = addresses['alpha']

                page.goto(base + '/settings?instance_id=alpha#youtube')
                picker = page.get_by_label('当前实例', exact=True)
                expect(picker).to_have_value('alpha')
                expect(picker).to_be_enabled()
                picker.select_option('beta')
                expect(picker).to_have_value('beta')
                expect(page).to_have_url(re.compile(r'/settings\?instance_id=beta#youtube$'))
                page.get_by_role('button', name=re.compile('^Hugging Face')).click()
                expect(page).to_have_url(re.compile(r'/settings\?instance_id=beta#huggingface$'))
                expect(page.get_by_role('heading', name='文件并发')).to_be_visible()
                page.reload()
                expect(picker).to_have_value('beta')
                mode = page.locator('[name="dataset-concurrency-mode"]')
                limit = page.locator('[name="dataset_file_concurrency"]')
                mode.select_option('manual')
                limit.fill('3')
                page.get_by_role('button', name=re.compile('^通用资源')).click()
                expect(page).to_have_url(re.compile(r'/settings\?instance_id=beta#maintenance$'))
                page.get_by_role('button', name=re.compile('^Hugging Face')).click()
                expect(limit).to_have_value('3')
                page.get_by_role('button', name=re.compile('^组学数据')).click()
                expect(page).to_have_url(re.compile(r'/settings\?instance_id=beta#nemo$'))
                expect(mode).to_have_value('auto')
                mode.select_option('manual')
                nemo_limit = page.locator('[name="nemo_file_concurrency"]')
                nemo_limit.fill('5')
                retry_after = page.get_by_role('switch', name='429 按源站返回时间等待', exact=True)
                expect(retry_after).to_be_checked()
                retry_after.uncheck()
                page.get_by_role('button', name='保存到 beta').click()
                expect(page.get_by_role('status')).to_contain_text('「beta」实例设置已保存')
                page.reload()
                expect(nemo_limit).to_have_value('5')
                expect(retry_after).not_to_be_checked()
                for identity, expected in [('alpha', (0, 0)), ('beta', (3, 5))]:
                    config = client.get('/api/config', headers={'X-Instance-ID': identity}).json['config']
                    assert (config['dataset_file_concurrency'], config['nemo_file_concurrency']) == expected
                    assert config['nemo_retry_after_enabled'] is (identity == 'alpha')

                page.get_by_role('button', name=re.compile('^Hugging Face')).click()
                capacity_endpoint = re.compile(r'/api/config/dataset-capacity\?source_type=huggingface$')
                page.route(capacity_endpoint, lambda route: route.fulfill(json={
                    'configured_limit': 3, 'effective_limit': 2, 'inflight': 4, 'memory_limited': True,
                }))
                page.reload()
                expect(page.get_by_text('受当前内存预算限制，有效上限已降低。')).to_be_visible()
                expect(page.get_by_text('在途文件正在收尾。', exact=False)).to_be_visible()
                page.unroute(capacity_endpoint)

                # 切到另一个实例的直链页，通过真实 RPC 读取该实例的调度快照。
                page.get_by_role('button', name=re.compile('^链接下载')).click()
                expect(page.get_by_text('预计启动上限', exact=True)).to_be_visible()
                mode.select_option('manual')
                page.locator('[name="links_file_concurrency"]').fill('100')
                page.get_by_role('button', name='保存到 beta').click()
                expect(page.get_by_role('status')).to_contain_text('「beta」实例设置已保存')
                control = LinkCapacity('fixture')
                apps['beta'].extensions['task_store'].link_capacity = control
                control.snapshot = (time.monotonic(), 100, Capacity(25, 'source'))
                page.reload()
                expect(page.get_by_text('当前有效上限', exact=True)).to_be_visible()
                expect(page.get_by_text('近期源站请求失败', exact=False)).to_be_visible()
                expect(page.locator('.metrics strong').nth(1)).to_have_text('25')
                control.snapshot = (time.monotonic(), 100, Capacity(100))
                expect(page.locator('.metrics strong').nth(1)).to_have_text('100', timeout=8000)
                expect(page.get_by_text('近期源站请求失败', exact=False)).to_have_count(0)
                apps['beta'].extensions['task_store'].link_capacity = None
                page.get_by_role('button', name=re.compile('^Hugging Face')).click()
                limit.fill('5')
                picker.select_option('alpha')
                page.get_by_role('button', name='继续编辑', exact=True).click()
                expect(picker).to_have_value('beta')
                expect(limit).to_have_value('5')
                picker.select_option('alpha')
                page.get_by_role('button', name='放弃并继续', exact=True).click()
                expect(picker).to_have_value('alpha')
                expect(mode).to_have_value('auto')
                assert not errors, errors
                if settings_only:
                    print('Instance settings navigation, scoped save and capacity messages passed.')
                    return

                dataset = client.post('/api/jobs/datasets', headers=headers, json={
                    'source': 'nvidia/fixture', 'customer': 'Fixture', 'name': 'Dataset selection',
                    'storage': {'storage_mode': 'test'},
                })
                assert dataset.status_code == 201, dataset.json
                dataset_id = dataset.json['id']
                video = client.post('/api/jobs', headers=headers, json={
                    'customer': 'Fixture', 'name': 'Video selection', 'urls': 'npNnbj46_ik',
                })
                assert video.status_code == 201, video.json
                video_id = video.json['id']
                page.goto(base + f'/jobs/{dataset_id}?tab=settings')
                expect(page.get_by_label('执行实例', exact=False)).to_have_count(0)
                page.get_by_label('任务名称', exact=False).fill('Dataset fixture')
                page.get_by_role('button', name='保存任务设置').click()
                expect(page.get_by_role('heading', name='Dataset fixture')).to_be_visible()

                page.goto(base + '/instances?instance_id=alpha')
                alpha_card = page.locator('section').filter(has=page.get_by_role('heading', name=re.compile('^alpha')))
                beta_card = page.locator('section').filter(has=page.get_by_role('heading', name=re.compile('^beta')))
                beta_card.get_by_role('button', name='选择任务', exact=True).click()
                beta_card.get_by_label('下载任务', exact=True).select_option(dataset_id)
                expect(beta_card.get_by_text('Fixture / Dataset fixture', exact=False)).to_be_visible()
                expect(alpha_card.get_by_text('尚未选择任务')).to_be_visible()
                beta_card.get_by_role('link', name='工作台', exact=True).click()
                workbench_task = page.get_by_label('下载任务', exact=True)
                expect(workbench_task).to_have_value(dataset_id)
                workbench_task.select_option(video_id)
                expect(workbench_task).to_have_value(video_id)
                page.reload()
                expect(workbench_task).to_have_value(video_id)
                page.goto(base + '/instances?instance_id=alpha')
                expect(beta_card.get_by_text('Fixture / Video selection', exact=False)).to_be_visible()
                expect(alpha_card.get_by_text('尚未选择任务')).to_be_visible()

                page.goto(base + '/accounts?instance_id=alpha')
                expect(page.get_by_role('heading', name='账号管理', exact=True)).to_be_visible()
                expect(page.get_by_role('row').filter(has_text='account0@example.com')).to_be_visible()
                page.get_by_role('row').filter(has_text='account0@example.com').get_by_role('button', name='管理', exact=True).click()
                detail = page.get_by_role('dialog', name='账号详情', exact=True)
                expect(detail.get_by_label('密码', exact=True)).to_have_value('')
                page.get_by_role('button', name='查看附加信息', exact=True).click()
                expect(detail.get_by_label('附加信息', exact=True)).to_have_value('private-extra')
                detail.get_by_role('button', name='隐藏', exact=True).click()
                expect(detail.get_by_label('附加信息', exact=True)).to_have_count(0)

                # An optimistic-lock conflict preserves all input and never silently rebases.
                current = client.get(PREFIX + '/' + accounts[0]).json['item']
                response = client.patch(PREFIX + '/' + accounts[0], headers=headers, json={'version': current['version'], 'note': 'Concurrent note'})
                assert response.status_code == 200
                detail.get_by_label('备注', exact=True).fill('Unsaved note')
                detail.get_by_role('button', name='保存修改', exact=True).click()
                expect(detail.get_by_role('alert')).to_contain_text('账号资料已被其他管理端修改，请重新读取后再保存。')
                expect(detail.get_by_label('备注', exact=True)).to_have_value('Unsaved note')
                detail.get_by_role('button', name='重新读取', exact=True).click()
                page.get_by_role('button', name='确认', exact=True).click()
                expect(detail.get_by_label('备注', exact=True)).to_have_value('Concurrent note')
                detail.get_by_role('button', name='登录与凭据', exact=True).click()
                with page.expect_download() as download:
                    detail.get_by_role('button', name='导出 Cookie', exact=True).click()
                assert 'fixture-0' in Path(download.value.path()).read_text()

                # A different login session cannot be cancelled from this account panel.
                other = {'id': 'other-session', 'state': 'waiting', 'active': True, 'message': 'Other account',
                         'account': {'account_id': accounts[1], 'instance_id': 'alpha', 'version': 1}}
                with patch.object(apps['alpha'].extensions['youtube_login'], 'status', return_value=other):
                    detail.get_by_role('button', name='重新登录', exact=True).click()
                    login = page.get_by_role('dialog', name='登录账号', exact=True)
                    expect(login).to_contain_text('该实例已有其他登录窗口')
                    expect(login.get_by_role('button', name='取消此会话')).to_have_count(0)
                    expect(login.get_by_role('button', name='正在登录…', exact=True)).to_be_disabled()
                    login.get_by_role('button', name='关闭对话框', exact=True).click()
                detail.get_by_role('button', name='关闭对话框', exact=True).click()

                page.get_by_role('button', name='导入账号', exact=True).click()
                importing = page.get_by_role('dialog', name='批量导入账号', exact=True)
                import_text = importing.get_by_label('账号资料', exact=False)
                confirm_import = importing.get_by_role('button', name='确认导入 1 个账号', exact=True)
                import_text.fill('new@example.com----import-fixture-secret')
                importing.get_by_role('button', name='预览账号', exact=True).click()
                expect(confirm_import).to_be_enabled()
                assert 'import-fixture-secret' not in importing.inner_text(), 'Import preview leaked a password'
                import_text.fill('changed@example.com----import-fixture-secret')
                expect(confirm_import).to_have_count(0)
                importing.get_by_role('button', name='预览账号', exact=True).click()
                confirm_import.click()
                expect(importing).to_have_count(0)
                expect(page.get_by_role('button', name='changed@example.com', exact=True)).to_be_visible()

                # Membership and pacing each update only the intended instance.
                for email in ('account0@example.com', 'account1@example.com'):
                    page.get_by_role('checkbox', name='选择账号 ' + email, exact=True).check()
                page.get_by_role('button', name='加入下载', exact=True).click()
                membership = page.get_by_role('dialog', name='加入下载', exact=True)
                membership.get_by_role('button', name='确认加入', exact=True).click()
                expect(membership.get_by_role('button', name='确认加入', exact=True)).to_have_count(0)
                membership.get_by_role('button', name='关闭', exact=True).click()
                page.get_by_role('button', name='请求节奏', exact=True).click()
                interval = page.get_by_label('两次任务启动最小间隔（秒）', exact=False)
                interval.fill('111')
                page.get_by_role('button', name='保存节奏', exact=True).click()
                expect(page.get_by_text('请求节奏已保存', exact=False)).to_be_visible()
                expect(interval).to_have_value('111')
                alpha = client.get('/api/config', headers={'X-Instance-ID': 'alpha'}).json['config']
                beta = client.get('/api/config', headers={'X-Instance-ID': 'beta'}).json['config']
                assert alpha['youtube_start_interval'] == 111 and len(alpha['youtube_cookie_pool']) == 2
                assert not beta['youtube_cookie_pool'] and beta['youtube_start_interval'] != 111
                page.screenshot(path=str(output / 'accounts-pool.png'), full_page=True)

                page.get_by_role('link', name='下载实例', exact=True).click()
                expect(page.get_by_role('heading', name='下载实例', exact=True)).to_be_visible()
                page.get_by_label('YouTube 全局并发上限', exact=True).fill('7')
                page.get_by_role('button', name='保存全局上限', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('全局并发上限已保存')
                card = page.locator('section.card').filter(has=page.get_by_role('heading', name='beta', exact=True))
                card.get_by_text('实例详情与名称', exact=True).click()
                card.get_by_label('显示名称', exact=True).fill('Beta renamed')
                card.get_by_role('button', name='保存名称', exact=True).click()
                expect(page.get_by_role('heading', name='Beta renamed', exact=True)).to_be_visible()
                page.screenshot(path=str(output / 'instances.png'), full_page=True)

                proxy_states['beta']['testing'] = {'running': True, 'done': 1, 'total': 2}
                page.goto(base + '/proxy?instance_id=beta')
                page.get_by_role('button', name='订阅与节点', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('1 / 2')
                expect(page.get_by_role('button', name='全部测速', exact=True)).to_be_disabled()
                proxy_states['beta']['testing'] = {'running': False}
                page.reload()
                page.get_by_role('button', name='订阅与节点', exact=True).click()
                expect(page.get_by_role('button', name='全部测速', exact=True)).to_be_enabled()
                expect(page.get_by_role('cell', name='beta-one（默认）', exact=True)).to_be_visible()
                page.get_by_role('button', name='全局代理', exact=True).click()
                expect(page.get_by_label('本地出口 IP', exact=True)).to_have_count(0)
                expect(page.get_by_role('heading', name='源站连通性', exact=True)).to_have_count(0)
                page.get_by_label('连接方式', exact=True).select_option('manual')
                page.get_by_label('手动代理地址', exact=True).fill('http://127.0.0.1:7890')
                page.get_by_role('button', name='保存全局代理', exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('连接配置已保存')
                assert client.get('/api/config', headers={'X-Instance-ID': 'alpha'}).json['config']['proxy_mode'] == 'direct'
                assert client.get('/api/config', headers={'X-Instance-ID': 'beta'}).json['config']['proxy_mode'] == 'manual'
                page.get_by_role('button', name='订阅与节点', exact=True).click()
                page.get_by_label('订阅名称',exact=True).fill('Beta subscription')
                page.get_by_label('订阅链接',exact=True).fill('https://subscription.test/private-token')
                page.get_by_role('button',name='保存 / 更新订阅',exact=True).click()
                expect(page.get_by_role('status')).to_contain_text('订阅已保存')
                expect(page.get_by_label('订阅链接',exact=True)).to_have_value('')
                assert 'private-token' not in page.content()
                nodes_card = page.locator('section.card').filter(
                    has=page.get_by_role('heading', name='订阅节点', exact=True))
                rotation_switch = nodes_card.get_by_role('switch', name='启用共享节点轮换', exact=True)
                rotation_save = nodes_card.get_by_role('button', name='保存共享轮换', exact=True)
                expect(page.get_by_label('每处理视频数', exact=True)).to_have_count(0)
                expect(nodes_card.get_by_role('columnheader', name='参与轮换')).to_have_count(0)
                rotation_switch.check()
                nodes_card.get_by_role('row').filter(has_text='beta-one').get_by_role(
                    'checkbox', name='beta-one 参与轮换', exact=True).check()
                expect(rotation_save).to_be_disabled()
                nodes_card.get_by_role('searchbox', name='搜索节点').fill('beta-two')
                nodes_card.get_by_role('row').filter(has_text='beta-two').get_by_role(
                    'checkbox', name='beta-two 参与轮换', exact=True).check()
                expect(nodes_card.get_by_text('轮换顺序：beta-one → beta-two')).to_be_visible()
                rotation_save.click()
                expect(page.get_by_role('status')).to_contain_text('共享节点轮换已保存')
                page.reload()
                page.get_by_role('button', name='订阅与节点', exact=True).click()
                expect(rotation_switch).to_be_checked()
                expect(nodes_card.get_by_role('checkbox', name='beta-one 参与轮换', exact=True)).to_be_checked()
                expect(nodes_card.get_by_role('checkbox', name='beta-two 参与轮换', exact=True)).to_be_checked()
                page.screenshot(path=str(output / 'proxy.png'), full_page=True)
                page.get_by_role('link', name='查看 YouTube 轮换规则 →', exact=True).click()
                expect(page.get_by_role('heading', name='YouTube 节点轮换', exact=True)).to_be_visible()
                page.get_by_label('每处理视频数', exact=True).fill('7')
                page.get_by_label('失败任务计入次数', exact=True).uncheck()
                page.get_by_role('button', name='保存 YouTube 轮换规则', exact=True).click()
                expect(page.get_by_text('YouTube 轮换规则已保存。', exact=True)).to_be_visible()
                assert proxy_states['beta']['rotation']['nodes'] == ['beta-one', 'beta-two']
                assert proxy_states['beta']['rotation']['every'] == 7 and not proxy_states['beta']['rotation']['count_failures']
                assert proxy_states['alpha']['rotation']['every'] == 1
                page.get_by_text('查看各进程的轮换进度', exact=True).click()
                expect(page.get_by_text('进程 1 · 已处理 0 · 计划节点 beta-one', exact=True)).to_be_visible()
                page.screenshot(path=str(output / 'youtube-rotation.png'), full_page=True)

                page.goto(base + '/deployment?instance_id=beta')
                expect(page.get_by_label('数据库地址', exact=True)).to_have_value('beta.mysql.test')
                expect(page.get_by_label('新密码', exact=True)).to_have_value('')
                assert 'mysql-fixture-secret' not in page.content() and 'redis-fixture-secret' not in page.content()
                page.get_by_label('实例显示名称', exact=True).fill('Beta deployment')
                page.get_by_role('button', name=re.compile('^保存到 ')).click()
                expect(page.get_by_text('显示名称已立即生效', exact=False)).to_be_visible()
                assert gateways['beta'].profile['instance_name'] == 'Beta deployment'
                assert gateways['alpha'].profile['instance_name'] == 'alpha'
                assert gateways['beta'].profile['mysql_password'] == 'mysql-fixture-secret'
                page.screenshot(path=str(output / 'deployment.png'), full_page=True)

                # Login failures remain visible; the form can be retried without reload loops.
                anonymous = browser.new_page(viewport={'width': 390, 'height': 844})
                anonymous.on('pageerror', lambda error: errors.append(str(error)))
                anonymous.goto(base + '/login')
                expect(anonymous.get_by_label('用户名', exact=True)).to_be_visible()
                anonymous.screenshot(path=str(output / 'login-public-390.png'), full_page=True)
                anonymous.set_viewport_size({'width': 1440, 'height': 1000})
                anonymous.screenshot(path=str(output / 'login-public.png'), full_page=True)
                anonymous.set_viewport_size({'width': 390, 'height': 844})
                anonymous.get_by_label('用户名', exact=True).fill('admin')
                anonymous.get_by_label('密码', exact=True).fill('wrong-password')
                anonymous.get_by_role('button', name='登录', exact=True).click()
                expect(anonymous.get_by_role('alert')).to_contain_text('用户名或密码不正确')
                expect(anonymous.get_by_label('用户名', exact=True)).to_have_value('admin')
                anonymous.get_by_label('密码', exact=True).fill('fixture-admin-password')
                anonymous.get_by_role('button', name='登录', exact=True).click()
                expect(anonymous.get_by_role('heading', name='任务中心', exact=True)).to_be_visible()
                anonymous.close()

                setup = browser.new_page(viewport={'width': 390, 'height': 844})
                setup.on('pageerror', lambda error: errors.append(str(error)))
                setup.goto(recovery_url + '/setup')
                expect(setup.get_by_role('heading', name='本机部署与恢复', exact=True)).to_be_visible()
                setup.get_by_label('部署设置访问码', exact=True).fill(recovery.access_code)
                setup.get_by_role('button', name='进入配置', exact=True).click()
                expect(setup.get_by_label('实例显示名称', exact=True)).to_have_value('Recovery')
                assert not setup.get_by_label('数据库地址', exact=True).count()
                assert 'recovery-secret' not in setup.content()
                setup.get_by_role('button', name='测试连接', exact=True).click()
                expect(setup.get_by_role('status')).to_contain_text('MySQL 连接成功')
                setup.screenshot(path=str(output / 'setup-390.png'), full_page=True)
                setup.close()

                for path in ('accounts','instances','proxy','deployment','login'):
                    page.goto(base+'/'+path+'?instance_id=beta')
                    page.set_viewport_size({'width':390,'height':844})
                    expect(page.get_by_role('heading',level=1)).to_be_visible()
                    page.wait_for_load_state('networkidle')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'{path}: mobile overflow'
                    page.screenshot(path=str(output/f'{path}-390.png'),full_page=True)

                global_requests = [r for r in requests if PREFIX in r.url or '/api/instances' in r.url]
                assert global_requests and all('x-instance-id' not in r.headers for r in global_requests)
                assert not errors, errors
                browser.close()
        finally:
            stop.set()
            beat.join(timeout=3)
            for server in servers:
                server.shutdown()
            for app in apps.values():
                app.extensions['task_store'].db.engine.dispose()
        print('Vue management verification passed; screenshots:', output)


if __name__ == '__main__':
    main(settings_only='--settings-only' in sys.argv[1:])
