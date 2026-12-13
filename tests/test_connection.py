"""Saved instance connection updates take effect when queued work is claimed."""
from copy import deepcopy
from io import BytesIO
import unittest
from unittest.mock import patch

from sqlalchemy import select

from tests import test_scale
from tests.test_mysql import StandaloneMySQLFixture
from webapp.database import snapshots, tasks
from webapp.store import TaskStore
from web_worker import execute


class ConnectionContract:
    def old_task(self):
        payload = {'config': {'path': 'videos', 'proxy_mode': 'direct'},
                   'base': str(self.root), 'urls': ['https://www.youtube.com/watch?v=npNnbj46_ik']}
        return self.store.create('download', payload), payload

    def use_clash(self):
        response = self.client.put('/api/config', json={'proxy_mode': 'clash'}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        return {'directory': str(self.app.extensions['clash'].directory), 'node': 'fixture-node',
                'proxy': 'http://127.0.0.1:17890'}

    def test_saving_requires_csrf_a_drained_queue_and_idle_login(self):
        data = {'proxy_mode': 'clash'}
        self.assertEqual(self.client.put('/api/config', json=data).status_code, 403)
        self.old_task()
        self.assertTrue(self.client.get('/api/clash').json['connection_edit_locked'])
        self.store.claim('owner')
        self.store.set_downloads_paused(True)
        self.assertEqual(self.client.put('/api/config', json=data, headers=self.headers).status_code, 409)
        self.store.stop_running_downloads(lambda owner: True)
        with patch.object(self.app.extensions['youtube_login'], 'status', return_value={'active': True}):
            self.assertTrue(self.client.get('/api/clash').json['connection_edit_locked'])
            self.assertEqual(self.client.put('/api/config', json=data, headers=self.headers).status_code, 409)
        self.assertFalse(self.client.get('/api/clash').json['connection_edit_locked'])
        self.use_clash()

    def test_saves_without_task_or_snapshot_writes_and_survives_restart(self):
        task, old = self.old_task()
        before = deepcopy(old)
        self.store.set_downloads_paused(True)
        with self.store.connect() as db:
            saved_tasks = list(db.execute(select(tasks)).all())
            saved_snapshots = list(db.execute(select(snapshots)).all())
        clash = self.use_clash()
        with self.store.connect() as db:
            self.assertEqual(list(db.execute(select(tasks)).all()), saved_tasks)
            self.assertEqual(list(db.execute(select(snapshots)).all()), saved_snapshots)
        reopened = TaskStore(self.store.directory)
        effective = reopened.effective_download_payload(task['id'], old)
        self.assertEqual(effective['config']['proxy_mode'], 'clash')
        self.assertNotIn('download_methods', effective['config'])
        self.assertEqual(effective['clash'], {'directory': clash['directory']})
        self.assertEqual(effective['urls'], old['urls'])
        self.assertEqual(old, before)
        self.assertEqual(reopened.download_queue(), {'paused': True, 'queued': 1, 'running': 0, 'waiting_lists': 0, 'importing': 0})

    def test_both_old_and_new_pending_tasks_use_current_connection(self):
        task, old = self.old_task()
        self.store.set_downloads_paused(True)
        clash = self.use_clash()
        newer = self.store.create('download', {**old, 'urls': ['https://www.youtube.com/watch?v=2Gu7q-KUXCk']})
        self.assertEqual(self.store.effective_download_payload(newer['id'], old)['config']['proxy_mode'], 'clash')
        manual = 'http://user:fixture-secret@127.0.0.1:9999'
        self.assertEqual(self.client.put('/api/config', json={'proxy_mode': 'manual', 'proxy': manual},
                                        headers=self.headers).status_code, 200)
        for identity in (task['id'], newer['id']):
            effective = self.store.effective_download_payload(identity, {**old, 'clash': clash})
            self.assertNotIn('clash', effective)
            self.assertEqual(effective['config']['proxy'], manual)
        state = self.client.get('/api/clash')
        self.assertNotIn('fixture-secret', state.text)
        self.assertEqual(state.json['mode'], 'manual')
        self.assertEqual(self.store.effective_download_payload(None, old), old)

    def test_pending_import_creates_new_downloads_with_current_connection(self):
        identity = self.client.post('/api/jobs', json={'name':'Import','customer':'Fixture'}, headers=self.headers).json['id']
        response = self.client.post('/api/jobs/' + identity + '/imports', headers=self.headers,
            data={'file': (BytesIO(b'npNnbj46_ik\n2Gu7q-KUXCk\n'), 'videos.txt')})
        self.assertEqual(response.status_code, 202, response.json)
        task = self.store.get(response.json['id'], private=True)
        self.store.set_downloads_paused(True)
        self.use_clash()
        result = execute('import', task['payload'], store=self.store, task_id=task['id'])
        self.assertEqual(result['added'], 2)
        jobs = self.store.page(actions=('download',))['items']
        self.assertEqual(len(jobs), 2)
        for job in jobs:
            payload = self.store.get(job['id'], private=True)['payload']
            self.assertNotIn('config', payload)
            self.assertNotIn('clash', payload)
            effective = self.store.effective_download_payload(job['id'], payload)
            self.assertEqual(effective['config']['proxy_mode'], 'clash')
        self.assertNotIn('config', task['payload'])



class SQLiteConnectionTests(ConnectionContract, unittest.TestCase):
    setUp = test_scale.ScaleTests.setUp


class MySQLConnectionTests(StandaloneMySQLFixture, ConnectionContract, unittest.TestCase):
    pass
