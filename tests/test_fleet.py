"""Multiple isolated instances share one queue, never machine-local configuration."""
from concurrent.futures import ThreadPoolExecutor
import http.server
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sqlalchemy import select
from werkzeug.serving import make_server

from app import create_app
from webapp.database import instances, settings, tasks
from webapp.store import TaskStore


class FleetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.url = 'sqlite:///' + (self.root / 'shared.sqlite3').as_posix()
        self.setup_fleet()

    def setup_fleet(self):
        self.apps = {}
        for identity, role, count in [('manager', 'hybrid', 1), ('alpha', 'hybrid', 2), ('beta', 'hybrid', 3)]:
            base = self.root / identity
            base.mkdir()
            config = base / 'config.yaml'
            config.write_text(f'path: videos-{identity}\nproxy_mode: direct\ndownload_task_limit: {count}\n'
                              'min_free_gb: 0\nyoutube_start_interval: 90\nyoutube_cookie_pool: [' + ', '.join(repr(format(i+1, '032x')) for i in range(count)) + ']\n', encoding='utf-8')
            app = create_app(config, base / 'state', start_worker=False, role=role,
                             instance_id=identity, instance_name=identity, database_url=self.url)
            app.testing = True
            self.apps[identity] = app
        self.manager = self.apps['manager'].extensions['task_store']
        self.a = self.apps['alpha'].extensions['task_store']
        self.b = self.apps['beta'].extensions['task_store']
        self.client = self.apps['manager'].test_client()
        token = re.search(r'name="csrf-token" content="([^"]+)"', self.client.get('/').text)[1]
        self.headers = {'X-CSRF-Token': token}
        self.a.fleet.control('alpha', {'action': 'resume'})
        self.b.fleet.control('beta', {'action': 'resume'})

    def queue(self, count=10):
        return [self.manager.create('download', {'base': 'Z:/manager-only',
            'urls': ['https://youtu.be/' + f'{number:011d}']}) for number in range(count)]

    def activate(self, limit=32):
        with self.manager.connect() as db:
            db.execute(settings.update().where(settings.c.key == 'fleet_budget').values(value=str(limit)))
            self.manager.fleet.activate(db)
        self.manager.set_downloads_paused(False)

    def serve(self, identity):
        app = self.apps[identity]
        server = make_server('127.0.0.1', 0, app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def cleanup():
            server.shutdown()
            thread.join(timeout=3)
        self.addCleanup(cleanup)
        fleet = app.extensions['fleet']
        address = f'http://127.0.0.1:{server.server_port}'
        fleet.url = address
        with fleet.store.connect() as db:
            db.execute(instances.update().where(instances.c.id == identity).values(url=address))
        return address

    def test_global_and_instance_caps_are_atomic(self):
        self.queue()
        self.activate(limit=4)
        with ThreadPoolExecutor(8) as pool:
            found = list(pool.map(lambda store: store.claim(store.owner), [self.a, self.b] * 4))
        claimed = [item for item in found if item]
        self.assertEqual(len(claimed), 4)
        self.assertEqual(len({item['id'] for item in claimed}), 4)
        self.assertLessEqual(sum(item['instance_id'] == 'alpha' for item in claimed), 2)
        self.assertLessEqual(sum(item['instance_id'] == 'beta' for item in claimed), 3)
        self.assertIsNone(self.manager.claim())
        # A full cluster must not repeatedly launch subprocesses just to reject claims.
        self.assertNotIn('download', self.a.runnable_counts())
        self.assertNotIn('download', self.b.runnable_counts())


    def test_machine_paths_and_strategy_versions_are_isolated(self):
        self.queue(3)
        version = self.manager.fleet.policy()['version']
        self.activate()
        first = self.a.claim(self.a.owner)
        self.assertEqual(first['payload']['base'], str(self.root / 'alpha'))
        self.assertEqual(first['payload']['config']['path'], 'videos-alpha')
        self.assertEqual(first['policy_version'], version)
        self.b.fleet.save_policy({'fragment_concurrency': 8})
        second = self.b.claim(self.b.owner)
        self.assertEqual(second['payload']['config']['path'], 'videos-beta')
        self.assertEqual(second['payload']['config']['fragment_concurrency'], 8)
        self.assertEqual(second['policy_version'], version + 1)
        third = self.b.claim(self.b.owner)
        self.assertEqual(third['payload']['config']['fragment_concurrency'], 8)
        self.assertEqual(self.a.get(first['id'], private=True)['payload']['config']['youtube_start_interval'], 90)

    def test_worker_registration_does_not_overwrite_policy_or_other_limits(self):
        self.a.fleet.control('alpha', {'download_task_limit': 1})
        self.assertEqual(self.a.runtime()['download_task_limit'], 1)
        self.assertEqual(self.b.runtime()['download_task_limit'], 3)
        self.assertEqual(self.manager.fleet.local_settings()['config']['youtube_start_interval'], 90)
        self.a.fleet.save_local({'path': 'other-local', 'download_task_limit': 16}, self.root / 'alpha', self.root / 'alpha/clash')
        self.assertEqual(self.a.runtime()['download_task_limit'], 1)
        self.assertEqual(self.manager.fleet.local_settings()['config']['youtube_start_interval'], 90)

    def test_drain_blocks_only_selected_instance(self):
        self.queue()
        self.activate()
        first = self.a.claim(self.a.owner)
        self.manager.fleet.control('alpha', {'action': 'drain'})
        self.assertIsNone(self.a.claim(self.a.owner))
        self.assertIsNotNone(self.b.claim(self.b.owner))
        self.assertTrue(self.a.finish(first['id'], result={}, worker_id=self.a.owner))
        self.assertFalse(self.manager.downloads_paused())

    def test_expired_attempt_cannot_report_or_bill_after_takeover(self):
        jobs = self.queue(1)
        self.activate()
        old = self.a.claim(self.a.owner)
        with self.manager.connect() as db:
            db.execute(tasks.update().where(tasks.c.id == old['id']).values(lease_until=time.time() - 1))
        self.assertFalse(self.a.update_progress(old['id'], {'stage': 'downloading'}, self.a.owner))
        self.assertFalse(self.a.heartbeat(old['id'], self.a.owner))
        from webapp.downloads import DownloadLeaseLost
        fixture = self.root / 'fenced.mp4'
        fixture.write_bytes(b'complete')
        with self.assertRaises(DownloadLeaseLost):
            self.a.statistics.record_file(old['id'], fixture)
        self.manager.recover(expired_only=True)
        with self.manager.connect() as db:
            db.execute(tasks.update().where(tasks.c.id == old['id']).values(available_at=0))
        new = self.b.claim(self.b.owner)
        self.assertEqual(new['id'], jobs[0]['id'])
        self.assertTrue(new['payload']['_execution_settings'])
        self.assertEqual(new['worker_id'], self.b.owner)
        self.assertFalse(self.a.finish(old['id'], result={}, worker_id=self.a.owner))
        self.assertFalse(self.a.heartbeat(old['id'], self.a.owner))
        self.assertTrue(self.b.finish(new['id'], result={}, worker_id=self.b.owner))

    def test_billing_is_idempotent_across_hosts_and_same_path_names_do_not_collide(self):
        self.queue(2)
        self.activate()
        first = self.a.claim(self.a.owner)
        path = self.root / 'video.mp4'
        path.write_bytes(b'first')
        self.assertTrue(self.a.statistics.record_file(first['id'], path))
        self.assertFalse(self.a.statistics.record_file(first['id'], path))
        second = self.b.claim(self.b.owner)
        self.assertTrue(self.b.statistics.record_file(second['id'], path))
        self.assertEqual(self.manager.statistics.dashboard()['file_count'], 2)

    def test_agent_authentication_and_private_fields(self):
        app = self.apps['alpha']
        self.assertEqual(app.test_client().get('/api/config').status_code, 200)  # Former workers also have a local console.
        self.assertEqual(app.test_client().get('/health').status_code, 200)
        self.assertEqual(app.test_client().get('/api/config', headers={'Authorization': 'Bearer wrong'}).status_code, 403)
        response = self.client.get('/api/instances')
        self.assertEqual(response.status_code, 200)
        for row in response.json['items']:
            self.assertNotIn('token', row)
            self.assertNotIn('config', row)

    def test_manager_settings_target_only_one_worker(self):
        self.serve('alpha')
        result = self.client.put('/api/config', json={'download_task_limit': 3, },
                                 headers={**self.headers, 'X-Instance-ID': 'alpha'})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.a.fleet.local_settings()['config']['download_task_limit'], 3)
        self.assertEqual(self.b.fleet.local_settings()['config']['download_task_limit'], 3)

    def test_download_node_auth_failure_does_not_expire_management_login(self):
        manager = self.apps['manager']
        response = self.client.post('/api/auth/setup', headers=self.headers, json={
            'username':'admin', 'password':'fixture-manager-password',
            'bootstrap_key':manager.extensions['console_auth'].bootstrap_key})
        self.assertEqual(response.status_code, 201, response.json)
        # Simulate a worker URL incorrectly pointing back to the manager's login-protected API.
        address = self.serve('manager')
        with self.manager.connect() as db:
            db.execute(instances.update().where(instances.c.id == 'alpha').values(url=address))
        response = self.client.get('/api/config', headers={'X-Instance-ID':'alpha'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('拒绝了实例认证', response.json['error'])
        self.assertNotIn('请先登录管理账户', response.json['error'])
        response = self.client.get('/api/status', headers={'X-Instance-ID':'alpha'})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json['error_type'], 'instance_auth')
        self.assertEqual(response.json['instance_id'], 'alpha')
        self.assertEqual(self.client.get('/api/auth/status').json['user']['username'], 'admin')
        self.assertEqual(self.client.get('/api/jobs').status_code, 200)
        # Correctly addressed workers continue to use the node credential, not browser cookies.
        self.serve('alpha')
        self.assertEqual(self.client.get('/api/config', headers={'X-Instance-ID':'alpha'}).status_code, 200)
        self.assertEqual(self.client.get('/api/status', headers={'X-Instance-ID':'alpha'}).status_code, 200)

    def test_another_machine_loopback_address_is_reported_before_sending_node_credential(self):
        with self.manager.connect() as db:
            db.execute(instances.update().where(instances.c.id == 'alpha').values(
                url='http://127.0.0.1:5000', host='another-machine'))
        with patch('requests.Session.request', side_effect=AssertionError('must not send credential')):
            response = self.client.get('/api/config', headers={'X-Instance-ID':'alpha'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('本机回环地址', response.json['error'])
        self.assertIn('/setup', response.json['error'])

    def test_removed_cookie_upload_is_rejected_on_selected_worker(self):
        self.serve('beta')
        cookie = b'# HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture-only-secret\n'
        with patch('webapp.fleet_routes.requests.Session') as transport:
            response = self.client.post('/api/youtube/cookie', data={'cookie': (BytesIO(cookie), 'cookies.txt')},
                                        headers={**self.headers, 'X-Instance-ID': 'beta'})
            transport.assert_not_called()
        self.assertEqual(response.status_code, 404, response.text)
        self.assertFalse((self.root / 'beta/Cookies/youtube.txt').exists())
        self.assertFalse((self.root / 'alpha/Cookies/youtube.txt').exists())
        self.assertFalse((self.root / 'manager/Cookies/youtube.txt').exists())
        self.assertFalse(self.b.fleet.local_settings()['config'].get('youtube_cookie'))

    def test_source_probe_runs_on_selected_worker(self):
        self.serve('beta')
        with patch('webapp.clash_routes.probe_instance', return_value={'ok': True}) as probe:
            response = self.client.post('/api/network/test', json={'source': 'huggingface'},
                headers={**self.headers, 'X-Instance-ID': 'beta'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(probe.call_args.args[1].directory, self.b.directory / 'clash')
        self.assertTrue(response.json['ok'])

    def test_import_affinity_and_legacy_claims_are_blocked(self):
        job = self.manager.create('import', {'base': str(self.root / 'manager'), 'import_id': 'fixture'})
        self.assertIsNone(self.a.claim(actions=('import',)))
        self.assertEqual(self.manager.claim(actions=('import',))['id'], job['id'])
        standalone = TaskStore(self.root / 'legacy', self.url)
        self.queue(1)
        self.activate()
        self.assertIsNone(standalone.claim())

    def test_node_stop_and_status_do_not_affect_another_node(self):
        self.queue(3)
        self.activate()
        first, second = self.a.claim(self.a.owner), self.b.claim(self.b.owner)
        self.a.worker_status(self.a.owner, '0', 'paused', first['id'], 'alpha disk')
        self.b.worker_status(self.b.owner, '0', 'running', second['id'])
        self.assertEqual(len(self.manager.workers()), 0)  # Worker status is local to each unified instance.
        self.assertEqual(len(self.a.workers()), 1)
        self.manager.fleet.control('alpha', {'action': 'stop'})
        killed = []
        self.assertEqual(self.a.stop_running_downloads(lambda owner: killed.append(owner) or True), 1)
        self.assertEqual(killed, [self.a.owner])
        self.assertEqual(self.b.get(second['id'])['status'], 'running')
        self.assertEqual(self.a.get(first['id'])['status'], 'queued')
        self.assertIsNone(self.a.claim())

    def test_boot_identity_fences_old_executors_and_errors_survive_heartbeat(self):
        from webapp.fleet import Fleet
        with self.assertRaisesRegex(ValueError, '实例 ID 已在线'):
            duplicate = Fleet(self.b, 'hybrid', identity='alpha')
            duplicate.initialize({}, self.root, self.root / 'clash')
        self.b.fleet = self.apps['beta'].extensions['fleet']
        self.a.fleet.beat('fixture cookie error')
        self.a.fleet.beat()
        self.assertEqual(self.a.fleet.row()['error'], 'fixture cookie error')
        self.a.fleet.control('alpha', {'action': 'resume'})
        self.assertEqual(self.a.fleet.row()['error'], '')
        self.queue(1)
        self.activate()
        job = self.a.claim(self.a.owner)
        with self.manager.connect() as db:
            db.execute(instances.update().where(instances.c.id == 'alpha').values(boot_id='replacement'))
        self.assertFalse(self.a.heartbeat(job['id'], self.a.owner))
        self.assertFalse(self.a.update_progress(job['id'], {}, self.a.owner))
        self.assertFalse(self.a.finish(job['id'], result={}, worker_id=self.a.owner))

    def test_container_pid_reuse_waits_for_heartbeat_expiry_before_registration(self):
        from webapp.fleet import Fleet, InstanceIdentityConflict, ONLINE_SECONDS
        old = self.a.fleet.row()
        replacement = Fleet(self.b, 'hybrid', identity='alpha')
        with patch('psutil.pid_exists', return_value=True), \
                patch.object(replacement, 'clock', return_value=old['heartbeat'] + 2):
            with self.assertRaises(InstanceIdentityConflict) as raised:
                replacement.initialize({}, self.root, self.root / 'clash')
        self.assertEqual(raised.exception.identity, 'alpha')
        self.assertEqual(raised.exception.host, old['host'])
        self.assertEqual(raised.exception.retry_after, ONLINE_SECONDS - 2)
        self.assertEqual(self.a.fleet.row()['boot_id'], old['boot_id'])
        # If the old container is actually alive, its renewed heartbeat prevents takeover.
        renewed = old['heartbeat'] + ONLINE_SECONDS - 1
        with self.a.connect() as db:
            db.execute(instances.update().where(instances.c.id == 'alpha').values(heartbeat=renewed))
        with patch('psutil.pid_exists', return_value=True), \
                patch.object(replacement, 'clock', return_value=old['heartbeat'] + ONLINE_SECONDS + 1):
            with self.assertRaises(InstanceIdentityConflict):
                replacement.initialize({}, self.root, self.root / 'clash')
        self.assertEqual(self.a.fleet.row()['boot_id'], old['boot_id'])
        with patch('psutil.pid_exists', return_value=True), \
                patch.object(replacement, 'clock', return_value=renewed + ONLINE_SECONDS + 1):
            replacement.initialize({}, self.root, self.root / 'clash')
        self.assertEqual(replacement.row()['boot_id'], replacement.boot_id)
        self.assertFalse(self.a.fleet.beat())  # The old process cannot reclaim the new boot.



if __name__ == '__main__':
    unittest.main()
