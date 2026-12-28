"""Every console can manage every peer without borrowing local state."""
import re
import unittest
from unittest.mock import patch

from tests import test_fleet
from tests.account_cookie_fixture import (AccountCookieProfiles as CookieProfiles,
    sign_in_cookie_admin, upload_account_cookie)
from webapp.account_routes import PREFIX


class InstanceManagementTests(unittest.TestCase):
    setUp = test_fleet.FleetTests.setUp
    setup_fleet = test_fleet.FleetTests.setup_fleet
    serve = test_fleet.FleetTests.serve

    def clients(self):
        result = {}
        for identity, app in self.apps.items():
            self.serve(identity)
            client = app.test_client()
            token = re.search(r'name="csrf-token" content="([^"]+)"', client.get('/').text)[1]
            result[identity] = (client, {'X-CSRF-Token': token})
        return result

    def test_configuration_roundtrip_and_paths_from_every_entry(self):
        for source, (client, headers) in self.clients().items():
            for target in self.apps:
                with self.subTest(source=source, target=target):
                    selected = {**headers, 'X-Instance-ID': target}
                    saved = {'postprocess_limit': 3, 'disk_log_budget_mb': 72,
                             'workbench_log_lines': 101 if source == target else 303,
                             'dataset_file_concurrency': 11, 'nemo_file_concurrency': 7,
                             'links_file_concurrency': 5,
                             'nemo_request_interval_min_ms': 125 if source == target else 0,
                             'nemo_request_interval_max_ms': 825 if source == target else 0,
                             'nemo_request_interval_enabled': source == target,
                             'nemo_retry_after_enabled': source != target,
                             'download_auto_reduce': False,
                             'youtube_cookie_pool_start_interval': 7, 'download_task_limit': 4}
                    before = {name: app.extensions['fleet'].local_settings()['config'].copy()
                              for name, app in self.apps.items()}
                    response = client.put('/api/config', json=saved, headers=selected)
                    self.assertEqual(response.status_code, 200, response.json)
                    response = client.get('/api/config', headers=selected)
                    self.assertEqual(response.status_code, 200, response.json)
                    for key, value in saved.items():
                        self.assertEqual(response.json['config'][key], value)
                    self.assertEqual(response.json['database_budget']['mode'], 'auto')
                    self.assertEqual(response.json['config_path'], str(self.root / target / 'config.yaml'))
                    self.assertEqual(response.json['media_directory'], '由任务中心的文件保存配置决定')
                    self.assertNotIn('path', response.json['config'])
                    self.apps[target].extensions['task_store'].workbench_log.write(f'instance-log-{target}')
                    logs = client.get('/api/disk/logs?view=workbench', headers=selected).json
                    self.assertEqual(logs['limit'], saved['workbench_log_lines'])
                    self.assertIn(f'instance-log-{target}', logs['text'])
                    for other, app in self.apps.items():
                        if other != target:
                            self.assertEqual(app.extensions['fleet'].local_settings()['config'], before[other])
                            self.assertNotIn(f'instance-log-{other}', logs['text'])

    def test_cookie_library_timeline_export_and_delete_from_every_entry(self):
        clients = self.clients()
        for client, headers in clients.values():
            sign_in_cookie_admin(self, client, headers)
        for source, (client, headers) in clients.items():
            for target, app in self.apps.items():
                if source == target:
                    continue
                with self.subTest(source=source, target=target):
                    selected = {**headers, 'X-Instance-ID': target}
                    cookie = ('# HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\t'
                              f'fixture-{source}-{target}\n').encode()
                    profile = upload_account_cookie(self, client, headers, cookie, target)
                    library = CookieProfiles(self.root / target, app.extensions['task_store'])
                    item = next(i for i in library.items() if i['id'] == profile)
                    response = client.get(f'{PREFIX}/cookies/{target}/{profile}/timeline', headers=selected)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertIsInstance(response.json['events'], list)
                    response = client.post('/api/youtube/cookies/export', json={'id': item['id']}, headers=selected)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f'fixture-{source}-{target}'.encode(), response.data)
                    response.close()
                    response = client.post('/api/youtube/cookies/delete', json={'id': item['id']}, headers=selected)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertFalse(library.items())

    def test_disk_cleanup_and_proxy_operations_use_selected_instance(self):
        for source, (client, headers) in self.clients().items():
            for target, app in self.apps.items():
                if source == target:
                    continue
                with self.subTest(source=source, target=target):
                    selected = {**headers, 'X-Instance-ID': target}
                    with patch('webapp.disk_budget.DiskBudget.cleanup', return_value={'checked': True}) as cleanup:
                        response = client.post('/api/disk/cleanup', headers=selected)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertIs(cleanup.call_args.args[0], app.extensions['task_store'])
                    rules = {'every': 12, 'count_failures': False}
                    manager = app.extensions['clash']
                    with patch.object(manager, 'configure_rotation', wraps=manager.configure_rotation) as configure:
                        response = client.post('/api/clash/rotation', json=rules, headers=selected)
                    self.assertEqual(response.status_code, 200, response.json)
                    configure.assert_called_once_with(rules)
                    readback = client.get('/api/clash/rotation', headers=selected)
                    self.assertEqual(readback.json['every'], 12)
                    self.assertFalse(readback.json['count_failures'])

    def test_missing_or_offline_target_never_changes_entry_configuration(self):
        client, headers = self.clients()['alpha']
        from sqlalchemy import update
        from webapp.database import instances
        with self.manager.connect() as db:
            db.execute(update(instances).where(instances.c.id == 'beta').values(heartbeat=0))
        original = (self.root / 'alpha/config.yaml').read_bytes()
        for target in ('beta', 'missing'):
            for path, payload in (('/api/config', {'path': 'must-not-save'}),
                                  ('/api/youtube/cookies/delete', {'id': '0' * 32})):
                response = client.open(path, method='PUT' if path == '/api/config' else 'POST',
                                       headers={**headers, 'X-Instance-ID': target}, json=payload)
                self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual((self.root / 'alpha/config.yaml').read_bytes(), original)

    def test_shared_accounts_cannot_bypass_roles_by_switching_entry_or_target(self):
        clients = self.clients()
        admin, headers = clients['alpha']
        response = admin.post('/api/auth/setup', headers=headers, json={
            'username': 'admin', 'password': 'fixture-admin-password',
            'bootstrap_key': self.apps['alpha'].extensions['console_auth'].bootstrap_key})
        self.assertEqual(response.status_code, 201, response.json)
        headers = {'X-CSRF-Token': re.search(r'name="csrf-token" content="([^"]+)"', admin.get('/').text)[1]}
        for role in ('viewer', 'operator'):
            response = admin.post('/api/auth/users', headers=headers, json={
                'username': role, 'password': 'fixture-role-password', 'role': role})
            self.assertEqual(response.status_code, 201, response.json)
            for source, app in self.apps.items():
                client = app.test_client()
                token = re.search(r'name="csrf-token" content="([^"]+)"', client.get('/login').text)[1]
                response = client.post('/api/auth/login', headers={'X-CSRF-Token': token}, json={
                    'username': role, 'password': 'fixture-role-password'})
                self.assertEqual(response.status_code, 200, response.json)
                token = re.search(r'name="csrf-token" content="([^"]+)"', client.get('/').text)[1]
                for target in self.apps:
                    with self.subTest(source=source, target=target, role=role):
                        selected = {'X-CSRF-Token': token, 'X-Instance-ID': target}
                        self.assertEqual(client.get('/api/config', headers=selected).status_code, 200)
                        self.assertEqual(client.put('/api/config', headers=selected,
                            json={'path': 'forbidden-role-change'}).status_code, 403)
                        self.assertEqual(client.post('/api/youtube/cookies/delete', headers=selected,
                            json={'id': '0' * 32}).status_code, 403)
                        self.assertEqual(client.get('/api/instance-deployment', headers=selected).status_code, 403)

    def test_shared_account_timeline_is_not_an_instance_rpc(self):
        from webapp.console_auth import rpc_allowed
        app = self.apps['alpha']
        for identity in ('a' * 32, 'b' * 32):
            for method in ('GET', 'HEAD', 'POST', 'PUT', 'DELETE'):
                with app.test_request_context(f'{PREFIX}/cookies/alpha/{identity}/timeline', method=method):
                    self.assertFalse(rpc_allowed())

    def test_connection_check_does_not_wait_for_another_instances_downloads(self):
        from tests.test_jobs import JobTests
        from webapp.database import instances, settings
        from webapp.workbench import Workbench
        clients = self.clients()
        client, headers = clients['alpha']
        self.client, self.headers = client, headers
        job = JobTests.create(self, urls='npNnbj46_ik\n2Gu7q-KUXCk')
        with patch('webapp.fleet_routes.rpc', return_value={'ready': True}):
            for target in ('alpha', 'beta'):
                response = client.post('/api/jobs/workbench', headers={**headers, 'X-Instance-ID': target},
                    json={'action': 'start', 'job_id': job})
                self.assertEqual(response.status_code, 200, response.json)
        task = self.a.claim(self.a.owner)
        self.assertIsNotNone(task)
        Workbench(self.b).control('beta', 'pause')
        with self.manager.connect() as db:
            # The legacy global switch is running while only beta is paused.
            db.execute(settings.update().where(settings.c.key == 'downloads_paused').values(value='false'))
        selected = {**headers, 'X-Instance-ID': 'beta'}
        response = client.get('/api/clash', headers=selected)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertFalse(response.json['connection_edit_locked'], response.json)
        rotation = client.get('/api/clash/rotation', headers=selected)
        self.assertEqual(rotation.status_code, 200, rotation.json)
        self.assertFalse(rotation.json['locked'])
        self.assertEqual(self.a.get(task['id'])['status'], 'running')
        with self.manager.connect() as db:
            alpha = db.execute(instances.select().where(instances.c.id == 'alpha')).mappings().one()
        self.assertFalse(alpha['paused'])


if __name__ == '__main__':
    unittest.main()
