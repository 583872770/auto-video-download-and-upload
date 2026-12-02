"""Web boundaries, durable jobs, and a real local HTTP background download."""
import functools
import http.server
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.cookiejar import MozillaCookieJar
from unittest.mock import patch

import yaml

from app import create_app
from Utils.runtime import ROOT
from webapp.store import TaskStore
from web_worker import worker_lock


def picture():
    output = io.BytesIO()
    Image.new('RGB', (20, 12), '#8d9c7a').save(output, format='PNG')
    output.seek(0)
    return output


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / 'config.yaml'
        self.config.write_text('path: videos\ndownload_task_limit: 1\n', encoding='utf-8')
        self.app = create_app(self.config, self.root / 'state', start_worker=False)
        self.app.testing = True
        self.client = self.app.test_client()
        response = self.client.get('/')
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', response.text)[1]
        self.headers = {'X-CSRF-Token': self.token}
        self.store = self.app.extensions['task_store']

    def post_task(self, action, **extra):
        return self.client.post('/api/tasks', json={'action': action, **extra}, headers=self.headers)

    def test_page_assets_and_read_endpoints(self):
        self.assertEqual(self.client.get('/').status_code, 200)
        for url in ('/api/config', '/api/status', '/api/jobs/catalog', '/api/tasks'):
            with self.client.get(url) as response:
                self.assertEqual(response.status_code, 200, url)
        self.assertIn("script-src 'self'", self.client.get('/').headers['Content-Security-Policy'])
        self.assertEqual(self.client.get('/api/jobs/catalog').json['items'], [])

    def test_csrf_and_host_boundaries(self):
        self.assertEqual(self.client.post('/api/tasks', json={'action': 'check'}).status_code, 403)
        self.assertEqual(self.client.post('/api/tasks', json={'action': 'check'}, headers={'X-CSRF-Token': 'wrong'}).status_code, 403)
        self.assertEqual(self.client.get('/', base_url='http://untrusted.example').status_code, 400)

    def test_settings_roundtrip_and_invalid_write_is_atomic(self):
        response = self.client.put('/api/config', json={'download_task_limit': 2}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        saved = yaml.safe_load(self.config.read_text(encoding='utf-8'))
        self.assertEqual(saved['download_task_limit'], 2)
        before = self.config.read_bytes()
        for invalid in ({'download_task_limit': -1}, {'download_method': 'invalid'}, {'path': ''}, {'unknown': 1}):
            response = self.client.put('/api/config', json=invalid, headers=self.headers)
            self.assertEqual(response.status_code, 400, invalid)
            self.assertEqual(self.config.read_bytes(), before)



    def test_download_scope_hides_unrelated_history_and_counts(self):
        payload = {'config': {}, 'base': str(self.root)}
        self.store.create('legacy', payload)
        download = self.store.create('download', {**payload, 'urls': ['https://example.com/video.mp4']})
        self.store.create('check', payload)
        response = self.client.get('/api/tasks?scope=download').json
        self.assertEqual({task['action'] for task in response['items']}, {'download', 'check'})
        self.assertEqual(response['counts']['total'], 2)
        self.assertEqual(self.client.get('/api/tasks').json['counts']['total'], 3)
        self.assertIn(download['id'], {task['id'] for task in response['items']})


    def test_saved_account_state_does_not_expose_credentials(self):
        response = self.client.get('/api/status')
        self.assertNotIn('accounts', response.json)

    def upload_cookie(self, content, filename='cookies.txt', headers=None):
        response = self.client.post('/api/youtube/cookie', data={'cookie': (io.BytesIO(content), filename)},
                                    headers=self.headers if headers is None else headers)
        response.request.environ['wsgi.input'].close()
        return response

    def test_independent_cookie_upload_is_retired_without_exposing_values(self):
        content=b'# HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tDO_NOT_EXPOSE\n'
        before=self.config.read_bytes()
        response=self.upload_cookie(content)
        self.assertEqual(response.status_code,404,response.json)
        self.assertNotIn('DO_NOT_EXPOSE',response.text)
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse((self.root/'Cookies/youtube.txt').exists())

    def test_independent_upload_still_requires_csrf(self):
        content=b'# HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture\n'
        self.assertEqual(self.upload_cookie(content,headers={}).status_code,403)

    def test_persistence_recovery_and_utf8_log_cursor(self):
        task = self.store.create('check', {'base': str(self.root), 'config': {}})
        self.store.claim()
        self.assertEqual(TaskStore(self.root / 'state').get(task['id'])['status'], 'running')
        self.store.recover(expired_only=False)
        self.assertEqual(self.store.get(task['id'])['status'], 'interrupted')
        self.store.log_path(task['id']).write_bytes(('中文日志\n' * 20000).encode('utf-8'))
        cursor, output = 0, ''
        while True:
            chunk = self.store.logs(task['id'], cursor, size=101)
            if not chunk['text']:
                break
            self.assertGreater(chunk['offset'], cursor)
            cursor = chunk['offset']
            output += chunk['text']
        self.assertEqual(output, '中文日志\n' * 20000)

    def test_worker_lock_excludes_second_process(self):
        lock = self.root / 'exclusive.lock'
        with worker_lock(lock) as held:
            self.assertTrue(held)
            code = 'from pathlib import Path\nfrom web_worker import worker_lock\nimport sys\nwith worker_lock(Path(sys.argv[1])) as acquired:\n print(acquired)'
            result = subprocess.run([sys.executable, '-c', code, str(lock)], cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), 'False')



if __name__ == '__main__':
    unittest.main()
