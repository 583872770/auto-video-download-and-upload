import re
import tempfile
import unittest
from pathlib import Path

from app import create_app


class RetiredRouteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config = self.base / 'config.yaml'
        self.config.write_text('path: videos\n', encoding='utf-8')
        self.app = create_app(self.config, self.base / 'state', start_worker=False)
        self.app.testing = True
        self.client = self.app.test_client()
        page = self.client.get('/')
        token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
        self.headers = {'X-CSRF-Token': token}
        self.store = self.app.extensions['task_store']
        self.root = self.base / 'videos'
        self.root.mkdir()
        self.store.set_downloads_paused(True)

    def write(self, name, data=b'fixture'):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_retired_bulk_delete_route_preserves_delivery_file(self):
        target = self.write('huggingface/job/delivery.bin')
        response = self.client.post('/api/media/clear', headers=self.headers, json={
            'confirmation': '清空', 'directory': str(self.root.resolve()),
        })
        self.assertEqual(response.status_code, 404, response.json)
        self.assertEqual(target.read_bytes(), b'fixture')

    def test_retired_entrypoints_are_not_registered(self):
        routes = {(rule.rule, method) for rule in self.app.url_map.iter_rules()
                  for method in rule.methods - {'HEAD', 'OPTIONS'}}
        retired = {
            ('/api/media', 'GET'), ('/api/media', 'POST'), ('/api/media/assets', 'GET'),
            ('/api/media/groups', 'GET'), ('/api/media/group-files', 'GET'), ('/api/media/reindex', 'POST'),
            ('/media/videos/<path:name>', 'GET'), ('/media/covers/<path:name>', 'GET'),
            ('/api/downloads/start', 'POST'), ('/api/downloads/stop', 'POST'), ('/api/downloads/startup', 'GET'),
            ('/api/jobs/system/resume', 'POST'), ('/api/statistics/pricing', 'PUT'),
            ('/api/youtube/auth/check', 'POST'), ('/api/youtube/cookies', 'GET'),
            ('/api/youtube/cookies/<identity>/timeline', 'GET'),
        }
        self.assertFalse(routes & retired)
        from sqlalchemy import inspect
        names = set(inspect(self.store.db.engine).get_table_names())
        self.assertFalse(names & {'media_catalog', 'media_roots', 'download_archive'})
