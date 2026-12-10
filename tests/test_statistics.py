"""Billing follows durable final files, with transactional pause/retry boundaries."""
from concurrent.futures import ThreadPoolExecutor
import csv
from io import StringIO
import json
import unittest
from unittest.mock import patch

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from tests import test_scale
from tests.test_mysql import StandaloneMySQLFixture
from webapp.database import (deliveries, download_lists, download_sessions,
                             tasks, test_files, test_totals)
from webapp.store import TaskStore


class StatisticsContract:
    def job(self, video='npNnbj46_ik', *, batch_id=None, **config):
        # Set the page's current settings for the next execution, rather than
        # relying on a queued task's config to select its provider.
        from webapp.config.settings import DEFAULTS
        self.store.set_download_settings({**DEFAULTS, 'path': 'videos', 'proxy_mode': 'direct', **config},
                                         self.root, self.store.directory / 'clash')
        return self.store.create('download', {'config': {'path': 'videos', 'proxy_mode': 'direct', **config},
            'base': str(self.root), 'batch_id': batch_id,
            'urls': ['https://www.youtube.com/watch?v=' + video]})

    def claim(self):
        return self.store.claim(self.store.owner)

    def final_file(self, name='first.mp4', size=1024):
        path = self.root / name
        path.write_bytes(b'x' * size)
        return path

    def test_pause_resume_preserves_session_history_and_counts_finished_video_once(self):
        for video in ('npNnbj46_ik', '2Gu7q-KUXCk', 'WMu6ANTg8mk'):
            self.job(video)
        first, second = self.claim(), self.claim()
        identity = first['payload']['download_session_id']
        self.assertEqual(second['payload']['download_session_id'], identity)
        path = self.final_file(size=12345)
        self.assertTrue(self.store.statistics.record_file(first['id'], path, 'npNnbj46_ik', 'Client video'))
        self.store.finish(first['id'], result={}, worker_id=self.store.owner)
        self.store.finish(second['id'], error='permanent failure', worker_id=self.store.owner)
        third = self.claim()
        self.store.set_downloads_paused(True)
        self.assertEqual(self.store.statistics.session(identity)['status'], 'stopping')
        self.store.stop_running_downloads(lambda owner: True)
        closed = self.store.statistics.session(identity)
        self.assertEqual((closed['attempted'], closed['succeeded'], closed['failed'], closed['unfinished']), (3, 1, 1, 1))
        self.assertEqual((closed['status'], closed['file_count'], closed['file_bytes']), ('paused', 1, 12345))
        self.assertIsNotNone(closed['ended_at'])
        self.assertFalse(self.store.finish(third['id'], result={}, worker_id='old-executor'))
        self.store.set_downloads_paused(False)
        resumed = self.claim()
        new_id = resumed['payload']['download_session_id']
        self.assertNotEqual(new_id, identity)
        # A duplicate callback, even in another session, cannot bill the same path twice.
        self.assertFalse(self.store.statistics.record_file(resumed['id'], path))
        next_file = self.final_file('next.mp4', 5678)
        self.assertTrue(self.store.statistics.record_file(resumed['id'], next_file))
        self.store.finish(resumed['id'], result={}, worker_id=self.store.owner)
        # An idle executor remains in the same session until explicitly stopped.
        self.assertEqual(self.store.statistics.session(new_id)['status'], 'active')
        self.store.set_downloads_paused(True)
        self.assertEqual(self.store.statistics.session(new_id)['status'], 'paused')
        self.assertEqual(self.store.statistics.session(identity), closed)
        reopened = self.store.statistics.session(new_id)
        self.assertEqual((reopened['status'], reopened['file_count'], reopened['file_bytes']), ('paused', 1, 5678))

    def test_retries_do_not_multiply_attempted_count_or_failure_count(self):
        self.job()
        first = self.claim()
        identity = first['payload']['download_session_id']
        self.store.finish(first['id'], error='temporary gateway failure', retryable=True, worker_id=self.store.owner)
        current = self.store.statistics.session(identity)
        self.assertEqual((current['attempted'], current['failed'], current['running'], current['unfinished']), (1, 0, 0, 1))
        with self.store.connect() as db:
            db.execute(tasks.update().where(tasks.c.id == first['id']).values(available_at=0))
        again = self.claim()
        self.assertEqual(again['payload']['download_session_id'], identity)
        self.assertEqual(self.store.statistics.session(identity)['attempted'], 1)
        self.store.finish(again['id'], error='permanent failure', worker_id=self.store.owner)
        self.assertEqual(self.store.statistics.session(identity)['status'], 'active')
        self.store.set_downloads_paused(True)
        closed = self.store.statistics.session(identity)
        self.assertEqual((closed['attempted'], closed['failed'], closed['file_bytes'], closed['status']), (1, 1, 0, 'paused'))
        self.assertFalse(self.store.finish(again['id'], error='duplicate completion', worker_id=self.store.owner))
        self.assertEqual(self.store.statistics.session(identity), closed)

    def test_parallel_callbacks_are_idempotent_and_invalid_owners_are_fenced(self):
        self.job()
        job = self.claim()
        path = self.final_file()
        other = TaskStore(self.store.directory)
        with self.assertRaisesRegex(RuntimeError, '租约'):
            other.statistics.record_file(job['id'], path)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.store.statistics.record_file(job['id'], path), range(2)))
        self.assertEqual(sorted(results), [False, True])
        current = self.store.statistics.session(job['payload']['download_session_id'])
        self.assertEqual((current['file_count'], current['file_bytes']), (1, 1024))

    def test_file_registration_retries_rolled_back_statistics_without_double_counting(self):
        for testing in (False, True):
            with self.subTest(testing=testing):
                batch = ('a' if testing else 'b') * 32
                with self.store.connect() as db:
                    self.store.lists.create(db, batch, {}, 'Retry statistics')
                    db.execute(download_lists.update().where(download_lists.c.id == batch).values(released=1))
                self.job('2Gu7q-KUXCk' if testing else 'npNnbj46_ik', batch_id=batch)
                task = self.claim()
                path = self.final_file(batch + '.mp4', 1234)
                session = task['payload']['download_session_id']
                before = self.store.statistics.session(session)
                record = self.store.lists.record_file
                attempts = []

                def deadlock_after_list_update(db, row, size, test):
                    record(db, row, size, test)
                    attempts.append(1)
                    if len(attempts) == 1:
                        raise OperationalError('fixture', {}, Exception(1213, 'Deadlock'))

                with patch.object(self.store.lists, 'record_file', side_effect=deadlock_after_list_update), \
                        patch('webapp.db_retry.time.sleep'):
                    self.assertTrue(self.store.statistics.record_file(task['id'], path, test_mode=testing))
                self.assertEqual(len(attempts), 2)
                self.assertFalse(self.store.statistics.record_file(task['id'], path, test_mode=testing))
                prefix = 'test_file' if testing else 'file'
                after = self.store.statistics.session(session)
                self.assertEqual(after[prefix + '_count'] - before[prefix + '_count'], 1)
                self.assertEqual(after[prefix + '_bytes'] - before[prefix + '_bytes'], 1234)
                ledger = test_files if testing else deliveries
                with self.store.connect() as db:
                    rows = db.execute(select(ledger).where(ledger.c.task_id == task['id'])).all()
                    listing = db.execute(select(download_lists).where(download_lists.c.id == batch)).mappings().one()
                self.assertEqual(len(rows), 1)
                self.assertEqual((listing[prefix + '_count'], listing[prefix + '_bytes']), (1, 1234))
                self.assertEqual(path.stat().st_size, 1234)
                self.assertEqual(self.store.get(task['id'])['attempts'], 1)

    def test_file_registration_exhaustion_or_lost_connection_rolls_back_all_writes(self):
        for code, expected_calls in ((1213, 3), (1205, 3), (2006, 1)):
            with self.subTest(code=code):
                self.job(str(code).zfill(11))
                task = self.claim()
                session = task['payload']['download_session_id']
                before = self.store.statistics.session(session)
                record = self.store.lists.record_file
                calls = []

                def fail_after_updates(db, row, size, test):
                    record(db, row, size, test)
                    calls.append(1)
                    raise OperationalError('fixture', {}, Exception(code, 'database error'))

                with patch.object(self.store.lists, 'record_file', side_effect=fail_after_updates), \
                        patch('webapp.db_retry.time.sleep'):
                    with self.assertRaises(OperationalError):
                        self.store.statistics.record_file(task['id'], self.final_file(str(code) + '.mp4'))
                self.assertEqual(len(calls), expected_calls)
                self.assertEqual(self.store.statistics.session(session), before)
                with self.store.connect() as db:
                    self.assertFalse(db.execute(select(deliveries).where(deliveries.c.task_id == task['id'])).first())

    def test_file_registration_retry_rechecks_task_ownership(self):
        from webapp.downloads import DownloadLeaseLost
        self.job()
        task = self.claim()
        path = self.final_file()

        def replace_owner(_):
            with self.store.connect() as db:
                db.execute(tasks.update().where(tasks.c.id == task['id']).values(worker_id='new-owner'))

        with patch.object(self.store.lists, 'record_file',
                side_effect=OperationalError('fixture', {}, Exception(1213, 'Deadlock'))) as record, \
                patch('webapp.db_retry.time.sleep', side_effect=replace_owner):
            with self.assertRaises(DownloadLeaseLost):
                self.store.statistics.record_file(task['id'], path)
        self.assertEqual(record.call_count, 1)
        with self.store.connect() as db:
            self.assertFalse(db.execute(select(deliveries).where(deliveries.c.task_id == task['id'])).first())

    def test_paginated_task_file_export_keeps_exact_bytes_and_neutralizes_formulas(self):
        batch = 'a' * 32
        with self.store.connect() as db:
            self.store.lists.create(db, batch, {}, 'Task export')
            db.execute(download_lists.update().where(download_lists.c.id == batch).values(released=1))
        self.job(batch_id=batch)
        job = self.claim()
        identity = job['payload']['download_session_id']
        with self.store.connect() as db:
            db.execute(deliveries.insert(), [{'id': f'{index:064d}', 'seq': index + 1, 'session_id': identity,
                'task_id': job['id'], 'video_id': 'npNnbj46_ik', 'title': '=unsafe-formula',
                'path': f'videos/{index}.mp4', 'size': 2**53 + index, 'created_at': '2026-10-24T12:00:00+08:00'}
                for index in range(1003)])
        response = self.client.get(f'/api/statistics/lists/{batch}/files/export')
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(StringIO(response.data.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 1003)
        self.assertEqual({row['精确字节'] for row in rows}, {str(2**53 + i) for i in range(1003)})
        self.assertTrue(all(row['标题'] == "'=unsafe-formula" for row in rows))

    def test_large_billing_totals_preserve_bytes_beyond_browser_number_precision(self):
        self.job()
        identity = self.claim()['payload']['download_session_id']
        size = 9007199254740993
        with self.store.connect() as db:
            db.execute(download_sessions.update().where(download_sessions.c.id == identity).values(file_bytes=size))
        session = self.store.statistics.session(identity)
        self.assertEqual(session['file_bytes_exact'], str(size))
        self.assertIsNone(session['amount'])
        self.assertEqual(self.client.get('/api/jobs/summary').json['amount'], '0.00')

    def test_deleted_test_files_accumulate_per_session_and_never_increase_billing(self):
        for video, size in [('npNnbj46_ik', 12345), ('2Gu7q-KUXCk', 4567), ('WMu6ANTg8mk', 6789)]:
            self.job(video, storage_mode='test')
            job = self.claim()
            identity = job['payload']['download_session_id']
            path = self.final_file(video + '.mp4', size)
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: self.store.statistics.record_file(job['id'], path, video,
                                             'Test video', test_mode=True), range(2)))
            self.assertEqual(sorted(results), [False, True])
            # The ledger survives deletion and a subsequent worker failure/retry.
            path.unlink()
            self.store.finish(job['id'], error='temporary network failure', retryable=True, worker_id=self.store.owner)
            self.assertEqual(self.store.statistics.session(identity)['test_file_bytes'], size)
            with self.store.connect() as db:
                db.execute(tasks.update().where(tasks.c.id == job['id']).values(available_at=0))
            resumed = self.claim()
            path = self.final_file(video + '.mp4', size)
            self.assertFalse(self.store.statistics.record_file(resumed['id'], path, test_mode=True))
            path.unlink()
            self.store.finish(job['id'], result={'test_mode': True}, worker_id=self.store.owner)
            row = self.store.statistics.session(identity)
            self.assertEqual((row['test_succeeded'], row['test_file_count'], row['test_file_bytes']), (1, 1, size))
            self.assertEqual((row['file_count'], row['file_bytes'], row['amount']), (0, 0, None))
            self.assertEqual(row['success_rate'], 100)
            self.store.set_downloads_paused(True)
            self.store.set_downloads_paused(False)
        with self.store.connect() as db:
            totals = db.execute(select(func.sum(test_totals.c.test_file_count),
                                       func.sum(test_totals.c.test_file_bytes))).one()
        self.assertEqual(totals, (3, 23701))
        self.assertEqual(self.client.get('/api/jobs/summary').json['amount'], '0.00')

    def test_repeated_test_video_in_distinct_tasks_counts_each_run_and_pause_keeps_sizes(self):
        path = self.final_file(size=8000)
        for index in range(2):
            self.job(storage_mode='test')
            job = self.claim()
            identity = job['payload']['download_session_id']
            self.store.statistics.record_file(job['id'], path, test_mode=True)
            self.store.set_downloads_paused(True)
            self.store.finish(job['id'], result={'test_mode': True}, worker_id=self.store.owner)
            row = self.store.statistics.session(identity)
            self.assertEqual((row['status'], row['test_file_count'], row['test_file_bytes']), ('paused', 1, 8000))
            self.store.set_downloads_paused(False)
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(func.count()).select_from(test_totals)).scalar_one(), 2)

    def test_test_sizes_preserve_large_totals_without_session_billing(self):
        self.job()
        job = self.claim()
        identity = job['payload']['download_session_id']
        self.store.statistics.record_file(job['id'], self.final_file(size=1000))
        current = self.store.statistics.session(identity)
        self.assertEqual((current['file_bytes'], current['test_file_bytes'], current['amount']), (1000, 0, None))
        self.assertNotIn('price', current)
        self.assertNotIn('unit', current)
        size = 9007199254740993
        with self.store.connect() as db:
            db.execute(test_totals.insert().values(session_id=identity, test_file_count=1, test_file_bytes=size))
        session = self.store.statistics.session(identity)
        self.assertEqual(session['test_file_bytes_exact'], str(size))
        self.assertEqual(session['downloaded_file_bytes_exact'], str(size + 1000))
        self.assertIsNone(session['amount'])


class SQLiteStatisticsTests(StatisticsContract, unittest.TestCase):
    setUp = test_scale.ScaleTests.setUp

    def test_file_registration_requires_a_current_download_session(self):
        self.job()
        task = self.claim()
        payload = dict(task['payload'])
        payload.pop('download_session_id')
        with self.store.connect() as db:
            db.execute(tasks.update().where(tasks.c.id == task['id']).values(payload=json.dumps(payload)))
        with self.assertRaisesRegex(ValueError, '任务缺少下载会话'):
            self.store.statistics.record_file(task['id'], self.final_file())
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(deliveries.c.id)).first())


class MySQLStatisticsTests(StandaloneMySQLFixture, StatisticsContract, unittest.TestCase):
    pass
