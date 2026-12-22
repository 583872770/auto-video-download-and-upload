"""Private subscription boundaries and real Mihomo routing with local fixtures."""
import http.server
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

import yaml
import requests

from app import create_app
from webapp.downloader import build_ydl_options
from webapp.clash import ClashError, ClashManager, GROUP, ROOT, parse_subscription
from webapp.network_proxy import probe_instance


class ClashTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / 'config.yaml'
        self.config.write_text('path: videos\n', encoding='utf-8')
        self.app = create_app(self.config, self.root / 'state', start_worker=False)
        self.app.testing = True
        self.client = self.app.test_client()
        page = self.client.get('/')
        token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
        self.headers = {'X-CSRF-Token': token}
        self.manager = self.app.extensions['clash']

    def post(self, path, data=None):
        return self.client.post(path, json=data or {}, headers=self.headers)

    def test_subscription_credentials_are_not_in_read_apis_or_download_snapshots(self):
        self.manager.config['subscription_url'] = 'https://example.test/subscribe?token=PRIVATE_SUBSCRIPTION'
        self.manager.save()
        self.manager.config['secret'] = 'PRIVATE_CONTROLLER'
        for url in ('/api/clash', '/api/config', '/api/status', '/'):
            response = self.client.get(url)
            self.assertNotIn('PRIVATE_SUBSCRIPTION', response.text)
            self.assertNotIn('PRIVATE_CONTROLLER', response.text)
        self.assertEqual(self.post('/api/clash/select', {'name': 'missing'}).status_code, 502)
        self.config.write_text('path: videos\nproxy_mode: clash\n', encoding='utf-8')
        snapshot = {'directory': str(self.manager.directory), 'node': 'Test Node', 'proxy': self.manager.proxy_url}
        with patch.object(self.manager, 'snapshot', return_value=snapshot):
            task = self.post('/api/jobs', {'name': 'Fixture', 'customer': 'Proxy', 'urls': 'npNnbj46_ik'})
        self.assertEqual(task.status_code, 201)
        saved = self.app.extensions['task_store'].page(actions=('download',))['items'][0]
        self.assertNotIn('PRIVATE_SUBSCRIPTION', json.dumps(saved))
        self.assertNotIn('PRIVATE_SUBSCRIPTION', json.dumps(saved))
        self.assertNotIn('PRIVATE_CONTROLLER', json.dumps(saved))

    def test_queued_download_locks_subscription_node_and_connection_changes(self):
        self.app.extensions['task_store'].create('download', {'urls':['https://youtu.be/npNnbj46_ik']})
        for path, data in (('/api/clash/subscription', {'url': 'https://example.test/sub'}),
                           ('/api/clash/select', {'name': 'other'}), ('/api/clash/stop', {})):
            self.assertEqual(self.post(path, data).status_code, 409)
        response = self.client.put('/api/config', json={'proxy_mode': 'direct'}, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.client.get('/api/clash').json['locked'])
        self.assertEqual(self.client.post('/api/clash/start').status_code, 403)

    def test_unresolved_managed_proxy_cannot_silently_download_direct(self):
        with self.assertRaisesRegex(ValueError, 'Web'):
            build_ydl_options({'proxy_mode': 'clash'}, self.root)
        self.assertEqual(build_ydl_options({'proxy_mode': 'direct', 'proxy': 'http://unused'}, self.root)['proxy'], '')
        self.assertEqual(build_ydl_options({'proxy_mode': 'clash', '_resolved_clash_proxy': self.manager.proxy_url}, self.root)['proxy'], self.manager.proxy_url)

    def test_dataset_requests_use_instance_proxy_or_explicit_direct_connection(self):
        from webapp.network_proxy import fetch_source, use_proxy

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(self.path.encode())

            def log_message(self, *_args):
                pass

        with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as fixture:
            thread = threading.Thread(target=fixture.serve_forever, daemon=True)
            thread.start()
            address = f'http://127.0.0.1:{fixture.server_port}'
            target = 'http://dataset.invalid/resource'
            try:
                with patch.dict(os.environ, HTTP_PROXY='http://127.0.0.1:1', NO_PROXY='*'):
                    with use_proxy({'proxy_mode': 'manual', 'proxy': address}):
                        self.assertEqual(fetch_source(requests.get, target, timeout=3).text, target)
                    with patch.object(self.manager, 'snapshot', return_value={'proxy': address}):
                        with use_proxy({'proxy_mode': 'clash'}, self.manager):
                            self.assertEqual(fetch_source(requests.get, target, timeout=3).text, target)
                with patch.dict(os.environ, HTTP_PROXY='http://127.0.0.1:1', NO_PROXY=''):
                    with use_proxy({'proxy_mode': 'direct', 'proxy': address}):
                        self.assertEqual(fetch_source(requests.get, address + '/resource', timeout=3).text, '/resource')
            finally:
                fixture.shutdown()

    def test_status_serializes_latency_number_and_measurement_time_separately(self):
        names = ('measured', 'timeout', 'untested')
        checked_at = '2026-12-13T12:00:00+00:00'
        self.manager.delays = {'measured': {'ms': 19, 'checked_at': checked_at},
                               'timeout': {'ms': None, 'checked_at': checked_at}}
        with patch.object(self.manager, 'nodes', return_value=[dict(name=name, type='http') for name in names]):
            rows = self.client.get('/api/clash').json['nodes']
        self.assertEqual([(row['delay'], row['delay_checked_at']) for row in rows],
                         [(19, checked_at), (None, checked_at), (None, None)])

    def test_instance_probe_accepts_only_registered_sources_and_requires_csrf(self):
        path = '/api/network/test'
        self.assertEqual(self.client.post(path, json={'source': 'youtube'}).status_code, 403)
        self.assertEqual(self.post(path, {'source': 'http://127.0.0.1'}).status_code, 400)
        sources = self.client.get('/api/clash').json['probe_sources']
        self.assertEqual({source['id'] for source in sources}, {'youtube', 'huggingface', 'nemo'})
        for source in sources:
            with self.subTest(source=source['id']), patch('webapp.clash_routes.probe_instance', return_value={'ok': True}) as probe:
                self.assertTrue(self.post(path, {'source': source['id']}).json['ok'])
                self.assertTrue(probe.call_args.args[2].startswith('https://'))

    def test_probe_reports_upstream_status_and_hides_transport_error_details(self):
        for mode in ('direct', 'manual', 'clash'):
            config = {'proxy_mode': mode, 'proxy': 'http://manual.test:8080'}
            url = 'https://source.test/'
            with self.subTest(mode=mode), patch.object(self.manager, 'snapshot', return_value={
                    'proxy': self.manager.proxy_url, 'node': 'Fixture'}), patch('webapp.network_proxy.requests.Session') as factory:
                session = factory.return_value
                session.__enter__.return_value = session
                response = session.get.return_value.__enter__.return_value
                expected = {'direct': '', 'manual': config['proxy'], 'clash': self.manager.proxy_url}[mode]
                for code in (204, 403, 429, 503):
                    response.status_code = code
                    result = probe_instance(config, self.manager, url)
                    self.assertEqual((result['ok'], result['status']), (code == 204, code))
                self.assertEqual(session.proxies, {'http': expected, 'https': expected} if expected else {})
                self.assertFalse(session.trust_env)
                self.assertEqual(session.get.call_args.args, (url,))
                for error, text in ((requests.exceptions.Timeout, '超时'), (requests.exceptions.SSLError, '证书'),
                                    (requests.exceptions.ProxyError, '连接源站失败')):
                    session.get.side_effect = error('private-credentials')
                    result = probe_instance(config, self.manager, url)
                    self.assertFalse(result['ok'])
                    self.assertIn(text, result['message'])
                    self.assertNotIn('private-credentials', json.dumps(result))

    def test_subscription_parser_rejects_duplicates_and_runtime_ignores_remote_settings(self):
        node = {'name': 'node', 'type': 'http', 'server': '127.0.0.1', 'port': 1234}
        data = yaml.safe_dump({'proxies': [node], 'mixed-port': 1, 'allow-lan': True,
                               'external-controller': '0.0.0.0:1', 'rules': ['MATCH,DIRECT']}).encode()
        nodes = parse_subscription(data)
        runtime = self.manager.runtime(nodes)
        self.assertFalse(runtime['allow-lan'])
        self.assertTrue(runtime['external-controller'].startswith('127.0.0.1:'))
        self.assertEqual(runtime['rules'], ['MATCH,' + GROUP])
        for content in (b'not-a-clash-subscription', b'proxies: []',
                        yaml.safe_dump({'proxies': [node, node]}).encode()):
            with self.assertRaises(ClashError):
                parse_subscription(content)

    @unittest.skipUnless((ROOT / '.tools/mihomo/mihomo.exe').is_file(), 'Project Mihomo binary not installed')
    @patch('webapp.clash.validate_subscription_url')  # Trusted loopback HTTP fixture only.
    def test_real_core_import_select_delay_route_restart_and_rollback(self, validate_url):
        fixture = {'content': b'', 'proxy_requests': 0}
        video_bytes = b'local video transport through Mihomo\n' * 100

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                with socket.create_connection(('127.0.0.1', self.server.server_port)) as upstream:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.flush()
                    while True:
                        ready, _, _ = select.select([self.connection, upstream], [], [], 5)
                        if not ready:
                            return
                        for stream in ready:
                            data = stream.recv(65536)
                            if not data:
                                return
                            (upstream if stream is self.connection else self.connection).sendall(data)

            def do_GET(self):
                if self.path.startswith('/subscribe'):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(fixture['content'])
                elif self.path.endswith('/another.mp4'):
                    # A permanent fixture failure tests node selection without
                    # depending on how an empty HTTP 204 body is classified.
                    self.send_error(404)
                else:
                    fixture['proxy_requests'] += 1
                    self.send_response(200 if self.path.endswith('/download.mp4') else 204)
                    self.send_header('X-Local-Proxy-Fixture', 'yes')
                    if self.path.endswith('/download.mp4'):
                        self.send_header('Content-Type', 'video/mp4')
                        self.send_header('Content-Length', str(len(video_bytes)))
                    self.end_headers()
                    if self.path.endswith('/download.mp4'):
                        self.wfile.write(video_bytes)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.manager.stop)
        fixture['content'] = yaml.safe_dump({'proxies': [
            {'name': name, 'type': 'http', 'server': '127.0.0.1', 'port': server.server_port}
            for name in ('节点 / A', '节点 B')]}).encode('utf-8')
        url = f'http://127.0.0.1:{server.server_port}/subscribe?token=PRIVATE_TOKEN'
        result = self.post('/api/clash/subscription', {'url': url})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json['running'])
        self.assertNotIn('PRIVATE_TOKEN', result.text)
        self.assertEqual(yaml.safe_load(self.config.read_text())['proxy_mode'], 'clash')
        selected = self.post('/api/clash/select', {'name': '节点 B'})
        self.assertEqual(selected.json['selected'], '节点 B')
        opener = build_opener(ProxyHandler({'http': self.manager.proxy_url}))
        with opener.open('http://192.0.2.1/probe', timeout=5) as response:
            self.assertEqual(response.status, 204)
            self.assertEqual(response.headers['X-Local-Proxy-Fixture'], 'yes')
        with patch('webapp.clash.TEST_URL', f'http://127.0.0.1:{server.server_port}/probe'):
            response = self.post('/api/clash/delay')
            self.assertEqual(response.status_code, 202)
            deadline = time.monotonic() + 12
            while self.manager.testing['running'] and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertFalse(self.manager.testing['running'])
        self.assertEqual(self.manager.testing['done'], 2)
        self.assertTrue(all(delay['ms'] is not None for delay in self.manager.delays.values()))
        self.assertEqual(self.manager.snapshot()['node'], '节点 B')
        with self.assertRaises(ClashError):
            self.manager.snapshot(expected='节点 / A')
        with opener.open('http://192.0.2.1/download.mp4', timeout=5) as response:
            self.assertEqual(response.read(), video_bytes)
        self.assertEqual(self.manager.nemo_snapshot()['proxy'], self.manager.proxy_url)
        self.manager.configure_rotation({'enabled': True, 'nodes': ['节点 / A', '节点 B'],
                                         'every': 2, 'count_failures': True})
        video_manager = self.manager.for_worker(0)
        video_snapshot = video_manager.snapshot()
        before_nemo = self.manager.nemo_snapshot()
        self.assertNotEqual(before_nemo['proxy'], self.manager.proxy_url)
        self.assertNotEqual(before_nemo['proxy'], video_snapshot['proxy'])
        previous_node, next_node = self.manager.rotate_nemo_after_limit()
        self.assertEqual(previous_node, before_nemo['node'])
        self.assertNotEqual(previous_node, next_node)
        self.assertEqual(self.manager.nemo_snapshot()['node'], next_node)
        self.assertEqual(self.manager.snapshot()['node'], '节点 B')
        self.assertEqual(video_manager.snapshot()['node'], video_snapshot['node'])
        self.manager.configure_rotation({'enabled': False, 'nodes': ['节点 / A', '节点 B'],
                                         'every': 2, 'count_failures': True})
        store = self.app.extensions['task_store']
        before = (self.manager.directory / 'nodes.yaml').read_bytes()
        fixture['content'] = yaml.safe_dump({'proxies': [
            {'name': 'New Node', 'type': 'http', 'server': '127.0.0.1', 'port': server.server_port}]}).encode()
        real_api = self.manager.api

        def fail_select(path, method='GET', data=None, **kwargs):
            if path == '/proxies/' + GROUP and method == 'PUT' and data == {'name': 'New Node'}:
                raise ClashError('模拟新配置选择失败')
            return real_api(path, method, data, **kwargs)

        with patch.object(self.manager, 'api', side_effect=fail_select):
            failed = self.post('/api/clash/subscription')
        self.assertEqual(failed.status_code, 502)
        self.assertEqual((self.manager.directory / 'nodes.yaml').read_bytes(), before)
        self.assertEqual(self.manager.snapshot()['node'], '节点 B')
        fixture['content'] = b'invalid-subscription PRIVATE_TOKEN'
        failed = self.post('/api/clash/subscription')
        self.assertEqual(failed.status_code, 502)
        self.assertNotIn('PRIVATE_TOKEN', failed.text)
        self.assertEqual((self.manager.directory / 'nodes.yaml').read_bytes(), before)
        self.assertTrue(self.manager.running())
        # Update a paused queue after its selected node is removed from the subscription.
        previous_subscription = self.manager.config['subscription_id']
        store.set_downloads_paused(True)
        fixture['content'] = yaml.safe_dump({'proxies': [
            {'name': 'New Node', 'type': 'http', 'server': '127.0.0.1', 'port': server.server_port}]}).encode()
        updated = self.post('/api/clash/subscription')
        self.assertEqual(updated.status_code, 200, updated.json)
        self.assertNotEqual(self.manager.config['subscription_id'], previous_subscription)
        self.assertEqual(self.manager.snapshot()['node'], 'New Node')
        restored = ClashManager(self.manager.directory)
        self.assertEqual(restored.status()['selected'], 'New Node')
        restored.stop()
        self.assertFalse(restored.running())
        restored.start()
        self.assertEqual(restored.status()['selected'], 'New Node')
        restored.stop()


if __name__ == '__main__':
    unittest.main()
