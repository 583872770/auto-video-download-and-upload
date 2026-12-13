"""Queue-only input, asynchronous preflight and cross-session customer billing."""
import csv
from io import BytesIO, StringIO
import unittest
from unittest.mock import patch

from sqlalchemy import select

from tests import test_scale
from tests.test_jobs import JobTests
from webapp.bulk import run_import
from webapp.database import download_lists, download_sessions


class WorkflowTests(unittest.TestCase):
    setUp = JobTests.setUp
    detail = JobTests.detail
    control = JobTests.control

    def enqueue(self, urls='npNnbj46_ik', **values):
        identity = JobTests.create(self, name=values.get('list_name', 'List'),
            customer=values.get('customer', 'Fixture'), urls=urls)
        return {'batch_id': identity}

    def test_adding_list_needs_no_environment_and_never_auto_starts(self):
        with patch('webapp.youtube_auth.YouTubeAuth.require', side_effect=AssertionError('no login')):
            first = self.enqueue(customer='Client A', list_name='One')
            duplicate = self.client.post('/api/jobs/' + first['batch_id'] + '/videos',
                json={'urls': 'npNnbj46_ik'}, headers=self.headers)
        self.assertEqual((duplicate.json['added'], duplicate.json['duplicates']), (0, 1))
        self.assertIsNone(self.store.claim(self.store.owner))
        self.assertEqual(self.store.runnable_counts(), {})
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(download_sessions)).all(), [])
        self.store.set_downloads_paused(False)
        self.assertIsNone(self.store.claim(self.store.owner))
        self.control(first['batch_id'], 'start')
        running = self.store.claim(self.store.owner)
        self.assertIsNotNone(running)
        self.enqueue('2Gu7q-KUXCk')
        self.assertIsNone(self.store.claim(self.store.owner))
        self.store.finish(running['id'], result={}, worker_id=self.store.owner)
        session = self.store.statistics.session(running['payload']['download_session_id'])
        self.assertEqual((session['status'], session['running'], session['attempted']), ('active', 0, 1))
        self.store.set_downloads_paused(True)
        self.assertEqual(self.store.statistics.session(session['id'])['status'], 'paused')

    def test_import_runs_while_paused_but_videos_wait_and_proxy_stays_editable(self):
        self.store.set_downloads_paused(True)
        identity = JobTests.create(self, name='client.txt', customer='Client A', urls='')
        JobTests.import_file(self, identity, b'npNnbj46_ik\ninvalid\n')
        imported = self.store.claim(self.store.owner, actions=('import',))
        result = run_import(self.store, imported['payload'], lambda value: None)
        self.store.finish(imported['id'], result=result, worker_id=self.store.owner)
        self.assertIsNone(self.store.claim(self.store.owner, actions=('download',)))
        self.assertFalse(self.store.download_connection_busy())
        row = self.detail(identity)
        self.assertEqual((row['name'], row['customer'], row['queued']), ('client.txt', 'Client A', 1))
        self.assertEqual(result['invalid'], 1)
        self.assertEqual(self.client.put('/api/config', json={'proxy_mode': 'manual'}, headers=self.headers).status_code, 200)
        self.assertFalse(self.client.get('/api/clash').json['rotation_locked'])

    def test_instance_session_survives_queue_and_import_gaps_until_stopped(self):
        job = self.enqueue()['batch_id']
        self.control(job, 'start')
        video = self.store.claim(self.store.owner)
        JobTests.import_file(self, job, b'2Gu7q-KUXCk')
        self.store.finish(video['id'], result={}, worker_id=self.store.owner)
        identity = video['payload']['download_session_id']
        self.assertEqual(self.store.statistics.session(identity)['status'], 'active')
        imported = self.store.claim(self.store.owner, actions=('import',))
        result = run_import(self.store, imported['payload'], lambda value: None)
        self.store.finish(imported['id'], result=result, worker_id=self.store.owner)
        video = self.store.claim(self.store.owner, actions=('download',))
        self.assertEqual(video['payload']['download_session_id'], identity)
        self.store.finish(video['id'], result={}, worker_id=self.store.owner)
        self.store.set_downloads_paused(True)
        self.assertEqual(self.store.statistics.session(identity)['status'], 'paused')

    def test_customer_bill_spans_pauses_and_retains_deleted_test_bytes(self):
        from tests.test_jobs import JobTests
        identity = JobTests.create(self, name='List One', customer='=Client A',
            urls='npNnbj46_ik\n2Gu7q-KUXCk\nWMu6ANTg8mk')
        from Utils.config import load_config
        from webapp.tasks.video.jobs import Jobs
        self.control(identity, 'start')
        queued = {'batch_id': identity}
        first = self.store.claim(self.store.owner)
        path = self.root / 'first.mp4'
        path.write_bytes(b'a' * 1000)
        self.assertTrue(self.store.statistics.record_file(first['id'], path))
        self.assertFalse(self.store.statistics.record_file(first['id'], path))
        self.store.finish(first['id'], result={}, worker_id=self.store.owner)
        self.store.set_downloads_paused(True)
        self.store.set_downloads_paused(False)
        second = self.store.claim(self.store.owner)
        self.assertNotEqual(first['payload']['download_session_id'], second['payload']['download_session_id'])
        path = self.root / 'test.mp4'
        path.write_bytes(b'a' * 2000)
        self.store.statistics.record_file(second['id'], path, test_mode=True)
        path.unlink()
        self.store.finish(second['id'], result={'test_mode': True}, worker_id=self.store.owner)
        third = self.store.claim(self.store.owner)
        self.store.finish(third['id'], error='permanent fixture', worker_id=self.store.owner)
        route = '/api/statistics/lists/' + queued['batch_id']
        self.assertEqual(self.client.put(route, json={'price': '15000'}, headers=self.headers).status_code, 404)
        job_route = '/api/jobs/' + queued['batch_id']
        response = self.client.put(job_route, json={'customer': '=Client A', 'name': 'List One', 'price': '15000',
            'unit': 'GB', 'edit_version': self.client.get(job_route).json['edit_version']}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        row = self.detail(identity)
        self.assertEqual((row['file_count'], row['file_bytes'], row['test_file_bytes'], row['amount']), (1, 1000, 2000, '0.02'))
        self.assertEqual((row['succeeded'], row['test_succeeded'], row['failed']), (2, 1, 1))
        exported = self.client.get(job_route + '/export?kind=bill').data.decode('utf-8-sig')
        self.assertIn("'=Client A", exported)
        testing = self.client.get(route + '/files/export?kind=test').data.decode('utf-8-sig')
        self.assertIn('2000', testing)
        self.assertIn('否（测试文件已删除）', testing)
        self.assertNotIn('test.mp4', self.client.get(route + '/files/export').text)
        self.assertEqual(self.client.put(job_route, json={'price': '-1',
            'edit_version': self.client.get(job_route).json['edit_version']}, headers=self.headers).status_code, 400)

    def test_list_pagination_and_exact_bytes_use_current_lists(self):
        identity = self.enqueue()['batch_id']
        with self.store.connect() as db:
            db.execute(download_lists.update().where(download_lists.c.id == identity).values(file_bytes=2**53+1))
        other = self.enqueue('2Gu7q-KUXCk')['batch_id']
        from webapp.tasks.video.jobs import Jobs
        jobs = Jobs(self.store)
        rows = jobs.page(limit=1)
        self.assertEqual(rows['items'][0]['id'], other)
        next_row = jobs.page(cursor=rows['next_cursor'], limit=1)['items'][0]
        self.assertEqual(next_row['file_bytes_exact'], str(2**53+1))
        response = self.client.get(f'/api/jobs/{identity}/export?kind=bill')
        exported = list(csv.reader(StringIO(response.data.decode('utf-8-sig'))))
        self.assertIn(str(2**53+1), exported[1])

    def test_unreleased_backlog_uses_batch_counters_without_scanning_tasks(self):
        from sqlalchemy import event
        self.enqueue('\n'.join(f'{index:011d}' for index in range(100)))
        queries = []
        def capture(connection, cursor, statement, *args):
            queries.append(statement)
        event.listen(self.store.db.engine, 'before_cursor_execute', capture)
        try:
            self.assertEqual(self.store.runnable_counts(), {})
            self.assertFalse(self.store.download_connection_busy())
        finally:
            event.remove(self.store.db.engine, 'before_cursor_execute', capture)
        task_queries = [query for query in queries if 'FROM tasks' in query]
        self.assertTrue(all('JOIN delivery_work' in query and 'LIMIT' in query for query in task_queries), task_queries)
