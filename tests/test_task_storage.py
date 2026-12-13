"""Scope boundaries: tasks own destinations, instances own execution resources."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import select
from tests.test_scale import ScaleTests
from webapp.database import delivery_artifacts, delivery_contracts, delivery_runs, dataset_job_profiles, tasks
from webapp.tasks.video.delivery.artifacts import current, save_contract, storage_config
from webapp.tasks.storage.configuration import FIELDS, normalize


class TaskStorageTests(TestCase):
    setUp = ScaleTests.setUp

    def create(self, directory):
        response = self.client.post('/api/jobs', json={'customer': 'C', 'name': directory,
            'urls': 'npNnbj46_ik', 'delivery': {'storage': {'path': directory}}}, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.json)
        return response.json['id']

    def update(self, job, directory):
        detail = self.client.get('/api/jobs/' + job).json
        spec = detail['delivery']['contract']['spec']
        spec['storage']['path'] = directory
        return self.client.put('/api/jobs/' + job, json={'edit_version': detail['edit_version'],
            'delivery': spec}, headers=self.headers)

    def test_instance_api_rejects_task_fields_and_never_returns_them(self):
        self.assertFalse(FIELDS & self.client.get('/api/config').json['config'].keys())
        for key in ('path', 'storage_mode', 'oss_bucket'):
            response = self.client.put('/api/config', json={key: 'invalid'}, headers=self.headers)
            self.assertEqual(response.status_code, 400, response.json)

    def test_container_root_defaults_for_new_tasks_without_reinterpreting_saved_paths(self):
        previous = self.create('videos')
        with patch.dict('os.environ', {'VIDEO_TASK_STORAGE_ROOT': '/data/videos',
                                      'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            response = self.client.post('/api/jobs', json={'customer': 'C', 'name': 'Docker video',
                'urls': 'WMu6pq1yaB0'}, headers=self.headers)
            self.assertEqual(response.status_code, 201, response.json)
            video = response.json['id']
            for source_type in ('huggingface', 'nemo'):
                response = self.client.post('/api/jobs/datasets', json={'customer': 'C', 'name': source_type,
                    'source': 'nvidia/fixture', 'source_type': source_type}, headers=self.headers)
                self.assertEqual(response.status_code, 201, response.json)
                with self.store.connect() as db:
                    stored = db.execute(select(dataset_job_profiles.c.storage).where(
                        dataset_job_profiles.c.job_id == response.json['id'])).scalar_one()
                self.assertEqual(json.loads(stored)['path'], '/data/videos')
            with self.store.connect() as db:
                self.assertEqual(current(db, video)['spec']['storage']['path'], '/data/videos')
                self.assertEqual(current(db, previous)['spec']['storage']['path'], 'videos')
            self.assertEqual(normalize({'path': 'custom'})['path'], 'custom')

    def test_two_tasks_keep_independent_rules_and_execution_pins_destination(self):
        from webapp.database import download_lists
        a, b = self.create('customer-a'), self.create('customer-b')
        with self.store.connect() as db:
            db.execute(download_lists.update().values(released=1))
        task = self.store.claim(self.store.owner)
        self.assertEqual(task['batch_id'], a)
        self.assertEqual(task['payload']['config']['path'], 'customer-a')
        self.assertEqual(self.update(a, 'changed-a').status_code, 409)
        self.assertEqual(self.update(b, 'changed-b').status_code, 200)
        # An ordinary instance policy write cannot alter the claimed destination.
        self.assertEqual(self.client.put('/api/config', json={'download_task_limit': 3}, headers=self.headers).status_code, 200)
        self.assertEqual(self.store.effective_download_payload(task['id'], task['payload'])['config']['path'], 'customer-a')
        self.store.finish(task['id'], result={}, worker_id=self.store.owner)
        self.assertEqual(self.update(a, 'future-a').status_code, 200)
        # Retry uses the pinned version until an explicit "use latest" repair.
        with self.store.connect() as db:
            self.assertEqual(json.loads(db.execute(select(delivery_runs.c.spec).where(
                delivery_runs.c.task_id == task['id'])).scalar_one())['storage']['path'], 'customer-a')
        next_task = self.store.claim(self.store.owner)
        self.assertEqual(next_task['payload']['config']['path'], 'changed-b')

    def test_storage_secret_is_task_owned_and_environment_is_not_a_fallback(self):
        value = {'storage_mode': 'oss', 'oss_endpoint': 'oss-cn-hangzhou.aliyuncs.com',
                 'oss_bucket': 'scope-fixture', 'oss_access_key_id': 'fixture', 'oss_access_key_secret': 'saved-secret'}
        with self.store.connect() as db:
            first = save_contract(db, 'j' * 32, {'storage': value})
            second = save_contract(db, 'j' * 32, {'outputs': ['subtitle'],
                'storage': {**value, 'oss_access_key_secret': ''}})
            self.assertEqual(second['spec']['storage']['oss_access_key_secret'], 'saved-secret')
            self.assertEqual(first['spec']['storage']['oss_endpoint'], 'https://oss-cn-hangzhou.aliyuncs.com')
        with patch.dict('os.environ', {'OSS_ACCESS_KEY_SECRET': 'env-secret', 'OSS_ACCESS_KEY_ID': 'env-id'}):
            with self.assertRaises(ValueError):
                normalize({**value, 'oss_access_key_secret': '', 'oss_access_key_id': ''})

    def test_artifact_destination_survives_new_contract_and_run_version(self):
        storage = dict(storage_mode='ks3', ks3_endpoint='ks3-cn-beijing.ksyuncs.com',
                       ks3_region='BEIJING', ks3_bucket='original-bucket',
                       ks3_access_key_id='fixture', ks3_access_key_secret='saved-secret')
        with self.store.connect() as db:
            save_contract(db, 'j' * 32, {'storage': storage})
            save_contract(db, 'j' * 32, {'storage': {'ks3_bucket': 'new-bucket', 'ks3_access_key_secret': ''}})
            pinned = storage_config(db, {'job_id': 'j' * 32, 'contract_version': 1, 'storage': 'ks3'})
            self.assertEqual(pinned['ks3_bucket'], 'original-bucket')
            latest = current(db, 'j' * 32)['spec']['storage']
            self.assertEqual((latest['ks3_bucket'], latest['ks3_access_key_secret']), ('new-bucket', 'saved-secret'))
        for endpoint in ('https://example.org', 'http://ks3-cn-beijing.ksyuncs.com',
                         'https://ks3-cn-beijing.ksyuncs.com@localhost', 'https://ks3-cn-beijing.ksyuncs.com/a'):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                normalize({**storage, 'ks3_endpoint': endpoint})

    def test_invalid_subdirectories_rejected_before_any_filesystem_operation(self):
        for directory in ('../outside', '/absolute', 'C:\\outside', 'a/./b', 'a/../b'):
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                normalize({'dir': directory})
