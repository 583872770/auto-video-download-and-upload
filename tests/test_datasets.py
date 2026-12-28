from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import gzip
import hashlib
import json
import os
from pathlib import Path
from threading import Event
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import unittest
import uuid
from unittest.mock import Mock, patch

from sqlalchemy import select

from tests import test_fleet, test_mysql, test_scale
from webapp.database import (batches, dataset_cleanup, dataset_delivery_receipts, dataset_file_runs, dataset_job_profiles,
                             dataset_jobs, dataset_objects, settings)
from webapp.tasks.datasets.activity import FileActivity
from webapp.tasks.datasets.cleanup import clean_next, multipart, track_upload, workspace_task
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources.huggingface import source_page
from webapp.tasks.datasets.sources.huggingface_ranges import RangeUnavailable, read_range
from webapp.tasks.datasets.capacity import LinkCapacity, file_capacity_limits, worker_capacity
from webapp.tasks.datasets.transfer import LeaseLost, claim, run_one, save_page, settle


def object_row(job, number, size=100):
    return dict(job_id=job, path=f'data/{number}.tar', path_hash=f'{number:064x}',
                content_hash='a' * 64, size=size)


TOS = dict(storage_mode='tos', tos_region='cn-beijing', tos_bucket='customer-bucket',
           tos_prefix='delivery', tos_access_key_id='private-access', tos_access_key_secret='private-secret')


def choose_task(test, job, headers, previous=None):
    return test.client.put('/api/jobs/workbench/selection', headers=headers,
                           json={'job_id': job, 'expected_job_id': previous})


def workbench_action(test, job, action, headers):
    return test.client.post('/api/jobs/workbench', headers=headers, json={'job_id': job, 'action': action})


def start_dataset(test, job, headers, previous=None):
    selected = choose_task(test, job, headers, previous)
    test.assertEqual(selected.status_code, 200, selected.json)
    return workbench_action(test, job, 'start', headers)


class DatasetPathTests(unittest.TestCase):
    def test_path_limit_checked_before_writing_a_manifest_page(self):
        from webapp.tasks.datasets.sources import huggingface, nemo_http

        path = '中' * 4096
        entry = dict(type='file', path=path, size=1, xetHash='a' * 64)
        with patch.object(huggingface, 'source_request', return_value=([entry], None)):
            job = dict(id='a' * 32, source='org/bucket', cursor=None)
            self.assertEqual(huggingface.source_page(job, '')[0][0]['path'], path)
            self.assertEqual(nemo_http.relative_path(nemo_http.DIRECTORY + path), path)
            entry['path'] += 'x'
            with self.assertRaisesRegex(TransferError, '4096'):
                huggingface.source_page(job, '')
            with self.assertRaisesRegex(TransferError, '4096'):
                nemo_http.relative_path(nemo_http.DIRECTORY + entry['path'])


class DatasetPageTests(unittest.TestCase):
    setUp = test_scale.ScaleTests.setUp

    @patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='})
    def test_nemo_scan_only_preserves_files_for_download_after_reenabling(self):
        config = self.client.put('/api/config', json={'nemo_download_enabled': False}, headers=self.headers)
        self.assertEqual(config.status_code, 200, config.json)
        created = self.client.post('/api/jobs/datasets', json=dict(source_type='nemo', customer='Fixture',
            name='Scan only', storage=dict(storage_mode='test')), headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        identity = created.json['id']
        started = start_dataset(self, identity, self.headers)
        self.assertEqual(started.status_code, 200, started.json)

        scan, _, owner = claim(self.store, identity, scan=True, nemo_download_enabled=False)
        save_page(self.store, scan, owner, [object_row(identity, 1)], json.dumps({'queue': ['next-page']}))
        self.assertIsNone(claim(self.store, identity, scan=False, nemo_download_enabled=False))
        scan, _, owner = claim(self.store, identity, scan=True, nemo_download_enabled=False)
        save_page(self.store, scan, owner, [object_row(identity, 2)], None)
        self.assertIsNone(claim(self.store, identity, nemo_download_enabled=False))

        workbench = self.client.get('/api/jobs/workbench', headers=self.headers).json['dataset']
        self.assertEqual((workbench['state'], workbench['total'], workbench['busy'], workbench['scan_only']),
                         ('transferring', 2, 0, True))
        capacity = self.client.get('/api/config/dataset-capacity?source_type=nemo', headers=self.headers).json
        self.assertEqual((capacity['effective_limit'], capacity['inflight']), (0, 0))

        config = self.client.put('/api/config', json={'nemo_download_enabled': True}, headers=self.headers)
        self.assertEqual(config.status_code, 200, config.json)
        self.assertFalse(self.client.get('/api/jobs/workbench', headers=self.headers).json['dataset']['scan_only'])
        work = claim(self.store, identity)
        self.assertEqual(work[1]['attempts'], 1)
        settle(self.store, *work)
        settle(self.store, *claim(self.store, identity))
        self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'complete')

    @patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='})
    def test_nemo_resume_and_review_preserve_receipts_and_compare_paths(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo
        endpoint = '/api/jobs/datasets'
        created = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture', name='Review',
            storage=dict(storage_mode='test')), headers=self.headers)
        identity = created.json['id']
        endpoint += '/' + identity
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)

        def entry(name):
            return nemo._item({'id': identity}, {'size': 10}, nemo.DIRECTORY + name)

        def report(view='success'):
            return self.client.get(endpoint + '/scan?view=' + view).json

        def review():
            return self.client.post(endpoint + '/control', json={'action': 'review'}, headers=self.headers)

        pending = [nemo.DIRECTORY + name for name in ('one/', 'two/', 'one/')]
        with self.store.connect() as db:
            db.execute(dataset_jobs.update().where(dataset_jobs.c.id == identity).values(
                cursor=json.dumps({'queue': pending}), total=1, total_bytes=10))
            db.execute(dataset_objects.insert().values(**entry('prior')))
        settle(self.store, *claim(self.store, identity, scan=False))
        first = claim(self.store, identity, scan=True)
        self.assertEqual(report()['summary']['kind'], 'resume')
        self.assertEqual(report('queued')['total'], 1)
        settle(self.store, *first, error=TransferError('timeout'))
        self.assertEqual(report('retry')['items'][0]['url'], pending[0])
        self.assertIsNone(claim(self.store, identity, scan=True))
        with self.store.connect() as db:
            db.execute(dataset_jobs.update().where(dataset_jobs.c.id == identity).values(scan_until=0))
        scan, _, owner = claim(self.store, identity, scan=True)
        self.assertEqual(json.loads(scan['cursor'])['queue'], pending[:1])
        save_page(self.store, scan, owner, [entry('gone')], json.dumps({'queue': pending}))
        self.assertEqual(report()['items'][0]['attempts'], 2)
        scan, _, owner = claim(self.store, identity, scan=True)
        self.assertEqual(review().status_code, 200)
        save_page(self.store, scan, owner, [entry('two/found')], None)
        self.assertEqual(report()['summary']['kind'], 'review')
        self.assertEqual(review().status_code, 409)
        scan, _, owner = claim(self.store, identity, scan=True)
        self.assertIsNone(scan['cursor'])
        save_page(self.store, scan, owner, [entry('prior'), entry('new')], json.dumps({'queue': pending[:1]}))
        self.assertIsNone(report()['summary']['missing'])
        self.assertEqual(report('missing')['items'], [])
        scan, _, owner = claim(self.store, identity, scan=True)
        save_page(self.store, scan, owner, [entry('prior'), entry('two/found')], None)
        summary = report()['summary']
        self.assertEqual((summary['baseline'], summary['matched'], summary['missing'], summary['added']), (3, 2, 1, 1))
        self.assertEqual(report('missing')['items'][0]['path'], 'gone')
        self.assertEqual(report('added')['items'][0]['path'], 'new')
        job = self.client.get('/api/jobs/' + identity).json
        self.assertEqual((job['total'], job['completed']), (4, 1))
        self.assertEqual(review().status_code, 200)
        self.assertEqual(report()['summary']['baseline'], 4)
        with self.store.connect() as db:
            self.assertEqual(len(db.execute(select(dataset_delivery_receipts)).all()), 1)

    def test_source_storage_capabilities_apply_on_create_and_edit(self):
        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            for source in ('huggingface', 'nemo'):
                for mode in ('local', 'test'):
                    with self.subTest(source=source, mode=mode):
                        extra = {}
                        response = self.client.post(endpoint, json=dict(source_type=source, source='org/bucket',
                            **extra,
                            customer='Fixture', name=f'{source} {mode}', storage=dict(storage_mode=mode)),
                            headers=self.headers)
                        self.assertEqual(response.status_code, 201, response.json)
                        identity = response.json['id']
                        self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['storage_mode'], mode)
                        edited = self.client.post(f'{endpoint}/{identity}/control', json=dict(action='configure',
                            storage=TOS), headers=self.headers)
                        self.assertEqual(edited.status_code, 200 if source == 'huggingface' else 400, edited.json)
            for mode in ('oss', 'tos'):
                rejected = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture',
                    name='Unsupported mode', storage=dict(storage_mode=mode)), headers=self.headers)
                self.assertEqual(rejected.status_code, 400, rejected.json)
                self.assertIn('不支持所选保存方式', rejected.json['error'])

    def test_retry_file_preserves_nemo_scan_and_rejects_legacy_layout(self):
        from webapp.tasks.datasets.sources.nemo_http import LEGACY_LAYOUT_ERROR

        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture', name='Streaming retry',
                storage=dict(storage_mode='test')), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            control = f'{endpoint}/{identity}/control'
            started = start_dataset(self, identity, self.headers)
            self.assertEqual(started.status_code, 200, started.json)

        scan, _, owner = claim(self.store, identity, scan=True)
        cursor = json.dumps({'queue': ['next-page']})
        save_page(self.store, scan, owner, [object_row(identity, 1)], cursor)
        active_scan, _, scan_owner = claim(self.store, identity, scan=True)
        transfer = claim(self.store, identity, scan=False)
        settle(self.store, *transfer, TransferError('Fixture failure', retry=False))
        seq = transfer[1]['seq']
        request = {'action': 'retry_file', 'seq': seq}
        with self.store.connect() as db:
            metadata = db.execute(select(dataset_objects.c.source_meta).where(dataset_objects.c.seq == seq)).scalar_one()
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == seq)
                       .values(source_meta=json.dumps({'target_path': 'legacy'})))

        blocked = self.client.post(control, json=request, headers=self.headers)
        self.assertEqual(blocked.status_code, 409, blocked.json)
        self.assertIn(LEGACY_LAYOUT_ERROR, str(blocked.json))
        with self.store.connect() as db:
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == seq).values(source_meta=metadata))

        retried = self.client.post(control, json=request, headers=self.headers)
        self.assertEqual(retried.status_code, 200, retried.json)
        with self.store.connect() as db:
            saved = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == identity)).mappings().one()
        self.assertEqual((saved['state'], saved['cursor'], saved['scan_owner'], saved['failed']),
                         ('scanning', cursor, scan_owner, 0))
        claimed = claim(self.store, identity, scan=False)
        self.assertEqual((claimed[1]['seq'], claimed[1]['attempts']), (seq, 1))
        settle(self.store, *claimed)
        save_page(self.store, active_scan, scan_owner, [], None)
        self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'complete')

    def test_nemo_first_directory_error_retries_same_page_without_using_portal(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        data = dict(source_type='nemo', customer='Fixture', name='NeMO', storage=dict(
            storage_mode='ks3', ks3_endpoint='ks3-cn-beijing.ksyuncs.com', ks3_region='BEIJING',
            ks3_bucket='fixture-bucket', ks3_access_key_id='fixture-key', ks3_access_key_secret='fixture-secret'))
        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=data, headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['task_type'], 'nemo')
            listing = self.client.get('/api/jobs/catalog').json['items']
            self.assertEqual([(item['id'], item['task_type']) for item in listing], [(identity, 'nemo')])
            selection = self.client.put('/api/jobs/workbench/selection', headers=self.headers,
                json={'job_id': identity, 'expected_job_id': None})
            self.assertEqual(selection.status_code, 200, selection.json)
            started = workbench_action(self, identity, 'start', self.headers)
            self.assertEqual(started.status_code, 200, started.json)
            listing = SimpleNamespace(status_code=200, text='''<h1>Index of /</h1><table>
              <tr><td><a href="file.txt">file.txt</a></td><td align="right">5</td></tr>
              <tr><th><hr></th></tr></table></body></html>''')
            with (patch.object(nemo, 'portal_page') as portal,
                  patch.object(nemo.requests, 'get', side_effect=[
                      nemo.requests.exceptions.SSLError('TLS connection interrupted'), listing]) as request):
                run_one(self.store, lambda: ({}, self.root), claim(self.store, identity))
                saved = self.client.get(f'/api/jobs/{identity}').json
                self.assertEqual(saved['state'], 'scanning')
                self.assertIn('TLS', saved['error'])
                self.assertIsNotNone(saved['scan_retry_at'])
                self.assertIsNone(claim(self.store, identity))
                with self.store.connect() as db:
                    cursor = db.execute(select(dataset_jobs.c.cursor).where(dataset_jobs.c.id == identity)).scalar_one()
                    self.assertIsNone(cursor)
                    db.execute(dataset_jobs.update().where(dataset_jobs.c.id == identity).values(scan_until=0))
                run_one(self.store, lambda: ({}, self.root), claim(self.store, identity))
            self.assertEqual([call.args[0] for call in request.call_args_list], [nemo.DIRECTORY, nemo.DIRECTORY])
            portal.assert_not_called()
            saved = self.client.get(f'/api/jobs/{identity}').json
            self.assertEqual((saved['state'], saved['total'], saved['error']), ('transferring', 1, None))

    def test_nemo_directory_scan_keeps_pending_pages_on_source_error(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        cursor = json.dumps({'queue': [nemo.DIRECTORY + 'pending/', nemo.DIRECTORY + 'next/']})
        job = dict(id='fixture', cursor=cursor)
        with (patch('webapp.tasks.datasets.sources.nemo_http.directory_page', side_effect=nemo.NemoError('offline')),
              patch('webapp.tasks.datasets.sources.nemo_http.portal_page') as portal):
            with self.assertRaisesRegex(nemo.NemoError, 'offline'):
                nemo.page(job)
        portal.assert_not_called()

    def test_nemo_can_deliver_before_scan_completes_without_finishing_early(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        endpoint = '/api/jobs/datasets'
        payload = b'data'
        checksum = hashlib.md5(payload, usedforsecurity=False).hexdigest()
        runtime = {'disk_min_free_gb': 0, 'disk_resume_free_gb': 0, 'min_free_gb': 0}
        response = Mock(status_code=200, headers={'Content-Length': str(len(payload))})
        response.raw.stream.return_value = [payload]
        with (patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}),
              patch('webapp.tasks.datasets.sources.nemo_http.requests.get', return_value=nullcontext(response)) as download):
            created = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture', name='Streaming',
                storage=dict(storage_mode='local', path=str(self.root / 'delivery'))), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            started = start_dataset(self, identity, self.headers)
            self.assertEqual(started.status_code, 200, started.json)
            scan, _, owner = claim(self.store, identity, scan=True)
            url = nemo.DIRECTORY + 'biccn/project/file.txt'
            initial = nemo._item(scan, {'size': 1024}, url, size_estimated=True)
            save_page(self.store, scan, owner, [initial], json.dumps({'queue': [nemo.DIRECTORY + 'biccn/']}))
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['total_bytes'], 1024)

            next_scan, _, next_owner = claim(self.store, identity, scan=True)
            run_one(self.store, lambda: (runtime, self.root), claim(self.store, identity, scan=False))
            job = self.client.get(f'/api/jobs/{identity}').json
            self.assertEqual((job['state'], job['total'], job['completed']), ('scanning', 1, 1))
            self.assertEqual((job['total_bytes'], job['completed_bytes']), (len(payload), len(payload)))
            self.assertIsNone(claim(self.store, identity, local_manifest=True))

            duplicate = nemo._item(next_scan, dict(size=len(payload), md5=checksum,
                gs_path='gs://nemo-public/biccn_unbundled/project/file.txt'), url)
            save_page(self.store, next_scan, next_owner, [duplicate], None)
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'finalizing')
            run_one(self.store, lambda: (runtime, self.root), claim(self.store, identity, local_manifest=True))
            job = self.client.get(f'/api/jobs/{identity}').json
            self.assertEqual((job['state'], job['total'], job['completed']), ('complete', 1, 1))
            self.assertEqual(download.call_count, 1)

    def test_nemo_local_and_test_processing_verify_and_register_files(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo
        from webapp.tasks.datasets.cleanup import clear_local_partials

        endpoint = '/api/jobs/datasets'
        runtime = {'disk_min_free_gb': 0, 'disk_resume_free_gb': 0, 'min_free_gb': 0}
        configuration = lambda: (runtime, self.root)
        expected = b'data'
        digest = hashlib.md5(expected, usedforsecurity=False).hexdigest()
        target = self.root / 'nemo-output'
        previous = None
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            for mode, payload in [('local', expected), ('test', expected), ('test', b'bad!'), ('test', b'extra')]:
                with self.subTest(mode=mode, payload=payload):
                    storage = dict(storage_mode=mode, path=str(target), dir='customer')
                    data = dict(source_type='nemo', customer='测试客户',
                                name='组学数据处理', storage=storage)
                    created = self.client.post(endpoint, json=data, headers=self.headers)
                    self.assertEqual(created.status_code, 201, created.json)
                    identity = created.json['id']
                    control = f'{endpoint}/{identity}/control'
                    configured = self.client.post(control, json={**data, 'action': 'configure'}, headers=self.headers)
                    self.assertEqual(configured.status_code, 200, configured.json)
                    started = start_dataset(self, identity, self.headers, previous)
                    self.assertEqual(started.status_code, 200, started.json)
                    previous = identity

                    job = dict(id=identity, source_type='nemo')
                    filename = f'.frameflow-{identity}-abcdefgh.partial'
                    item = nemo._item(job, dict(size=len(expected), md5=digest, last_modified='2021-03-19 09:42'),
                                      nemo.DIRECTORY + 'collection/subfolder/' + filename)
                    source = Mock(status_code=200)
                    source.raw.stream.return_value = [payload]
                    with (patch('webapp.tasks.datasets.sources.nemo_http.directory_page', return_value=([item], None)),
                          patch('webapp.tasks.datasets.sources.nemo_http.requests.get', return_value=nullcontext(source)) as request,
                          patch('webapp.tasks.storage.ks3.open_ks3') as ks3):
                        run_one(self.store, configuration, claim(self.store, identity))
                        run_one(self.store, configuration, claim(self.store, identity))
                        if mode == 'local':
                            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'finalizing')
                            run_one(self.store, configuration, claim(self.store, identity, local_manifest=True))
                        self.assertEqual(request.call_count, 1)
                        ks3.assert_not_called()

                    saved = self.client.get(f'/api/jobs/{identity}').json
                    with self.store.connect() as db:
                        row = db.execute(select(dataset_objects).where(dataset_objects.c.job_id == identity)).mappings().one()
                        receipts = db.execute(select(dataset_delivery_receipts.c.size).where(
                            dataset_delivery_receipts.c.object_seq == row['seq'])).scalars().all()
                    if payload == expected:
                        self.assertEqual((saved['state'], saved['completed_bytes'], receipts), ('complete', 4, [4]))
                    else:
                        self.assertEqual((saved['state'], saved['completed_bytes'], receipts), ('failed', 0, []))
                        self.assertIn('MD5' if len(payload) == len(expected) else '超过预期', row['error'])
                    self.assertFalse(any((self.store.directory / 'test-downloads').glob('*/payload')))
                    delivery = target / 'customer' / 'nemoarchive' / 'data.nemoarchive.org'
                    output = delivery / 'collection' / 'subfolder' / filename
                    if mode == 'test':
                        copy = target / 'customer' / 'test-datasets' / identity / output.relative_to(target / 'customer')
                        if payload == expected:
                            self.assertEqual(copy.read_bytes(), b'')
                        else:
                            self.assertFalse(copy.exists())
                    if mode == 'local':
                        self.assertEqual(output.read_bytes(), expected)
                        manifest = delivery / 'metadatas.jsonl'
                        record = json.loads(manifest.read_text(encoding='utf-8'))
                        self.assertEqual(record, dict(_timestamp=record['_timestamp'], filename=filename,
                            last_modified='2021-03-19 09:42', size_byte='4',
                            web_file_path=nemo.DIRECTORY + item['path'], os_file_path=str(output), status='成功'))
                        partial = output.with_name(f'.frameflow-{identity}-ijklmnop.partial')
                        partial.write_bytes(b'incomplete')
                        clear_local_partials(self.store, job, delivery)
                        self.assertFalse(partial.exists())
                        self.assertEqual(output.read_bytes(), expected)
                    else:
                        self.assertFalse((delivery / 'collection' / 'subfolder' / filename).exists())

    def test_nemo_ks3_uses_fixed_prefix_and_deduplicates_directory_and_portal(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        data = dict(source_type='nemo', customer='Fixture', name='NeMO', storage=dict(
            storage_mode='ks3', ks3_endpoint='ks3-cn-beijing.ksyuncs.com', ks3_region='BEIJING',
            ks3_bucket='fixture-bucket', ks3_prefix='ignored', ks3_access_key_id='fixture-key',
            ks3_access_key_secret='fixture-secret'))
        runtime = {'disk_min_free_gb': 0, 'disk_resume_free_gb': 0, 'min_free_gb': 0}
        configuration = lambda: (runtime, self.root)
        filename = 'file name.txt'
        relative = 'biccn/project/source/' + filename
        url = nemo.DIRECTORY + relative.replace(' ', '%20')
        expected = b'data'
        md5 = hashlib.md5(expected, usedforsecurity=False).hexdigest()
        uploaded = {}
        manifest = 'nemoarchive/data.nemoarchive.org/metadatas.jsonl'
        manifest_attempts = []

        def write(client, bucket, key, path, size, guard, metadata, content_type, *, track=None):
            self.assertEqual(bucket, 'fixture-bucket')
            if key == manifest:
                manifest_attempts.append(key)
                if len(manifest_attempts) == 1:
                    raise OSError('temporary upload failure')
            uploaded[key] = (path.read_bytes(), metadata)

        def head(client, bucket, key):
            if key in uploaded:
                payload, metadata = uploaded[key]
                return dict(ContentLength=len(payload), Metadata=metadata)

        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=data, headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            started = start_dataset(self, identity, self.headers)
            self.assertEqual(started.status_code, 200, started.json)
            job = dict(id=identity)
            directory_item = nemo._item(job, dict(size=1024, last_modified='2021-03-19 09:42'), url, size_estimated=True)
            portal = dict(size=4, md5=md5, gs_path='gs://nemo-public/biccn_unbundled/project/source/' + filename)
            portal_item = nemo._item(job, portal, nemo._source_url(portal))
            missing = nemo._item(job, dict(size=1024, md5=md5), nemo.DIRECTORY + 'biccn/missing.txt', size_estimated=True)
            ok_response = Mock(status_code=200)
            ok_response.raw.stream.return_value = [expected]
            bad_response = Mock(status_code=200)
            bad_response.raw.stream.return_value = [b'bad!']
            with (patch('webapp.tasks.datasets.sources.nemo_http.page', side_effect=[
                      ([directory_item], '{"queue":["next"]}'), ([portal_item, portal_item, missing], None)]),
                  patch('webapp.tasks.datasets.sources.nemo_http.requests.get', side_effect=[nullcontext(ok_response), nullcontext(bad_response),
                                                                        nullcontext(ok_response)]) as get,
                  patch('webapp.tasks.storage.ks3.open_ks3', return_value=Mock()) as open_client,
                  patch('webapp.tasks.storage.ks3.head', side_effect=head),
                  patch('webapp.tasks.storage.ks3.write_file', side_effect=write)):
                for _ in range(5):
                    run_one(self.store, configuration, claim(self.store, identity))
                self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'finalizing')
                with self.store.connect() as db:
                    db.execute(dataset_jobs.update().where(dataset_jobs.c.id == identity).values(scan_until=0))
                manifest_work = claim(self.store, identity)
                paused = workbench_action(self, identity, 'pause', self.headers)
                self.assertEqual(paused.status_code, 200, paused.json)
                run_one(self.store, configuration, manifest_work)
                self.assertEqual(get.call_count, 2)
                self.assertEqual(manifest_attempts, [manifest, manifest])
                saved = self.client.get(f'/api/jobs/{identity}').json
                self.assertEqual((saved['state'], saved['total'], saved['completed'], saved['failed']), ('failed', 2, 1, 1))
                records = [json.loads(line) for line in uploaded[manifest][0].splitlines()]
                self.assertEqual([record['status'] for record in records], ['成功', '失败'])
                workbench = '/api/jobs/workbench'
                retry = self.client.post(workbench, json={'action': 'retry', 'job_id': identity}, headers=self.headers)
                self.assertEqual(retry.status_code, 200, retry.json)
                self.assertIsNone(claim(self.store, identity))
                start = self.client.post(workbench, json={'action': 'start', 'job_id': identity}, headers=self.headers)
                self.assertEqual(start.status_code, 200, start.json)
                run_one(self.store, configuration, claim(self.store, identity))
                run_one(self.store, configuration, claim(self.store, identity))
                done = self.client.get(f'/api/jobs/{identity}').json
                self.assertEqual((done['state'], done['total_bytes'], done['completed_bytes']), ('complete', 8, 8))
                self.assertTrue(open_client.call_args.kwargs['overwrite'])
                self.assertEqual(get.call_count, 3)
        key = 'nemoarchive/data.nemoarchive.org/' + relative
        self.assertEqual(set(uploaded), {key, 'nemoarchive/data.nemoarchive.org/biccn/missing.txt', manifest})
        self.assertEqual(uploaded[key][0], expected)
        records = [json.loads(line) for line in uploaded[manifest][0].splitlines()]
        self.assertEqual([record['status'] for record in records], ['成功', '成功'])
        self.assertEqual(records[0]['os_file_path'], 'ks3://fixture-bucket/' + key)
        self.assertEqual(records[0]['web_file_path'], url)

    def test_workbench_log_reports_only_active_proxy_node_names(self):
        self.store.progress_cache.publish_dataset_activity('local', {
            'first': {'state': 'downloading', 'connection': {'mode': 'clash', 'node': '节点 A'}},
            'second': {'state': 'testing', 'connection': {'mode': 'clash', 'node': '节点 A'}},
            'third': {'state': 'downloading', 'connection': {'mode': 'direct', 'node': None}},
            'old': {'state': 'downloading', 'connection': {
                'mode': 'manual', 'node': None, 'proxy': 'http://user:secret@example.org:8888'}},
        })
        response = self.client.get('/api/disk/logs?view=workbench')
        self.assertEqual(response.status_code, 200)
        connection = response.json['connection']
        self.assertEqual(connection['active_files'], 4)
        self.assertEqual(connection['routes'], [
            {'mode': 'clash', 'node': '节点 A', 'files': 2},
            {'mode': 'direct', 'node': None, 'files': 1},
            {'mode': 'manual', 'node': None, 'files': 1},
        ])
        self.assertNotIn('proxy', response.get_data(as_text=True))
        self.assertNotIn('secret', response.get_data(as_text=True))

    def test_nemo_directory_preserves_paths_and_uses_rounded_sizes_without_probes(self):
        from webapp.tasks.datasets.external_log import collect
        from webapp.tasks.datasets.sources import nemo_http as nemo

        base = nemo.DIRECTORY + 'collection/project/'
        listing = SimpleNamespace(status_code=200, text='''<h1>Index of /collection/project</h1><table>
          <tr><td><a href="../">Parent Directory</a></td></tr>
          <tr><td><a href="child/">child/</a></td></tr>
          <tr><td><a href="file%20name.txt">file name.txt</a></td>
          <td align="right">2021-03-19 09:42</td><td align="right">1.2K</td></tr>
          <tr><th><hr></th></tr>
        </table></body></html>''')
        log = self.store.workbench_log
        with (patch.object(nemo.requests, 'head') as head,
              patch.object(nemo.requests, 'get', return_value=listing) as get,
              collect(None, publish=log.write, count_result=log.count_result)):
            entries, cursor = nemo.directory_page(dict(id='fixture', cursor=json.dumps({'queue': [base]})))
        self.assertEqual(json.loads(cursor), {'queue': [base + 'child/']})
        self.assertEqual([(row['path'], row['size']) for row in entries], [('collection/project/file name.txt', 1228)])
        self.assertEqual(json.loads(entries[0]['source_meta'])['last_modified'], '2021-03-19 09:42')
        self.assertTrue(json.loads(entries[0]['source_meta'])['size_estimated'])
        head.assert_not_called()
        get.assert_called_once_with(base, timeout=(10, 60), headers=nemo.BROWSER_HEADERS)
        runtime = self.client.get('/api/disk/logs?view=workbench').json
        self.assertIn('【扫描目录】请求成功（HTTP 200）', runtime['text'])
        self.assertEqual(runtime['request_stats'][0]['success'], 1)

    def test_nemo_directory_rejects_truncated_index_and_invalid_table_entries(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        start = '<h1>Index of /pending</h1><table>'
        finish = '<tr><th><hr></th></tr></table></body></html>'
        valid = '<tr><td><a href="sample.txt">sample.txt</a></td></tr>'
        job = dict(id='fixture', cursor=json.dumps({'queue': [nemo.DIRECTORY + 'pending/']}))
        for body in (start + valid, '<table>' + valid + finish, start + '<tr><td>sample.txt</td></tr>' + finish,
                     start.replace('pending', 'other') + valid + finish, start + '<tr>invalid</tr>' + finish,
                     start + valid.replace('</td>', '<a href="other">other</a></td>') + finish):
            with (self.subTest(body=body), patch.object(nemo, '_request', return_value=SimpleNamespace(text=body)),
                  self.assertRaises(nemo.NemoError) as error):
                nemo.directory_page(job)
            self.assertTrue(error.exception.retry)
        redirected = SimpleNamespace(text=start + valid + finish, url=nemo.DIRECTORY)
        with patch.object(nemo, '_request', return_value=redirected), self.assertRaisesRegex(nemo.NemoError, '其他地址'):
            nemo.directory_page(job)

    def test_nemo_portal_download_backs_off_on_rate_limit_without_extra_request(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        meta = dict(size=4, gs_path='gs://nemo-public/biccn_unbundled/project/source.txt')
        url = nemo._source_url(meta)
        item = nemo._item({'id': 'fixture'}, meta, url)
        response = Mock(status_code=429, headers={})
        with (patch.object(nemo.requests, 'head') as head,
              patch.object(nemo.requests, 'get', return_value=nullcontext(response)) as request,
              self.assertRaises(nemo.NemoRateLimited) as raised):
            nemo.download(item, self.root / 'file.txt', Mock())
        self.assertEqual(raised.exception.retry_after, 45)
        head.assert_not_called()
        request.assert_called_once_with(url, headers=nemo._source_headers(url, identity=True),
                                        stream=True, timeout=(10, 60))

    def test_nemo_estimated_size_requires_length_or_source_checksum(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        payload = b'data'
        url = nemo.DIRECTORY + 'file.tgz'
        target = self.root / 'file.tgz'
        response = Mock(status_code=200, headers={})
        response.raw.stream.return_value = [payload]
        with patch.object(nemo.requests, 'get', return_value=nullcontext(response)):
            item = nemo._item({'id': 'fixture'}, {'size': 1024}, url, size_estimated=True)
            with self.assertRaisesRegex(nemo.NemoError, '缺少精确大小和源站 MD5'):
                nemo.download(item, target, Mock())
            response.raw.stream.assert_not_called()
            digest = hashlib.md5(payload, usedforsecurity=False).hexdigest()
            item = nemo._item({'id': 'fixture'}, {'size': 1024, 'md5': digest}, url, size_estimated=True)
            budget = Mock()
            nemo.download(item, target, Mock(), check_size=budget)
            budget.assert_called_once_with(len(payload))
            self.assertEqual((item['size'], item['verified_size']), (len(payload), len(payload)))

    def test_nemo_scan_respects_retry_after_and_preserves_directory_cursor(self):
        from email.utils import formatdate
        from time import time
        from webapp.tasks.datasets.sources import nemo_http as nemo

        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=dict(source_type='nemo', name='Scan retry', customer='Fixture',
                storage=dict(storage_mode='test')), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            scan, _, owner = claim(self.store, identity)
            cursor = json.dumps({'queue': [nemo.DIRECTORY + 'pending/']})
            save_page(self.store, scan, owner, [], cursor)
            before = time()
            response = Mock(status_code=429, headers={'Retry-After': formatdate(before + 180, usegmt=True)})
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            with (patch.object(nemo.requests, 'get', return_value=response) as request,
                  patch.object(nemo.requests, 'head') as head):
                run_one(self.store, lambda: ({}, self.root), claim(self.store, identity))
                request.assert_called_once()
                head.assert_not_called()
            saved = self.client.get(f'/api/jobs/{identity}').json
            self.assertEqual(saved['state'], 'scanning')
            self.assertIn('HTTP 429', saved['error'])
            self.assertIn('读取目录列表', saved['error'])
            log = self.client.get('/api/disk/logs?view=workbench').json['text']
            self.assertIn('【扫描目录】发起请求', log)
            self.assertIn('【扫描目录】请求失败（HTTP 429）', log)
            self.assertIn(nemo.DIRECTORY + 'pending/', log)
            self.assertGreaterEqual(saved['scan_retry_at'], before + 175)
            with self.store.connect() as db:
                self.assertEqual(db.execute(select(dataset_jobs.c.cursor).where(dataset_jobs.c.id == identity))
                                 .scalar_one(), cursor)
            self.assertIsNone(claim(self.store, identity))

    def test_nemo_rate_limit_defers_other_requests_to_same_host(self):
        from requests import Response
        from webapp.tasks.datasets.activity import FileActivity
        from webapp.tasks.datasets.external_log import collect
        from webapp.tasks.datasets.sources import nemo_http as nemo
        from webapp.tasks.datasets.transfer import nemo_proxy_ready

        pacing = nemo.SourcePacing()
        pacing.configure(0, 0, True)
        token = nemo.source_pacing.set(pacing)
        try:
            with patch.object(nemo.time, 'monotonic', return_value=100) as clock:
                response = Response()
                response.status_code = 429
                response.headers['Retry-After'] = '30'
                response._content_consumed = True
                with patch.object(nemo.requests, 'get', return_value=response) as request:
                    with self.assertRaisesRegex(nemo.NemoRateLimited, '读取目录列表'):
                        nemo._request(nemo.DIRECTORY)
                    self.assertTrue(pacing.directory_waiting())
                    nemo._http_error(response, nemo.DIRECTORY, '并发文件请求')
                    clash = Mock()
                    clash.rotate_nemo_after_limit.return_value = ('节点 A', '节点 B')
                    config, publish = {'proxy_mode': 'clash'}, Mock()
                    self.assertFalse(nemo_proxy_ready(pacing, config, clash, {'active'}, publish))
                    clash.rotate_nemo_after_limit.assert_not_called()
                    self.assertTrue(nemo_proxy_ready(pacing, config, clash, set(), publish))
                    self.assertIn('【代理轮换】', publish.call_args.kwargs['message'])
                    activity = FileActivity()
                    request_log = Mock()
                    with collect(activity, publish=request_log), self.assertRaisesRegex(nemo.NemoRateLimited, '下载文件') as rejected:
                        item = nemo._item({'id': 'fixture'}, {'size': 4}, nemo.DIRECTORY + 'file.tgz')
                        nemo.download(item, self.root / 'file.tgz', Mock())
                    self.assertEqual(rejected.exception.retry_after, 30)
                    blocked = activity.snapshot()['logs'][-1]
                    self.assertIn('未发出请求', blocked['message'])
                    self.assertIn('剩余冷却（秒）：30', blocked['details'])
                    request.assert_called_once()
                    request_log.assert_not_called()
                    self.assertTrue(nemo_proxy_ready(pacing, config, clash, set(), publish))
                    clash.rotate_nemo_after_limit.assert_called_once()
                    pacing.wait(nemo.PORTAL, '读取 Portal 清单')
                    clock.return_value = 130
                    self.assertFalse(pacing.directory_waiting())
                    pacing.wait(nemo.DIRECTORY, '读取目录列表')
                    clock.return_value = 134
                    with patch.object(nemo.time, 'sleep', side_effect=AssertionError('预计允许下一次请求')):
                        pacing.wait(nemo.DIRECTORY, '读取目录列表')
        finally:
            nemo.source_pacing.reset(token)

    def test_nemo_pending_request_uses_new_interval_after_save(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        pacing = nemo.SourcePacing()
        pacing.configure(1000, 1000, True)
        with patch.object(nemo.time, 'monotonic', return_value=100) as clock:
            def advance(delay):
                clock.return_value += delay
                pacing.configure(500, 500, True)

            with patch.object(nemo.time, 'sleep', side_effect=advance):
                pacing.wait(nemo.DIRECTORY, '读取目录列表')
                self.assertEqual(clock.return_value, 100.5)

    def test_nemo_concurrent_requests_share_one_sample_per_dispatch(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        pacing = nemo.SourcePacing()
        pacing.configure(500, 1000, True)
        url = nemo.DIRECTORY + 'file.tgz'
        with (patch.object(nemo.time, 'monotonic', return_value=100) as clock,
              patch.object(nemo, 'randint', side_effect=(500, 1000)) as random_wait):
            second_waiting = False

            def advance(delay):
                nonlocal second_waiting
                if not second_waiting:
                    second_waiting = True
                    pacing.wait(url, '下载文件正文')
                    self.assertEqual(clock.return_value, 100.5)
                    return
                clock.return_value += delay

            with patch.object(nemo.time, 'sleep', side_effect=advance):
                pacing.wait(nemo.DIRECTORY, '读取目录列表')
            self.assertEqual(clock.return_value, 101.5)
            self.assertEqual([entry.args for entry in random_wait.call_args_list], [(500, 1000), (500, 1000)])

    def test_nemo_disabling_rate_limit_wait_keeps_retry_after_and_scan_source(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        pacing = nemo.SourcePacing()
        limited = Mock(status_code=429, headers={})
        token = nemo.source_pacing.set(pacing)
        try:
            with (patch.object(nemo.time, 'monotonic', return_value=100) as clock,
                  patch.object(nemo, 'randint') as random_wait):
                self.assertEqual(pacing.limit(nemo.DIRECTORY, 12), 12)
                pacing.configure(500, 1000, False)
                self.assertTrue(pacing.directory_waiting())
                clock.return_value = 112
                failure = nemo._http_error(limited, nemo.DIRECTORY, '读取目录列表')
                self.assertEqual(failure.retry_after, 45)
                self.assertTrue(pacing.directory_waiting())
                with (patch.object(nemo, 'directory_page', side_effect=failure),
                      patch.object(nemo, 'portal_page') as portal,
                      self.assertRaises(nemo.NemoRateLimited)):
                    nemo.page({'cursor': None})
                portal.assert_not_called()
                clock.return_value = 113
                self.assertEqual(nemo._http_error(limited, nemo.DIRECTORY, '读取目录列表').retry_after, 44)
                clock.return_value = 157
                pacing.wait(nemo.DIRECTORY, '读取目录列表')
                limited.headers['Retry-After'] = '5'
                self.assertEqual(nemo._http_error(limited, nemo.DIRECTORY, '读取目录列表').retry_after, 5)
                self.assertTrue(pacing.directory_waiting())

                pacing.configure(500, 1000, False, retry_after_enabled=False)
                self.assertTrue(pacing.directory_waiting())
                clock.return_value = 162
                limited.headers['Retry-After'] = '180'
                pacing.rotation_pending.clear()
                failure = nemo._http_error(limited, nemo.DIRECTORY + 'file.tgz', '下载文件正文')
                self.assertEqual(failure.retry_after, 45)
                self.assertTrue(pacing.rotation_pending.is_set())
                clock.return_value = 163
                self.assertEqual(nemo._http_error(limited, nemo.DIRECTORY, '读取目录列表').retry_after, 44)
                clock.return_value = 207
                pacing.configure(500, 1000, False, retry_after_enabled=True)
                self.assertEqual(nemo._http_error(limited, nemo.DIRECTORY, '读取目录列表').retry_after, 180)
                random_wait.assert_not_called()
        finally:
            nemo.source_pacing.reset(token)

    def test_nemo_scan_and_file_retry_use_rate_limit_delay(self):
        from webapp.tasks.datasets import transfer
        from webapp.tasks.datasets.sources import nemo_http as nemo

        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=dict(source_type='nemo', name='Rate limit', customer='Fixture',
                storage=dict(storage_mode='test')), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            with patch.object(transfer, 'clock', return_value=1000):
                scan, _, owner = claim(self.store, identity)
                item = nemo._item(scan, {'size': 4}, nemo.DIRECTORY + 'file.tgz')
                save_page(self.store, scan, owner, [item], json.dumps({'queue': [nemo.DIRECTORY + 'pending/']}))
                with self.store.connect() as db:
                    db.execute(dataset_objects.update().where(dataset_objects.c.job_id == identity).values(attempts=4))
                scan_work = claim(self.store, identity, scan=True)
                file_work = claim(self.store, identity, scan=False)
                rate_limited = nemo.NemoRateLimited('HTTP 429', retry_after=30)
                settle(self.store, *scan_work, rate_limited)
                settle(self.store, *file_work, rate_limited)
                self.assertIsNone(claim(self.store, identity))
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['scan_retry_at'], 1030)
            queued = self.client.get(f'{endpoint}/{identity}/objects?state=queued').json['items']
            self.assertEqual((queued[0]['retry_at'], queued[0]['attempts']), (1030, 4))

    def test_nemo_millisecond_pacing_and_zero_preserve_source_cooldown(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        pacing = nemo.SourcePacing()
        url = nemo.DIRECTORY + 'file.tgz'
        with patch.object(nemo.time, 'monotonic', return_value=100) as clock:
            def advance(delay):
                clock.return_value += delay

            with patch.object(nemo.time, 'sleep', side_effect=advance) as sleep:
                pacing.configure(1, 1, True)
                pacing.wait(nemo.DIRECTORY, '读取目录列表')
                pacing.wait(url, '下载文件正文')
                self.assertEqual(sleep.call_count, 2)
                self.assertAlmostEqual(clock.return_value, 100.002)
                pacing.limit(url, 30)
                pacing.configure(0, 0, True)
                with self.assertRaises(nemo.NemoRateLimited):
                    pacing.wait(url, '下载文件正文')
                clock.return_value += 30
                sleep.reset_mock()
                pacing.wait(nemo.DIRECTORY, '读取目录列表')
                pacing.wait(url, '下载文件正文')
                sleep.assert_not_called()

    def test_nemo_download_distinguishes_terminal_http_errors_and_short_transfers(self):
        from webapp.tasks.datasets.activity import FileActivity
        from webapp.tasks.datasets.external_log import collect
        from webapp.tasks.datasets.sources import nemo_http as nemo

        item = nemo._item({'id': 'fixture'}, {'size': 4}, nemo.DIRECTORY + 'file.tgz')
        target = self.root / 'file.tgz'
        for status, retry, reason in ((403, False, '拒绝访问'), (404, False, '资源不存在'),
                                       (503, True, '暂时无法响应'), (200, True, '传输提前结束')):
            with self.subTest(status=status):
                response = Mock(status_code=status, headers={})
                response.raw.stream.return_value = [b'ab']
                activity = FileActivity()
                with (collect(activity), patch.object(nemo.requests, 'get', return_value=nullcontext(response)),
                      self.assertRaisesRegex(nemo.NemoError, reason) as failed):
                    nemo.download(item, target, Mock())
                self.assertEqual(failed.exception.retry, retry)
                if status != 200:
                    response.raw.stream.assert_not_called()
                else:
                    failure = activity.snapshot()['logs'][-1]
                    self.assertEqual(failure['message'], '下载文件：文件校验失败（HTTP 200）')
                    for detail in ('已接收字节：2', '预期大小（字节）：4', '传输提前结束', '核验正文大小和 MD5'):
                        self.assertIn(detail, failure['details'])

    def test_nemo_preserves_original_gzip_bytes(self):
        from io import BytesIO
        from requests import Response
        from urllib3.response import HTTPResponse
        from webapp.tasks.datasets.sources import nemo_http as nemo

        original = gzip.compress(b'fixture' * 100)
        digest = hashlib.md5(original, usedforsecurity=False).hexdigest()
        url = nemo.DIRECTORY + 'fixture/sample.RDS'
        target = self.root / 'sample.RDS'
        item = nemo._item({'id': 'fixture'}, {'size': len(original), 'md5': digest}, url)
        response = Response()
        response.status_code = 200
        response.raw = HTTPResponse(body=BytesIO(original), preload_content=False,
                                    headers={'Content-Encoding': 'x-gzip', 'Content-Length': str(len(original))})
        with patch('webapp.tasks.datasets.sources.nemo_http.requests.get', return_value=response) as request:
            self.assertEqual(nemo.download(item, target, Mock()), url)
        headers = request.call_args.kwargs['headers']
        self.assertIn('Chrome/', headers['User-Agent'])
        self.assertIn('text/html', headers['Accept'])
        self.assertEqual(headers['Accept-Encoding'], 'identity')
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(item['verified_md5'], digest)

    def test_nemo_portal_scan_keeps_cursor_until_every_path_is_mapped(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo

        job = {'id': 'fixture'}
        known = {'file.file_id': 'nemo:alc-a', 'file.size': 5,
                 'file.gs': 'gs://nemo-public/biccn_unbundled/grant/sample.txt'}
        missing = {'file.file_id': 'nemo:alc-b', 'file.size': 5}
        first = Mock()
        first.json.return_value = {'data': {'hits': [known], 'pagination': {'total': 2}}}
        second = Mock()
        second.json.return_value = {'data': {'hits': [missing], 'pagination': {'total': 1}}}
        third = Mock()
        third.json.return_value = {'data': {'hits': [{**missing,
            'file.gs': 'gs://nemo-public/biccn_unbundled/grant/recovered.txt'}], 'pagination': {'total': 1}}}
        with patch.object(nemo, '_request', side_effect=[first, second, third]) as request:
            entries, cursor = nemo.portal_page(job)
            self.assertEqual([entry['path'] for entry in entries], ['biccn/grant/sample.txt'])
            self.assertFalse(json.loads(cursor)['done'])
            with self.assertRaisesRegex(nemo.NemoError, 'nemo:alc-b') as failure:
                nemo.portal_page({**job, 'cursor': cursor})
            self.assertFalse(failure.exception.retry)
            entries, cursor = nemo.portal_page({**job, 'cursor': cursor})
            self.assertEqual([entry['path'] for entry in entries], ['biccn/grant/recovered.txt'])
            self.assertTrue(json.loads(cursor)['done'])
            filters = parse_qs(urlsplit(request.call_args.args[0]).query)['filters'][0]
            self.assertEqual(json.loads(filters)['content']['value'], 'nemo:alc-a')

    def test_nemo_portal_candidate_uses_the_body_request_to_confirm_original_path(self):
        from webapp.tasks.datasets.activity import FileActivity
        from webapp.tasks.datasets.external_log import collect
        from webapp.tasks.datasets.sources import nemo_http as nemo

        meta = dict(size=4, gs_path='gs://nemo-public/biccn_unbundled/project/source.txt')
        url = nemo._source_url(meta)
        target = self.root / 'source.txt'
        item = nemo._item({'id': 'fixture'}, meta, url)
        missing = Mock(status_code=404, headers={})
        with (patch.object(nemo.requests, 'head') as head,
              patch.object(nemo.requests, 'get', return_value=nullcontext(missing)) as request,
              self.assertRaisesRegex(nemo.NemoError, '没有可确认的方案二原始路径')):
            nemo.download(item, target, Mock())
        head.assert_not_called()
        request.assert_called_once()
        self.assertTrue(json.loads(item['source_meta'])['portal_candidate'])
        self.assertFalse(target.exists())

        for length in ({'Content-Length': '4'}, {}):
            with self.subTest(headers=length):
                item = nemo._item({'id': 'fixture'}, meta, url)
                activity = FileActivity()
                response = Mock(status_code=200, headers={**length, 'Last-Modified': 'Fri, 19 Mar 2021 09:42:00 GMT'})
                response.raw.stream.return_value = [b'data']
                with (collect(activity), patch.object(nemo.requests, 'head') as head,
                      patch.object(nemo.requests, 'get', return_value=nullcontext(response)) as request):
                    self.assertEqual(nemo.download(item, target, Mock()), url)
                head.assert_not_called()
                request.assert_called_once_with(url, headers=nemo._source_headers(url, identity=True),
                                                stream=True, timeout=(10, 60))
                self.assertEqual(target.read_bytes(), b'data')
                settled = json.loads(item['source_meta'])
                self.assertFalse(settled['portal_candidate'])
                self.assertEqual(settled['last_modified'], '2021-03-19 09:42')
                self.assertIn('请求方法：GET', activity.snapshot()['logs'][-1]['details'])

    def test_delete_draft_only_removes_the_confirmed_task(self):
        data = dict(source='nvidia/fixture', customer='Fixture', name='Same name', storage={'storage_mode': 'test'})
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            first, second = [self.client.post('/api/jobs/datasets', json=data, headers=self.headers) for _ in range(2)]
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        identity = first.json['id']
        endpoint = f'/api/jobs/datasets/{identity}'
        detail = f'/api/jobs/{identity}'
        response = self.client.post(endpoint + '/control', headers=self.headers,
                                    json={'action': 'delete', 'confirmation': 'Wrong name'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.assertEqual(self.client.get(endpoint + '/objects').status_code, 200)
        selection = '/api/jobs/workbench/selection'
        choice = {'job_id': identity, 'expected_job_id': None}
        self.assertEqual(self.client.put(selection, headers=self.headers, json=choice).status_code, 200)
        response = self.client.post(endpoint + '/control', headers=self.headers,
                                    json={'action': 'delete', 'confirmation': data['name']})
        self.assertEqual(response.status_code, 200, response.json)
        for url in (detail, endpoint + '/objects'):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertEqual(self.client.post(endpoint + '/control', headers=self.headers,
                                         json={'action': 'start'}).status_code, 404)
        self.assertEqual(self.client.put(selection, headers=self.headers, json=choice).status_code, 400)
        items = self.client.get('/api/jobs/catalog').json['items']
        self.assertEqual([item['id'] for item in items], [second.json['id']])
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(dataset_jobs.c.id).where(dataset_jobs.c.id == identity)).scalar())
            self.assertIsNone(db.execute(select(dataset_job_profiles.c.job_id)
                .where(dataset_job_profiles.c.job_id == identity)).scalar())
            self.assertIsNone(db.execute(select(batches.c.id).where(batches.c.id == identity)).scalar())

    def test_delete_large_manifest_defers_bounded_cleanup(self):
        data = dict(source_type='nemo', customer='Fixture', name='Large manifest', storage={'storage_mode': 'test'})
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=data, headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        identity = created.json['id']
        another = 'f' * 32
        with self.store.connect() as db:
            db.execute(dataset_jobs.update().where(dataset_jobs.c.id == identity).values(state='failed', total=5))
            db.execute(dataset_objects.insert(), [object_row(identity, number) for number in range(5)]
                       + [object_row(another, 0)])
            sequenced = db.execute(select(dataset_objects.c.seq)).scalars().all()
            db.execute(dataset_file_runs.insert(), [dict(object_seq=seq, started_at=1, finished_at=2, logs='[]')
                                                     for seq in sequenced])

        response = self.client.post(f'/api/jobs/datasets/{identity}/control', headers=self.headers,
                                    json={'action': 'delete', 'confirmation': data['name']})
        self.assertEqual(response.status_code, 202, response.json)
        self.assertTrue(response.json['cleanup_pending'])
        self.assertEqual(self.client.get(f'/api/jobs/{identity}').status_code, 404)

        def progress():
            # 清理区独立于列表筛选。搜索、翻页和切换归档范围不能让未完成的任务消失。
            catalog = self.client.get('/api/jobs/catalog?q=unrelated&lifecycle=archived').json
            self.assertEqual(catalog['items'], [])
            return catalog['cleanup']

        self.assertEqual((progress()[0]['id'], progress()[0]['files_removed'], progress()[0]['total']),
                         (identity, 0, 5))

        def remaining():
            with self.store.connect() as db:
                objects = len(db.execute(select(dataset_objects.c.seq).where(
                    dataset_objects.c.job_id == identity)).all())
                runs = len(db.execute(select(dataset_file_runs.c.object_seq)).all())
                self.assertEqual(runs, objects + 1)
                return objects

        self.assertEqual(remaining(), 5)
        config = lambda: ({}, self.root)
        with patch('webapp.tasks.datasets.cleanup.PURGE_BATCH_SIZE', 2):
            for expected in (3, 1, 0):
                clean_next(self.store, config)
                self.assertEqual(remaining(), expected)
                if expected:
                    self.assertEqual(progress()[0]['files_removed'], 5 - expected)
                else:
                    self.assertEqual(progress(), [])
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(dataset_jobs.c.id).where(dataset_jobs.c.id == identity)).scalar())
            self.assertEqual(db.execute(select(dataset_objects.c.job_id)).scalar_one(), another)

    def test_cleanup_progress_includes_scan_history_after_files_are_gone(self):
        from webapp.tasks.datasets import nemo_scan

        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=dict(source_type='nemo', customer='Fixture',
                name='Scan cleanup', storage={'storage_mode': 'test'}), headers=self.headers)
        identity = created.json['id']
        with self.store.connect() as db:
            job = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == identity)).mappings().one()
            nemo_scan.begin(db, job, 1, 'initial', ['a/', 'b/', 'c/'])
        with patch('webapp.tasks.datasets.cleanup.PURGE_BATCH_SIZE', 2):
            response = self.client.post(f'/api/jobs/datasets/{identity}/control', headers=self.headers,
                json={'action': 'delete', 'confirmation': 'Scan cleanup'})
            self.assertEqual(response.status_code, 202)
            progress = self.client.get('/api/jobs/catalog').json['cleanup'][0]
            self.assertEqual((progress['total'], progress['scans_removed'], progress['scans_total']), (0, 2, 4))
            clean_next(self.store, lambda: ({}, self.root))
            self.assertEqual(self.client.get('/api/jobs/catalog').json['cleanup'], [])

    def test_delete_retries_only_recorded_multipart_uploads(self):
        name = 'Failed upload'
        runtime = lambda: ({'disk_min_free_gb': 0, 'disk_resume_free_gb': 0}, self.root)
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture', customer='Fixture',
                name=name, storage=TOS), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            job = dict(id=identity)
            track = lambda key, upload_id: track_upload(self.store, job, key, upload_id)
            with multipart('delivery/complete.tar', 'completed-upload', Mock(), track):
                pass
            with self.assertRaisesRegex(ConnectionError, 'transfer failed'):
                with multipart('delivery/pending.tar', 'pending-upload', Mock(side_effect=OSError), track):
                    raise ConnectionError('transfer failed')
            response = self.client.post(f'/api/jobs/datasets/{identity}/control', headers=self.headers,
                json={'action': 'delete', 'confirmation': name})
            self.assertEqual(response.status_code, 202, response.json)
            client = Mock()
            client.abort_multipart_upload.side_effect = OSError
            with patch('webapp.tasks.datasets.destinations.tos.tos_client', return_value=client):
                clean_next(self.store, runtime)
            progress = self.client.get('/api/jobs/catalog').json['cleanup'][0]
            self.assertEqual(progress['pending'], 1)
            self.assertGreater(progress['retry_at'], 0)
            self.assertNotIn('pending-upload', str(progress))
            with self.store.connect() as db:
                saved = db.execute(select(dataset_cleanup)).mappings().one()
                self.assertEqual((saved['object_key'], saved['upload_id']), ('delivery/pending.tar', 'pending-upload'))
                self.assertGreater(saved['retry_at'], 0)
                db.execute(dataset_cleanup.update().values(retry_at=0))
            client.abort_multipart_upload.reset_mock(side_effect=True)
            with patch('webapp.tasks.datasets.destinations.tos.tos_client', return_value=client):
                clean_next(self.store, runtime)
            client.abort_multipart_upload.assert_called_once_with('customer-bucket', 'delivery/pending.tar', 'pending-upload')
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(dataset_cleanup.c.id)).scalar())
            self.assertIsNone(db.execute(select(dataset_jobs.c.id)).scalar())

    def test_catalog_lists_both_types_and_workbench_switch_waits_for_active_files(self):
        from webapp.tasks.video.jobs import Jobs

        jobs = Jobs(self.store)
        youtube = jobs.create(dict(customer='共同客户', name='视频', urls='npNnbj46_ik'), {}, self.root)['id']
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            response = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='共同客户', name='数据集', storage={'storage_mode': 'test'}),
                headers=self.headers)
        self.assertEqual(response.status_code, 201, response.json)
        dataset = response.json['id']
        rows = self.client.get('/api/jobs/catalog', query_string={'q': '共同客户'}).json['items']
        self.assertEqual([(row['id'], row['task_type']) for row in rows],
                         [(dataset, 'huggingface'), (youtube, 'youtube')])
        for identity, source in ((dataset, 'huggingface'), (youtube, 'youtube')):
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['task_type'], source)
        self.assertEqual(self.client.get('/api/jobs/' + 'a' * 32).status_code, 404)
        preview = self.client.get('/api/jobs/workbench', query_string={'job_id': dataset, 'summary': '1'})
        self.assertEqual(preview.json['dataset']['id'], dataset)
        self.assertIsNone(claim(self.store, dataset))

        def action(name):
            return workbench_action(self, dataset, name, self.headers)

        def summary(preview):
            return self.client.get('/api/jobs/workbench', query_string={'job_id': preview, 'summary': '1'}).json

        jobs.control(youtube, 'start', {}, {'resume_system': True})
        self.assertEqual(summary(dataset)['selection_lock'], {'job_id': youtube, 'reason': 'active'})
        self.assertEqual(action('start').status_code, 409)
        self.assertEqual(choose_task(self, dataset, self.headers, youtube).status_code, 409)
        jobs.control(youtube, 'pause', {}, {})
        self.assertEqual(choose_task(self, dataset, self.headers, youtube).status_code, 200)
        self.assertEqual(action('start').status_code, 200)
        self.assertEqual(summary(youtube)['selection_lock'], {'job_id': dataset, 'reason': 'active'})
        scan, _, owner = claim(self.store, dataset)
        self.assertEqual(action('pause').status_code, 200)
        self.assertEqual(summary(youtube)['selection_lock'], {'job_id': dataset, 'reason': 'draining'})
        self.assertEqual(action('start').status_code, 200)
        save_page(self.store, scan, owner, [object_row(dataset, 1)], None)
        item = claim(self.store, dataset)
        self.assertEqual(action('pause').status_code, 200)
        from werkzeug.exceptions import Conflict
        with self.assertRaises(Conflict):
            jobs.control(youtube, 'start', {}, {'resume_system': True})
        self.assertEqual(summary(youtube)['selection_lock'], {'job_id': dataset, 'reason': 'draining'})
        settle(self.store, *item)
        self.assertIsNone(summary(youtube)['selection_lock'])
        jobs.control(youtube, 'start', {}, {'resume_system': True})

    def test_http_configuration_encrypted_then_explicitly_started(self):
        data = dict(source='https://huggingface.co/buckets/nvidia/human-1m-100k-oss',
                    customer='测试客户', name='数据集交付',
                    storage=TOS)
        url = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            rejected = self.client.post(url, json={**data, 'instances': ['forged']}, headers=self.headers)
            self.assertEqual(rejected.status_code, 400)
            created = self.client.post(url, json=data, headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        identity = created.json['id']
        catalog = '/api/jobs/catalog'
        listing = self.client.get(catalog)
        self.assertEqual(listing.json['items'][0]['state'], 'draft')
        self.assertNotIn('private-', listing.text)
        self.assertEqual(self.client.get(catalog, query_string={'q': '测试客户'}).json['items'][0]['id'], identity)
        self.assertEqual(self.client.get(catalog, query_string={'q': '其他客户'}).json['items'], [])
        self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['customer'], data['customer'])
        detail = self.client.get(f'/api/jobs/{identity}').json
        self.assertNotIn('parallel', detail)
        self.assertNotIn('instances', detail)
        self.assertEqual(self.client.get(f'{url}/instances').json['items'][0]['id'], 'local')
        with self.store.connect() as db:
            cipher = db.execute(select(dataset_jobs.c.secrets_ciphertext)).scalar_one()
        self.assertNotIn('private-', cipher)
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            edited = self.client.post(f'{url}/{identity}/control', json={
                'action': 'configure', 'customer': '更新客户', 'name': '更新任务',
            }, headers=self.headers)
            self.assertEqual(edited.status_code, 200, edited.json)
            invalid = self.client.post(f'{url}/{identity}/control', json={
                'action': 'configure', 'parallel': 4,
            }, headers=self.headers)
            self.assertEqual(invalid.status_code, 400, invalid.json)
        edited_job = self.client.get(f'/api/jobs/{identity}').json
        self.assertEqual((edited_job['customer'], edited_job['name']), ('更新客户', '更新任务'))
        self.assertIsNone(claim(self.store, identity))
        action = start_dataset(self, identity, self.headers)
        self.assertEqual(action.status_code, 200, action.json)
        scan, item, owner = claim(self.store, identity)
        self.assertIsNone(item)
        save_page(self.store, scan, owner, [object_row(identity, 1)], None)
        claimed = claim(self.store, identity)
        self.assertIsNotNone(claimed)
        settle(self.store, *claimed)
        result = self.client.get(f'/api/jobs/{identity}').json
        self.assertEqual((result['state'], result['completed'], result['completed_bytes']), ('complete', 1, 100))
        row = self.client.get(f'{url}/{identity}/objects?state=complete').json['items'][0]
        self.assertEqual(row['path'], 'data/1.tar')

    def test_pagination_rejects_off_origin_forwarding(self):
        job = {'source': 'nvidia/human-1m-100k-oss', 'cursor': None, 'id': 'test', 'prefix': ''}
        with patch('webapp.tasks.datasets.sources.huggingface.source_request', return_value=([], 'https://other.invalid/tree')):
            with self.assertRaisesRegex(TransferError, '分页'):
                source_page(job, 'fixture-token')

    def test_task_storage_mode_processes_entire_manifest_without_cloud_upload(self):
        data = dict(source='nvidia/fixture', customer='测试客户', name='测试处理',
                    storage={'storage_mode': 'test'})
        url = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(url, json=data, headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            job = self.client.get(f'/api/jobs/{identity}').json
            self.assertEqual((job['storage_mode'], job['bucket'], job['state']), ('test', '', 'draft'))
            path = f'{url}/{identity}/control'
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            change = self.client.post(path, json={**data, 'action': 'configure', 'storage': TOS}, headers=self.headers)
            self.assertEqual(change.status_code, 409)
            with patch('webapp.tasks.datasets.destinations.tos.tos_client') as tos, \
                 patch('webapp.tasks.datasets.sources.huggingface.source_page', side_effect=[
                    ([object_row(identity, 1, 2**20+1)], 'next'),
                    ([object_row(identity, 2, 100)], None),
                 ]), patch('webapp.tasks.datasets.sources.huggingface_ranges.verify_source') as verify, \
                 patch('webapp.disk_budget.DiskBudget') as disk:
                settings = lambda: ({}, self.root)
                run_one(self.store, settings, claim(self.store, identity))
                run_one(self.store, settings, claim(self.store, identity))
                run_one(self.store, settings, claim(self.store, identity))
                run_one(self.store, settings, claim(self.store, identity))
                self.assertEqual(verify.call_count, 2)
                disk.assert_not_called()
                tos.assert_not_called()
        result = self.client.get(f'/api/jobs/{identity}').json
        self.assertEqual((result['state'], result['total'], result['completed'], result['completed_bytes']),
                         ('complete', 2, 2, 2**20 + 101))
        saved_files = f'{url}/{identity}/saved-files'
        root = self.client.get(saved_files)
        self.assertEqual([(row['name'], row['kind']) for row in root.json['items']], [('data', 'directory')])
        directory = Path(root.json['root']) / 'data'
        for name in ('1.tar', '2.tar'):
            self.assertEqual((directory / name).read_bytes(), b'')

        unrelated = directory / 'unmanaged.tar'
        unrelated.write_bytes(b'real file')
        rows = self.client.get(saved_files, query_string={'directory': 'data'}).json['items']
        self.assertEqual([(row['name'], row['size']) for row in rows],
                         [('1.tar', 0), ('2.tar', 0), ('unmanaged.tar', 9)])
        self.assertEqual(self.client.get(saved_files, query_string={'directory': '../'}).status_code, 400)
        self.assertEqual(self.client.delete(saved_files, json={'path': 'data/1.tar'}).status_code, 403)
        for relative, status in [('data', 409), ('../other.tar', 400), ('data/1.tar', 200)]:
            response = self.client.delete(saved_files, json={'path': relative}, headers=self.headers)
            self.assertEqual(response.status_code, status, response.json)
        self.assertFalse((directory / '1.tar').exists())
        self.assertEqual(unrelated.read_bytes(), b'real file')
        self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['completed'], 2)

        deleted = self.client.post(path, json={'action': 'delete', 'confirmation': data['name']}, headers=self.headers)
        self.assertEqual(deleted.status_code, 202, deleted.json)
        clean_next(self.store, settings)
        self.assertEqual((directory / '2.tar').read_bytes(), b'')
        self.assertEqual(unrelated.read_bytes(), b'real file')

    def test_test_mode_falls_back_to_test_workspace_and_reclaims_it(self):
        from webapp.tasks.datasets.sources.huggingface import verify_source

        workspaces = []
        def download(job, item, token, path, *, received=None, guard=None):
            path.write_bytes(b'data')
            workspaces.append(path.parent)
        with patch('webapp.tasks.datasets.sources.huggingface_ranges.verify_source', side_effect=RangeUnavailable), \
             patch('webapp.tasks.datasets.sources.huggingface.download', side_effect=download):
            verify_source(self.store, lambda: ({'disk_min_free_gb': 0, 'disk_resume_free_gb': 0}, None),
                          {'id': 'a' * 32}, {'size': 4}, '', lambda: None)
        self.assertTrue(workspaces[0].is_relative_to(self.store.directory / 'test-downloads'))
        self.assertFalse(workspaces[0].exists())

    def test_local_dataset_publishes_into_the_selected_instance_directory(self):
        key = {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}
        target = self.root / 'dataset-output'
        with patch.dict(os.environ, key):
            response = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='测试客户', name='本地保存',
                storage=dict(storage_mode='local', path=str(target), dir='customer')), headers=self.headers)
            self.assertEqual(response.status_code, 201, response.json)
            identity = response.json['id']
            endpoint = '/api/jobs/datasets/' + identity
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            item = object_row(identity, 1, 4)
            settings = lambda: ({'disk_min_free_gb': 0, 'disk_resume_free_gb': 0, 'min_free_gb': 0}, self.root)
            with patch('webapp.tasks.datasets.sources.huggingface.source_page', return_value=([item], None)):
                run_one(self.store, settings, claim(self.store, identity))
            claimed = claim(self.store, identity)
            seq = claimed[1]['seq']
            log_url = f'{endpoint}/objects/{seq}/log'
            activity = FileActivity(claimed[1]['started_at'])

            def download(job, item, token, path, *, received, guard):
                self.store.progress_cache.publish_dataset_activity('local', {claimed[2]: activity.snapshot()})
                workbench = self.client.get('/api/workbench/dataset-files', query_string={'job_id': identity}).json['files'][0]
                detail = self.client.get(log_url).json
                self.assertTrue(detail['live'])
                self.assertEqual(detail['started_at'], workbench['started_at'])
                self.assertIsNone(detail['finished_at'])
                self.assertEqual(detail['logs'], workbench['logs'])
                path.write_bytes(b'data')

            with patch('webapp.tasks.datasets.sources.huggingface.download', side_effect=download) as source:
                run_one(self.store, settings, claimed, activity=activity)
                source.assert_called_once()
            self.assertEqual((target / 'customer' / 'huggingface' / identity / item['path']).read_bytes(), b'data')
            directory = target / 'customer' / 'huggingface' / identity
            (directory / 'subdir').mkdir()
            (directory / 'extra.txt').write_bytes(b'extra')
            (directory / '.frameflow-example1.partial').write_bytes(b'partial')
            files_url = endpoint + '/saved-files'
            with patch('webapp.tasks.datasets.saved_files.PAGE_SIZE', 2):
                first = self.client.get(files_url).json
                self.assertEqual(first['root'], str(directory))
                self.assertEqual((first['directories'], first['files']), (2, 2))
                self.assertEqual([row['name'] for row in first['items']], ['data', 'subdir'])
                second = self.client.get(files_url, query_string={'after': first['next_cursor']}).json
                self.assertEqual([row['name'] for row in second['items']], ['.frameflow-example1.partial', 'extra.txt'])
                self.assertFalse(second['items'][0]['actionable'])
            downloaded = self.client.get(files_url, query_string={'directory': 'data'}).json['items']
            self.assertEqual([(row['name'], row['size']) for row in downloaded], [('1.tar', 4)])
            found = self.client.get(files_url, query_string={'search': 'EXTRA'}).json['items']
            self.assertEqual([(row['name'], row['size']) for row in found], [('extra.txt', 5)])
            self.assertGreater(found[0]['modified_at'], 0)
            self.assertEqual(self.client.delete(files_url, json={'path': '.frameflow-example1.partial'},
                                                headers=self.headers).status_code, 409)
            self.assertEqual(self.client.delete(files_url, json={'path': item['path']},
                                                headers=self.headers).status_code, 200)
            self.assertFalse((directory / item['path']).exists())
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'complete')
            sample = activity.snapshot()
            self.store.progress_cache.publish_dataset_activity('local', {})
            detail = self.client.get(log_url).json
            self.assertFalse(detail['live'])
            self.assertEqual(detail['logs'][:-1], sample['logs'])
            self.assertIn('正在保存', detail['logs'][-3]['message'])
            self.assertEqual(detail['logs'][-1]['time'], detail['finished_at'])
            self.assertGreaterEqual(detail['finished_at'], detail['started_at'])
            rows = self.client.get(endpoint + '/objects?state=complete').json['items']
            self.assertEqual((rows[0]['started_at'], rows[0]['finished_at']), (detail['started_at'], detail['finished_at']))
            self.assertNotIn('logs', rows[0])
            self.assertEqual(self.client.get(f'/api/jobs/datasets/{"f" * 32}/objects/{seq}/log').status_code, 404)
            with self.store.connect() as db:
                db.execute(dataset_file_runs.delete().where(dataset_file_runs.c.object_seq == seq))
            legacy = self.client.get(log_url).json
            self.assertEqual((legacy['started_at'], legacy['finished_at'], legacy['logs']),
                             (None, detail['finished_at'], []))

    def test_saved_files_protects_shared_nemo_delivery_directory(self):
        endpoint = '/api/jobs/datasets'
        storage = dict(storage_mode='local', path=str(self.root / 'nemo-output'))
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            for name in ('Dataset A', 'Dataset B'):
                created = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture',
                    name=name, storage=storage), headers=self.headers)
                self.assertEqual(created.status_code, 201, created.json)
        url = f"{endpoint}/{created.json['id']}/saved-files"
        root = Path(storage['path']) / 'nemoarchive' / 'data.nemoarchive.org'
        root.mkdir(parents=True)
        target = root / 'metadatas.jsonl'
        target.write_bytes(b'{}\n')
        page = self.client.get(url).json
        self.assertTrue(page['shared'])
        self.assertEqual([(row['name'], row['size']) for row in page['items']], [(target.name, 3)])
        self.assertEqual(self.client.delete(url, json=dict(path=target.name), headers=self.headers).status_code, 409)
        self.assertTrue(target.is_file())

    def test_nemo_file_log_keeps_sanitized_http_failure_after_retry(self):
        from requests import Request, Response
        from webapp.tasks.datasets.sources import nemo_http as nemo

        runtime = {'min_free_gb': 0, 'disk_min_free_gb': 0, 'disk_resume_free_gb': 0}
        configuration = lambda: (runtime, self.root)
        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=dict(source_type='nemo', name='HTTP log', customer='Fixture',
                storage=dict(storage_mode='test')), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            scan, _, owner = claim(self.store, identity)
            url = nemo.DIRECTORY + 'nemo_release/nemo_v8.tgz'
            item = nemo._item(scan, {'size': 4}, url)
            save_page(self.store, scan, owner, [item], None)
            with self.store.connect() as db:
                db.execute(dataset_objects.update().where(dataset_objects.c.job_id == identity).values(attempts=4))
            work = claim(self.store, identity)
            seq = work[1]['seq']
            copied = self.client.get(f'{endpoint}/{identity}/objects/{seq}/url')
            self.assertEqual((copied.status_code, copied.json), (200, {'url': url}))
            self.assertIn('no-store', copied.headers['Cache-Control'])
            error = Response()
            error.status_code = 429
            error.reason = 'Too Many Requests'
            error.headers.update({'Content-Type': 'application/json', 'X-Request-ID': 'nemo-req-17', 'Retry-After': '180'})
            redirected = 'https://storage.googleapis.com/nemo-public/nemo_v8.tgz'
            error.url = redirected + '?limit=25&X-Amz-Signature=private-signature'
            error.request = Request('GET', error.url, headers={'Authorization': 'Bearer private-auth',
                'Cookie': 'fixture=private-cookie', 'Accept-Encoding': 'identity'}).prepare()
            error._content = b'{"code":"RateLimited","message":"Slow down, token=private-token"}'
            error._content_consumed = True
            with patch.object(nemo.requests, 'get', return_value=error):
                run_one(self.store, configuration, work)

            log_url = f'{endpoint}/{identity}/objects/{seq}/log'
            interim = self.client.get(log_url).json
            self.assertEqual(interim['state'], 'queued')
            self.assertEqual(interim['attempts'], 4)
            self.assertIn('HTTP 429', interim['error'])
            self.assertIn('下载文件正文', interim['error'])
            self.assertAlmostEqual(interim['retry_at'] - interim['finished_at'], 180, places=2)
            queued = self.client.get(f'{endpoint}/{identity}/objects?state=queued').json['items']
            self.assertEqual(queued[0]['retry_at'], interim['retry_at'])
            self.assertIsNone(claim(self.store, identity))
            detail = next(entry['details'] for entry in interim['logs'] if 'HTTP 429' in entry['message'])
            for expected in ('GET', 'data.nemoarchive.org', 'RateLimited', 'nemo-req-17', 'Retry-After', 'Slow down'):
                self.assertIn(expected, detail)
            log = self.client.get('/api/disk/logs?view=workbench').json['text']
            self.assertIn('【下载文件】发起请求', log)
            self.assertEqual(log.count('HTTP 429'), 1)
            self.assertIn('【下载文件】请求失败（HTTP 429）', log)
            self.assertNotIn('【数据集任务】', log)
            self.assertIn('查询参数：limit=25 & X-Amz-Signature=[已隐藏]', log)
            self.assertNotIn('private-signature', log)
            self.assertIn(f'请求 URL：{redirected}', detail)
            self.assertIn(f'重定向前 URL：{url}', detail)
            self.assertIn('查询参数：limit=25 & X-Amz-Signature=[已隐藏]', detail)
            self.assertIn('请求头：Accept-Encoding=identity', detail)
            self.assertIn('User-Agent=Mozilla/5.0', detail)
            self.assertIn('Accept=text/html', detail)
            self.assertIn('响应头耗时（毫秒）', detail)
            self.assertIn('重试等待（秒）：180', detail)
            self.assertNotIn('private-', json.dumps(interim, ensure_ascii=False))
            self.assertTrue(any('秒后重新参与领取' in entry['message'] for entry in interim['logs']))

            with self.store.connect() as db:
                db.execute(dataset_objects.update().where(dataset_objects.c.seq == seq).values(available_at=0))
            work = claim(self.store, identity)
            live = self.client.get(log_url).json
            self.assertTrue(live['live'])
            self.assertTrue(any('HTTP 429' in entry['message'] for entry in live['logs']))
            response = Mock(status_code=200)
            response.raw.stream.return_value = [b'data']
            with patch.object(nemo.requests, 'get', return_value=nullcontext(response)):
                run_one(self.store, configuration, work)
            retries = self.client.get(log_url).json
            self.assertEqual(retries['state'], 'complete')
            self.assertTrue(any('HTTP 429' in entry['message'] for entry in retries['logs']))
            self.assertTrue(any('第 5 次尝试' in entry['message'] for entry in retries['logs']))
            success = next(entry['details'] for entry in retries['logs'] if entry['message'] == '下载文件：收到响应（HTTP 200）')
            self.assertIn(f'请求 URL：{url}', success)
            started = next(entry['details'] for entry in retries['logs'] if '发起请求' in entry['message'])
            self.assertIn('请求排队（毫秒）', started)
            self.assertIn('网络路径', started)
            finished = next(entry['details'] for entry in retries['logs'] if '正文下载和校验完成' in entry['message'])
            for detail in ('已接收字节：4', '实际 MD5', '正文读写耗时（毫秒）', '正文平均速度（字节/秒）'):
                self.assertIn(detail, finished)
            self.assertNotIn('private-', json.dumps(retries, ensure_ascii=False))
            runtime = self.client.get('/api/disk/logs?view=workbench').json
            self.assertIn('【下载文件】请求成功，正文下载和校验完成（HTTP 200）', runtime['text'])
            self.assertIn({'purpose': '下载文件', 'success': 1, 'failed': 1, 'limited': 1, 'redirected': 0},
                          runtime['request_stats'])

    def test_delete_nemo_local_delivery_preserves_shared_and_unmanaged_files(self):
        from webapp.tasks.datasets.metrics import session_key
        from webapp.tasks.datasets.sources.nemo_manifest import local_manifest_prefix

        endpoint = '/api/jobs/datasets'
        storage = dict(storage_mode='local', path=str(self.root / 'nemo-output'))
        root = Path(storage['path']) / 'nemoarchive' / 'data.nemoarchive.org'
        (root / 'data').mkdir(parents=True)
        for filename in ('1.tar', '2.tar', '3.tar', 'unmanaged.tar'):
            (root / 'data' / filename).write_bytes(b'data')
        manifest = root / 'metadatas.jsonl'
        manifest.write_bytes(b'{}\n')
        names = ('Dataset A', 'Dataset B')
        identities = []
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            for name in names:
                created = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture',
                    name=name, storage=storage), headers=self.headers)
                self.assertEqual(created.status_code, 201, created.json)
                identities.append(created.json['id'])
        with self.store.connect() as db:
            for identity, records in zip(identities, ((1, 2), (2,))):
                db.execute(settings.insert().values(key=session_key(identity, 'local'), value='{}'))
                db.execute(settings.insert().values(key=local_manifest_prefix(identity) + 'local',
                    value=json.dumps([hashlib.sha256(b'{}\n').hexdigest()])))
                db.execute(dataset_objects.insert(), [dict(object_row(identity, number), state='complete',
                    instance_id='local') for number in records])
            db.execute(dataset_objects.insert().values(**dict(object_row(identities[0], 3), state='failed',
                instance_id='local')))
        for name, identity in zip(names, identities):
            deleted = self.client.post(f'{endpoint}/{identity}/control', headers=self.headers,
                json={'action': 'delete', 'confirmation': name})
            self.assertEqual(deleted.status_code, 202, deleted.json)
            clean_next(self.store, lambda: ({}, self.root))
            self.assertFalse((root / 'data' / '1.tar').exists())
            self.assertEqual((root / 'data' / '2.tar').exists(), name == names[0])
            self.assertEqual(manifest.exists(), name == names[0])
            self.assertTrue((root / 'data' / '3.tar').exists())
            self.assertTrue((root / 'data' / 'unmanaged.tar').exists())

    def test_oss_dataset_streams_verified_bytes_without_staging(self):
        from oss2.exceptions import NoSuchKey

        key = {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}
        storage = dict(storage_mode='oss', oss_endpoint='oss-cn-hangzhou.aliyuncs.com',
                       oss_bucket='customer-bucket', oss_prefix='incoming', oss_access_key_id='fixture',
                       oss_access_key_secret='fixture-secret')
        with patch.dict(os.environ, key):
            response = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='测试客户', name='OSS 交付', storage=storage), headers=self.headers)
            self.assertEqual(response.status_code, 201, response.json)
            identity = response.json['id']
            endpoint = '/api/jobs/datasets/' + identity
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            item = dict(object_row(identity, 1, 4), content_type='application/octet-stream')
            bucket = Mock()
            bucket.head_object.side_effect = [NoSuchKey(404, {}, b'', {}), SimpleNamespace(content_length=4,
                headers={'x-oss-meta-hf-xet-hash': item['content_hash']})]
            settings = lambda: ({}, self.root)
            with patch('webapp.tasks.datasets.sources.huggingface.source_page', return_value=([item], None)), \
                 patch('webapp.tasks.datasets.sources.huggingface_ranges.resolve', return_value='fixture-url'), \
                 patch('webapp.tasks.datasets.sources.huggingface_ranges.read_range', return_value=b'data'), \
                 patch('webapp.tasks.storage.oss.OSSStorage', return_value=SimpleNamespace(bucket=bucket, prefix='incoming')), \
                 patch('webapp.tasks.datasets.sources.huggingface.download') as download:
                run_one(self.store, settings, claim(self.store, identity))
                run_one(self.store, settings, claim(self.store, identity))
                download.assert_not_called()
            self.assertEqual(bucket.put_object.call_args.args, ('incoming/data/1.tar', b'data'))
            self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], 'complete')

    def test_ks3_dataset_streams_with_original_path_and_registers_delivery(self):
        from botocore.exceptions import ClientError
        from base64 import b64encode

        key = {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}
        storage = dict(storage_mode='ks3', ks3_endpoint='ks3-cn-beijing.ksyuncs.com',
                       ks3_region='beijing', ks3_bucket='customer-bucket', ks3_prefix='incoming',
                       ks3_access_key_id='private-access', ks3_access_key_secret='private-secret')
        with patch.dict(os.environ, key):
            response = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='测试客户', name='KS3 交付', storage=storage), headers=self.headers)
            self.assertEqual(response.status_code, 201, response.json)
            identity = response.json['id']
            self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
            item = dict(object_row(identity, 1, 4), content_type='application/octet-stream')
            cloud = Mock()
            cloud.head_object.side_effect = [ClientError({'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject'),
                dict(ContentLength=4, ResponseMetadata={'HTTPHeaders': {'x-kss-meta-hf-xet-hash': item['content_hash']}})]
            settings = lambda: ({}, self.root)
            with patch('webapp.tasks.datasets.sources.huggingface.source_page', return_value=([item], None)), \
                 patch('webapp.tasks.datasets.sources.huggingface_ranges.resolve', return_value='fixture-url'), \
                 patch('webapp.tasks.datasets.sources.huggingface_ranges.read_range', return_value=b'data'), \
                 patch('webapp.tasks.storage.ks3.open_ks3', return_value=cloud), \
                 patch('webapp.tasks.datasets.sources.huggingface.download') as download:
                run_one(self.store, settings, claim(self.store, identity))
                run_one(self.store, settings, claim(self.store, identity))
                download.assert_not_called()
            cloud.put_object.assert_called_once_with(Bucket='customer-bucket', Key='incoming/data/1.tar',
                Body=b'data', ContentLength=4, ContentType='application/octet-stream',
                ContentMD5=b64encode(hashlib.md5(b'data', usedforsecurity=False).digest()).decode(),
                Metadata={'hf-xet-hash': item['content_hash']})
            saved = self.client.get(f'/api/jobs/{identity}').json
            self.assertEqual((saved['storage_mode'], saved['state'], saved['region'], saved['completed_bytes']),
                             ('ks3', 'complete', 'BEIJING', 4))
            self.assertEqual(saved['storage']['ks3_access_key_secret'], '')
            self.assertTrue(saved['storage']['ks3_access_key_secret_configured'])

    def test_oss_multipart_aborts_on_incomplete_source_read(self):
        from webapp.tasks.datasets.destinations.oss import upload_oss_parts

        bucket = Mock()
        bucket.init_multipart_upload.return_value.upload_id = 'fixture-upload'
        bucket.upload_part.return_value = SimpleNamespace(etag='part-1', crc=123)
        read = Mock(side_effect=[b'ab', TransferError('源文件分段内容不完整。')])
        with self.assertRaisesRegex(TransferError, '不完整'):
            upload_oss_parts(bucket, 'data/file', 4, 2, read, lambda: None, {})
        bucket.complete_multipart_upload.assert_not_called()
        bucket.abort_multipart_upload.assert_called_once_with('data/file', 'fixture-upload')

    def test_range_read_checks_identity_and_exact_length(self):
        source = Mock(status_code=206, headers={'ETag': '"fixture"', 'Content-Range': 'bytes 2-4/7'})
        source.__enter__ = Mock(return_value=source)
        source.__exit__ = Mock(return_value=False)
        source.iter_content.return_value = iter([b'ab', b'c'])
        guard = Mock()
        item = {'content_hash': 'fixture', 'size': 7}
        received = Mock()
        with patch('webapp.tasks.datasets.sources.huggingface_ranges.requests.get', return_value=source) as opened:
            self.assertEqual(read_range('https://test.invalid/object', item, 2, 3, guard, received=received), b'abc')
            self.assertEqual([call.args[0] for call in received.call_args_list], [2, 1])
            self.assertEqual(opened.call_args.kwargs['headers']['Range'], 'bytes=2-4')
            source.iter_content.return_value = iter([b'ab'])
            with self.assertRaisesRegex(TransferError, '不完整'):
                read_range('https://test.invalid/object', item, 2, 3, guard)
            source.headers['ETag'] = 'changed'
            with self.assertRaisesRegex(TransferError, '内容标识'):
                read_range('https://test.invalid/object', item, 2, 3, guard)
            source.status_code = 200
            with self.assertRaises(RangeUnavailable):
                read_range('https://test.invalid/object', item, 2, 3, guard)

    def test_xet_download_reports_network_bytes_and_preserves_content_identity(self):
        from webapp.tasks.datasets.sources.huggingface import download

        path = self.root / 'dataset-tmp'
        entry = object_row('fixture', 1, 4)
        received = Mock()
        with patch('huggingface_hub.HfApi.get_bucket_file_metadata', return_value=SimpleNamespace(
                xet_file_data=SimpleNamespace(refresh_route='https://example.invalid/refresh'))), \
             patch('huggingface_hub.utils._xet.get_xet_session') as open_session:
            start = open_session.return_value.new_file_download_group
            group = start.return_value.__enter__()

            def transfer(file, destination):
                self.assertEqual((file.hash, file.file_size, destination),
                                 (entry['content_hash'], entry['size'], str(path.absolute())))
                callback = start.call_args.kwargs['progress_callback']
                for total in (0, 2, 2, 3):
                    callback(SimpleNamespace(total_transfer_bytes_completed=total, total_bytes_completed=4))
                path.write_bytes(b'data')

            group.start_download_file.side_effect = transfer
            download({'source': 'nvidia/fixture'}, entry, 'fixture-token', path, received=received)
            self.assertEqual([call.args[0] for call in received.call_args_list], [2, 1])
            self.assertNotIn('authorization', start.call_args.kwargs['custom_headers'])

    def test_link_capacity_tracks_available_memory_and_manual_limit(self):
        mib = 1024**2
        resources = dict(cpu_cores=4, memory_total=7538*mib, memory_available=3740*mib)
        config = dict(links_file_concurrency=32, dataset_file_concurrency=32, nemo_file_concurrency=32)
        for source in ('huggingface', 'nemo'):
            self.assertEqual(file_capacity_limits(resources, config, source), (15, 32))
        self.assertEqual(file_capacity_limits(resources, dict(links_file_concurrency=0), 'links'), (8, 8))
        self.assertEqual(file_capacity_limits(resources, dict(links_file_concurrency=3), 'links'), (3, 3))
        # 小容器先从少量文件起步。
        small = dict(cpu_cores=0.75, memory_total=512*mib, memory_available=500*mib)
        self.assertEqual(file_capacity_limits(small, config, 'links'), (4, 32))

        saved = self.client.put('/api/config', json={'links_file_concurrency': 32}, headers=self.headers)
        self.assertEqual(saved.status_code, 200, saved.json)
        for available, expected in [(3740, 32), (768, 8), (64, 1), (3072, 32)]:
            resources['memory_available'] = available*mib
            self.assertEqual(file_capacity_limits(resources, config, 'links'), (expected, 32))
            with patch('webapp.throughput.resource_limits', return_value=resources):
                response = self.client.get('/api/config/dataset-capacity?source_type=links', headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json, dict(configured_limit=32, effective_limit=expected,
                                                 memory_limited=expected < 32, inflight=0, live=False,
                                                 limit_reason='memory' if expected < 32 else ''))

    def test_link_capacity_api_reads_live_limit_without_resampling(self):
        saved = self.client.put('/api/config', json={'links_file_concurrency': 100}, headers=self.headers)
        self.assertEqual(saved.status_code, 200)
        control = self.store.link_capacity = LinkCapacity('job')
        resources = dict(cpu_cores=2, memory_total=8*1024**3, memory_available=4*1024**3, cpu_percent=10)
        with patch('webapp.tasks.datasets.capacity.sample', return_value=resources) as sample:
            control.update(100, 0, time.monotonic() - 3)
            for _ in range(3):
                control.record('job', 'source')
            control.update(100, 20, time.monotonic())
            result = self.client.get('/api/config/dataset-capacity?source_type=links', headers=self.headers)
            self.assertEqual(result.json, dict(configured_limit=100, effective_limit=16, live=True,
                                               memory_limited=False, limit_reason='source', inflight=0))
            self.assertEqual(sample.call_count, 2)

    def test_resource_admission_scales_and_bounds_transfer_memory(self):
        gib = 2**30
        self.assertEqual(worker_capacity({'cpu_cores': 4, 'memory_total': 12*gib, 'memory_available': 8*gib}), (34, 8))
        self.assertEqual(worker_capacity({'cpu_cores': 24, 'memory_total': 32*gib, 'memory_available': 24*gib}), (102, 16))
        restricted = {'cpu_cores': 12, 'memory_total': gib, 'memory_available': gib // 2}
        self.assertEqual(worker_capacity(restricted), (2, 16))
        resources = {'cpu_cores': 4, 'memory_total': 12*gib, 'memory_available': 8*gib}
        for source_type, key in [('huggingface', 'dataset_file_concurrency'), ('nemo', 'nemo_file_concurrency')]:
            with self.subTest(source_type=source_type):
                self.assertEqual(file_capacity_limits(restricted, {key: 0}, source_type), (2, 16))
                self.assertEqual(file_capacity_limits(resources, {key: 0}, source_type), (8, 8))
                self.assertEqual(file_capacity_limits(resources, {}, source_type), (34, 64))
        config = {'dataset_file_concurrency': 3, 'nemo_file_concurrency': 5}
        self.assertEqual(file_capacity_limits(resources, config, 'huggingface'), (3, 3))
        self.assertEqual(file_capacity_limits(resources, config, 'nemo'), (5, 5))


class DatasetFleetTests(unittest.TestCase):
    setUp = test_fleet.FleetTests.setUp
    setup_fleet = test_fleet.FleetTests.setup_fleet

    def test_test_file_manager_reads_and_deletes_on_the_selected_instance(self):
        from webapp.tasks.datasets.destinations.placeholders import test_root

        storage = dict(storage_mode='test', path='test-output')
        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=dict(source='nvidia/fixture', customer='Fixture',
                name='Saved files', storage=storage), headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        identity = created.json['id']
        endpoint += f'/{identity}/saved-files'
        job = dict(id=identity, source_type='huggingface')
        for instance in ('alpha', 'beta'):
            test_fleet.FleetTests.serve(self, instance)
            root = test_root(job, storage, self.root / instance)
            root.mkdir(parents=True)
            (root / 'same-name.tar').touch()

        alpha = {**self.headers, 'X-Instance-ID': 'alpha'}
        beta = {**self.headers, 'X-Instance-ID': 'beta'}
        for headers in (alpha, beta):
            result = self.client.get(endpoint, headers=headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual([(row['name'], row['size']) for row in result.json['items']], [('same-name.tar', 0)])
        result = self.client.delete(endpoint, json={'path': 'same-name.tar'}, headers=alpha)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.client.get(endpoint, headers=alpha).json['items'], [])
        self.assertEqual(len(self.client.get(endpoint, headers=beta).json['items']), 1)

    def test_file_list_paginates_after_sorting_by_start_time(self):
        endpoint = '/api/jobs/datasets'
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            response = self.client.post(endpoint, json=dict(source='nvidia/fixture', customer='Fixture',
                name='File pages', storage=dict(storage_mode='test')), headers=self.headers)
        self.assertEqual(response.status_code, 201, response.json)
        identity = response.json['id']
        with self.manager.connect() as db:
            db.execute(dataset_objects.insert(), [dict(object_row(identity, number), state='failed')
                                                  for number in range(1, 54)])
            rows = db.execute(select(dataset_objects.c.seq).where(dataset_objects.c.job_id == identity)
                              .order_by(dataset_objects.c.seq)).scalars().all()
            db.execute(dataset_file_runs.insert(), [dict(object_seq=seq, started_at=started_at,
                finished_at=started_at + 5, logs='[]') for seq, started_at in zip(rows, [2000, *range(1002, 1050), 1051, 1051])])

        def page(number, state='failed'):
            result = self.client.get(f'{endpoint}/{identity}/objects', query_string={'state': state, 'page': number})
            self.assertEqual(result.status_code, 200, result.json)
            return result.json

        first, second = page(1), page(2)
        expected = [1, 51, 50, *range(49, 1, -1), 53, 52]
        self.assertEqual([item['seq'] for result in (first, second) for item in result['items']],
                         [rows[number - 1] for number in expected])
        self.assertEqual((first['page'], first['total_pages'], first['total'], len(first['items'])), (1, 2, 53, 50))
        self.assertEqual((second['page'], len(second['items'])), (2, 3))
        self.assertEqual(page(99), second)
        self.assertEqual(page(2, 'complete'), dict(items=[], page=1, total_pages=0, total=0))

        # 正在执行时，以当前租约的实时开始时间排序，不使用上一轮失败的时间。
        with self.manager.connect() as db:
            for position, owner, expires in [(0, 'first', 4_000_000_000), (1, 'newest', 4_000_000_000),
                                              (2, 'expired', 0), (3, 'missing', 4_000_000_000)]:
                db.execute(dataset_objects.update().where(dataset_objects.c.seq == rows[position])
                           .values(state='running', owner=owner, instance_id='alpha', lease_until=expires))
        samples = {'first': dict(started_at=100), 'newest': dict(started_at=200), 'expired': dict(started_at=300)}
        with patch.object(self.manager.progress_cache, 'read_dataset_activity', return_value=samples):
            running = page(1, 'running')
        self.assertEqual([(item['seq'], item['started_at']) for item in running['items']],
                         [(rows[1], 200), (rows[0], 100), (rows[3], None), (rows[2], None)])
        self.assertEqual(page(2)['page'], 1)

    def test_workbench_lists_every_live_file_for_the_selected_instance_and_lease(self):
        from tests.test_progress_cache import MemoryRedis
        from webapp.progress_cache import ProgressCache

        redis = MemoryRedis()
        producer = ProgressCache(self.a.db.url, client=redis)
        self.manager.progress_cache = ProgressCache(self.manager.db.url, client=redis)
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture', customer='Fixture',
                name='File activity', storage=dict(storage_mode='test')), headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        job_id = created.json['id']

        def control(action, instance):
            response = workbench_action(self, job_id, action, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(response.status_code, 200, response.json)

        def files(instance):
            response = self.client.get('/api/workbench/dataset-files', query_string={'job_id': job_id},
                                       headers={'X-Instance-ID': instance})
            self.assertEqual(response.status_code, 200, response.json)
            return response.json['files']

        for instance in ('alpha', 'beta'):
            response = start_dataset(self, job_id, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(response.status_code, 200, response.json)
        scan, _, owner = claim(self.a, job_id)
        save_page(self.a, scan, owner, [object_row(job_id, number, 100 * number) for number in (1, 2, 3)], None)
        first, second, other = claim(self.a, job_id), claim(self.a, job_id), claim(self.b, job_id)
        activity = FileActivity()
        activity.stage('downloading')
        with patch('webapp.tasks.datasets.metrics.time.monotonic', return_value=100):
            activity.meter.received(120_000)
        with patch('webapp.tasks.datasets.metrics.time.monotonic', return_value=101):
            producer.publish_dataset_activity('alpha', {first[2]: activity.snapshot()})

        control('pause', 'alpha')
        rows = files('alpha')
        self.assertEqual([(row['path'], row['size'], row['state'], row['download_bps']) for row in rows],
                         [('data/1.tar', 100, 'downloading', 30_000), ('data/2.tar', 200, 'claimed', None)])
        self.assertIn('正在从源站下载', rows[0]['logs'][-1]['message'])
        self.assertEqual([row['seq'] for row in files('beta')], [other[1]['seq']])

        settle(self.a, *second)
        with self.manager.connect() as db:
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == first[1]['seq']).values(lease_until=0))
        self.assertEqual(files('alpha'), [])
        control('start', 'alpha')
        reclaimed = claim(self.a, job_id)
        self.assertEqual(reclaimed[1]['seq'], first[1]['seq'])
        self.assertEqual([(row['attempts'], row['download_bps'], row['logs']) for row in files('alpha')], [(2, None, [])])

    def test_retry_file_only_requeues_selected_failure_and_keeps_instance_paused(self):
        endpoint = '/api/jobs/datasets'
        alpha = {**self.headers, 'X-Instance-ID': 'alpha'}
        beta = {**self.headers, 'X-Instance-ID': 'beta'}
        identities = []
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            for name, headers in [('First', alpha), ('Second', beta)]:
                created = self.client.post(endpoint, json=dict(source='nvidia/fixture', customer='Fixture', name=name,
                    storage=dict(storage_mode='test')), headers=headers)
                self.assertEqual(created.status_code, 201, created.json)
                identity = created.json['id']
                started = start_dataset(self, identity, headers)
                self.assertEqual(started.status_code, 200, started.json)
                identities.append(identity)

        first, second = identities
        control = f'{endpoint}/{first}/control'
        error = TransferError('Fixture failure', retry=False)
        scan, _, owner = claim(self.b, second)
        save_page(self.b, scan, owner, [object_row(second, 1)], None)
        foreign = claim(self.b, second)
        settle(self.b, *foreign, error)

        scan, _, owner = claim(self.a, first)
        save_page(self.a, scan, owner, [object_row(first, number) for number in range(1, 4)], None)
        delivered = claim(self.a, first)
        settle(self.a, *delivered)
        failed = claim(self.a, first)
        settle(self.a, *failed, error)
        other_failure = claim(self.a, first)
        paused = workbench_action(self, first, 'pause', alpha)
        self.assertEqual(paused.status_code, 200, paused.json)
        settle(self.a, *other_failure, error)
        self.assertEqual(self.client.get(f'/api/jobs/{first}').json['state'], 'failed')

        def retry(seq):
            return self.client.post(control, json={'action': 'retry_file', 'seq': seq}, headers=beta)

        self.assertEqual(retry(True).status_code, 400)
        self.assertEqual(retry(foreign[1]['seq']).status_code, 409)
        self.assertEqual(retry(delivered[1]['seq']).status_code, 409)
        seq = failed[1]['seq']
        log_url = f'{endpoint}/{first}/objects/{seq}/log'
        failure_log = self.client.get(log_url).json
        self.assertEqual(failure_log['logs'][-1]['message'], '文件处理失败。')
        response = retry(seq)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self.client.get(log_url).json['logs'], failure_log['logs'])
        self.assertEqual(retry(seq).status_code, 409)
        saved = self.client.get(f'/api/jobs/{first}').json
        self.assertEqual((saved['state'], saved['failed'], saved['completed'], saved['finished_at']),
                         ('transferring', 1, 1, None))
        rows = self.client.get(f'{endpoint}/{first}/objects?state=failed').json['items']
        self.assertEqual([(row['seq'], row['attempts'], row['error']) for row in rows],
                         [(other_failure[1]['seq'], 1, str(error))])
        rows = self.client.get(f'{endpoint}/{first}/objects?state=queued').json['items']
        self.assertEqual([(row['seq'], row['attempts'], row['instance_id'], row['error']) for row in rows],
                         [(seq, 0, None, None)])
        self.assertIsNone(claim(self.a, first))
        self.assertIsNone(claim(self.b, first))
        resumed = workbench_action(self, first, 'start', alpha)
        self.assertEqual(resumed.status_code, 200, resumed.json)
        claimed = claim(self.a, first)
        self.assertEqual((claimed[1]['seq'], claimed[1]['attempts']), (seq, 1))
        live_log = self.client.get(log_url).json
        self.assertTrue(live_log['live'])
        self.assertIsNone(live_log['started_at'])
        self.assertEqual(live_log['logs'][-1]['details'], 'Fixture failure')
        settle(self.a, *claimed)
        completed_log = self.client.get(log_url).json
        self.assertEqual(completed_log['started_at'], claimed[1]['started_at'])
        self.assertEqual(completed_log['logs'][-1]['message'], '文件核验完成。')
        self.assertEqual(self.client.get(f'/api/jobs/{first}').json['completed'], 2)

    def test_nemo_local_manifests_report_files_from_each_instance(self):
        from webapp.tasks.datasets.sources import nemo_http as nemo
        from webapp.tasks.datasets.transfer import local_manifest_job

        endpoint = '/api/jobs/datasets'
        runtime = {'disk_min_free_gb': 0, 'disk_resume_free_gb': 0, 'min_free_gb': 0}
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post(endpoint, json=dict(source_type='nemo', customer='Fixture', name='Local',
                storage=dict(storage_mode='local', path='results')), headers=self.headers)
            self.assertEqual(created.status_code, 201, created.json)
            identity = created.json['id']
            for instance in ('alpha', 'beta'):
                started = start_dataset(self, identity, {**self.headers, 'X-Instance-ID': instance})
                self.assertEqual(started.status_code, 200, started.json)
            scan, _, owner = claim(self.a, identity)
            items = [nemo._item(scan, {'size': 4}, nemo.DIRECTORY + 'collection/' + instance + '.txt')
                     for instance in ('alpha', 'beta')]
            save_page(self.a, scan, owner, items, None)
            work_by_instance = {instance: claim(store, identity)
                                for instance, store in [('alpha', self.a), ('beta', self.b)]}
            test_fleet.FleetTests.serve(self, 'alpha')
            alpha_headers = {**self.headers, 'X-Instance-ID': 'alpha'}
            saved = self.client.put('/api/config', json={'nemo_file_concurrency': 2}, headers=alpha_headers)
            self.assertEqual(saved.status_code, 200, saved.json)
            with patch('webapp.throughput.resource_limits', return_value={
                    'memory_available': 8 * 1024**3, 'memory_total': 12 * 1024**3, 'cpu_cores': 4}):
                for source_type, expected in [('nemo', (2, 2, 1)), ('huggingface', (64, 34, 0))]:
                    capacity = self.client.get(f'/api/config/dataset-capacity?source_type={source_type}',
                                               headers=alpha_headers)
                    self.assertEqual(capacity.status_code, 200, capacity.json)
                    self.assertEqual(tuple(capacity.json[key] for key in ('configured_limit', 'effective_limit',
                                                                         'inflight')), expected)
            response = Mock(status_code=200)
            response.raw.stream.return_value = [b'data']
            with patch('webapp.tasks.datasets.sources.nemo_http.requests.get', side_effect=lambda *args, **kwargs: nullcontext(response)):
                for instance, store in [('alpha', self.a), ('beta', self.b)]:
                    run_one(store, lambda: (runtime, self.root / instance), work_by_instance[instance])
            for instance, store, state in [('alpha', self.a, 'finalizing'), ('beta', self.b, 'complete')]:
                self.assertEqual(local_manifest_job(store, instance), identity)
                run_one(store, lambda: (runtime, self.root / instance), claim(store, identity, local_manifest=True))
                directory = self.root / instance / 'results' / 'nemoarchive' / 'data.nemoarchive.org'
                result = json.loads((directory / 'metadatas.jsonl').read_text(encoding='utf-8'))
                self.assertEqual(result['filename'], instance + '.txt')
                self.assertEqual((directory / 'collection' / result['filename']).read_bytes(), b'data')
                self.assertEqual(self.client.get(f'/api/jobs/{identity}').json['state'], state)

    def test_delete_waits_for_all_instances_and_preserves_delivery_receipts(self):
        from webapp.tasks.datasets.metrics import session_key
        from webapp.disk_budget import DiskBudget
        from webapp.tasks.instance_selection import selection

        name = 'Dataset delete'
        storage = dict(storage_mode='local', path='results', dir='customer')
        environment = {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}
        with patch.dict(os.environ, environment):
            created = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='Fixture', name=name, storage=storage), headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        identity = created.json['id']
        endpoint = f'/api/jobs/datasets/{identity}/control'

        def control(action, instance='alpha'):
            headers = {**self.headers, 'X-Instance-ID': instance}
            if action != 'delete':
                return workbench_action(self, identity, action, headers)
            return self.client.post(endpoint, json={'action': action, 'confirmation': name},
                                    headers=headers)

        for instance in ('alpha', 'beta'):
            chosen = choose_task(self, identity, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(chosen.status_code, 200, chosen.json)
        self.assertEqual(control('start').status_code, 200)
        self.assertEqual(control('delete').status_code, 409)
        scan, _, owner = claim(self.a, identity)
        self.assertEqual(control('pause').status_code, 200)
        self.assertEqual(control('delete').status_code, 409)
        file_rows = [object_row(identity, number) for number in range(1, 4)]
        delivered_path = 'data/.frameflow-publish1.partial'
        file_rows[0].update(path=delivered_path, path_hash=hashlib.sha256(delivered_path.encode()).hexdigest())
        save_page(self.a, scan, owner, file_rows, None)
        self.assertEqual(control('start').status_code, 200)
        self.assertEqual(control('start', 'beta').status_code, 200)
        finished = claim(self.a, identity)
        settle(self.a, *finished)
        draining = claim(self.a, identity)
        expired = claim(self.b, identity)
        self.assertEqual(control('pause').status_code, 200)
        self.assertEqual(control('delete', 'beta').status_code, 409)
        self.assertEqual(control('stop', 'beta').status_code, 200)
        self.assertEqual(control('delete').status_code, 409)
        settle(self.a, *draining)
        with self.manager.connect() as db:
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == expired[1]['seq']).values(lease_until=0))

        response = control('delete')
        self.assertEqual(response.status_code, 202, response.json)
        self.assertEqual(self.client.get('/api/jobs/catalog').json['cleanup'][0]['pending'], 2)
        with self.assertRaises(LeaseLost):
            settle(self.b, *expired)
        with self.manager.connect() as db:
            self.assertIsNone(selection(db, 'alpha'))
            self.assertIsNone(selection(db, 'beta'))
            self.assertEqual(db.execute(select(dataset_jobs.c.state, dataset_jobs.c.busy)
                .where(dataset_jobs.c.id == identity)).one(), ('deleted', 0))
            self.assertEqual(db.execute(select(dataset_objects.c.state, dataset_objects.c.owner,
                dataset_objects.c.lease_until).where(dataset_objects.c.seq == expired[1]['seq'])).one(),
                ('queued', None, 0))
            self.assertEqual(db.execute(select(dataset_delivery_receipts.c.object_seq)
                .order_by(dataset_delivery_receipts.c.object_seq)).scalars().all(),
                [finished[1]['seq'], draining[1]['seq']])
        runtime = {'disk_min_free_gb': 0, 'disk_resume_free_gb': 0, 'min_free_gb': 0}
        root = self.root / 'alpha' / 'results' / 'customer' / 'huggingface' / identity
        delivered = root / delivered_path
        delivered.parent.mkdir(parents=True)
        delivered.write_bytes(b'delivered')
        partial = delivered.parent / '.frameflow-broken12.partial'
        partial.write_bytes(b'partial')
        other_instance = self.root / 'beta' / 'results' / 'customer' / 'huggingface' / identity / 'expired.tar'
        other_instance.parent.mkdir(parents=True)
        other_instance.write_bytes(b'unsettled')
        with DiskBudget(self.a.directory, runtime).lease('downloads', task=workspace_task(identity), reserve=1) as lease:
            workspace = lease.path
            (workspace / 'payload').write_bytes(b'unfinished')
            lease.preserve = True
        with patch.dict(os.environ, environment):
            with patch('webapp.tasks.datasets.cleanup.clear_local_delivery', side_effect=OSError) as clear:
                clean_next(self.a, lambda: (runtime, self.root / 'alpha'), lambda: (identity,))
                clear.assert_not_called()
                self.assertTrue(workspace.exists())
                with self.assertLogs('webapp.tasks.datasets.cleanup', level='WARNING'):
                    clean_next(self.a, lambda: (runtime, self.root / 'alpha'))
            self.assertTrue(delivered.exists())
            with self.manager.connect() as db:
                queued = dataset_cleanup.c.instance_id == 'alpha'
                self.assertGreater(db.execute(select(dataset_cleanup.c.retry_at).where(queued)).scalar_one(), 0)
                db.execute(dataset_cleanup.update().where(queued).values(retry_at=0))
            clean_next(self.a, lambda: (runtime, self.root / 'alpha'))
            self.assertFalse(partial.exists())
            self.assertFalse(workspace.exists())
            self.assertFalse(root.exists())
            self.assertTrue(other_instance.exists())
            with self.manager.connect() as db:
                self.assertIsNotNone(db.execute(select(dataset_jobs.c.id)
                    .where(dataset_jobs.c.id == identity)).scalar())
            clean_next(self.b, lambda: (runtime, self.root / 'beta'))
            self.assertFalse(other_instance.exists())
        with self.manager.connect() as db:
            self.assertIsNone(db.execute(select(dataset_jobs.c.id).where(dataset_jobs.c.id == identity)).scalar())
            self.assertIsNone(db.execute(select(dataset_objects.c.seq).where(dataset_objects.c.job_id == identity)).scalar())
            self.assertIsNone(db.execute(select(dataset_cleanup.c.id).where(dataset_cleanup.c.job_id == identity)).scalar())
            self.assertIsNone(db.execute(select(settings.c.key)
                .where(settings.c.key.in_([session_key(identity, 'alpha'), session_key(identity, 'beta')]))).scalar())
            self.assertEqual(db.execute(select(dataset_delivery_receipts.c.object_seq)
                .order_by(dataset_delivery_receipts.c.object_seq)).scalars().all(), [finished[1]['seq'], draining[1]['seq']])
            new_object = db.execute(dataset_objects.insert().values(**object_row('b' * 32, 1)))
            self.assertGreater(new_object.inserted_primary_key[0], expired[1]['seq'])

    def test_saved_selection_is_shared_by_both_views_and_scoped_to_the_instance(self):
        from webapp.tasks.instance_selection import selection
        from webapp.tasks.video.jobs import Jobs

        video = Jobs(self.manager).create(dict(customer='Fixture', name='Video', urls='npNnbj46_ik'), {}, self.root)['id']
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='Fixture', name='Dataset', storage={'storage_mode': 'test'}), headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        dataset = created.json['id']

        def choose(instance, job_id, previous):
            return self.client.put('/api/jobs/workbench/selection', headers={**self.headers, 'X-Instance-ID': instance},
                                   json={'job_id': job_id, 'expected_job_id': previous})

        self.assertEqual(choose('alpha', dataset, None).status_code, 200)
        self.assertEqual(choose('beta', video, None).status_code, 200)
        self.assertEqual(choose('alpha', video, None).status_code, 409)
        self.assertIsNone(claim(self.a, dataset))
        self.assertIsNone(self.b.claim('beta-owner'))
        cards = {item['id']: item for item in self.client.get('/api/instances').json['items']}
        for instance, job, source in (('alpha', dataset, 'huggingface'), ('beta', video, 'youtube')):
            self.assertEqual(cards[instance]['selected_job']['id'], job)
            self.assertEqual(cards[instance]['selected_job']['task_type'], source)
            self.assertTrue(cards[instance]['paused'])
            summary = self.client.get('/api/jobs/workbench?summary=1', headers={'X-Instance-ID': instance}).json
            self.assertEqual(summary['selected_job_id'], job)
        headers = {**self.headers, 'X-Instance-ID': 'alpha'}
        self.assertEqual(workbench_action(self, dataset, 'start', headers).status_code, 200)
        scan, _, owner = claim(self.a, dataset)
        self.assertEqual(choose('alpha', video, dataset).status_code, 409)
        self.assertEqual(workbench_action(self, video, 'pause', headers).status_code, 409)
        self.assertEqual(workbench_action(self, dataset, 'pause', headers).status_code, 200)
        self.assertEqual(choose('alpha', video, dataset).status_code, 409)
        save_page(self.a, scan, owner, [object_row(dataset, 1)], None)
        self.assertEqual(choose('alpha', video, dataset).status_code, 200)
        self.assertEqual(choose('beta', None, video).status_code, 200)
        with self.manager.connect() as db:
            self.assertEqual(selection(db, 'alpha')['task_type'], 'youtube')
            self.assertIsNone(selection(db, 'beta'))

    def test_instance_card_stop_releases_only_its_unfinished_files(self):
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            created = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='Fixture', name='Dataset stop', storage={'storage_mode': 'test'}), headers=self.headers)
        self.assertEqual(created.status_code, 201, created.json)
        job = created.json['id']
        for instance in ('alpha', 'beta'):
            started = start_dataset(self, job, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(started.status_code, 200, started.json)
        scan, _, owner = claim(self.a, job)
        save_page(self.a, scan, owner, [object_row(job, n) for n in range(1, 4)], None)
        alpha, beta = claim(self.a, job), claim(self.b, job)
        def cards():
            return {item['id']: item for item in self.manager.fleet.list()['items']}

        cards_before = {item['id']: item for item in self.client.get('/api/instances').json['items']}
        self.assertEqual(cards_before['alpha']['selected_job']['task_type'], 'huggingface')
        self.assertIsNone(cards_before['manager']['selected_job'])
        for identity in ('alpha', 'beta'):
            item = cards_before[identity]
            self.assertEqual((item['paused'], item['running'], item['transferring']), (False, 1, 1))

        test_fleet.FleetTests.serve(self, 'alpha')
        with patch('webapp.throughput.resource_limits', return_value={
                'memory_available': 12 * 1024**3, 'memory_total': 16 * 1024**3, 'cpu_cores': 4}):
            for target, inflight in [('manager', 0), ('alpha', 1)]:
                capacity = self.client.get('/api/config/dataset-capacity', headers={'X-Instance-ID': target})
                self.assertEqual(capacity.status_code, 200, capacity.json)
                self.assertEqual(capacity.json, dict(configured_limit=64, effective_limit=51, inflight=inflight,
                                                     memory_limited=True))
        with patch('webapp.throughput.resource_limits', return_value={
                'memory_available': 64 * 1024**2, 'memory_total': 1024**3, 'cpu_cores': 4}):
            capacity = self.client.get('/api/config/dataset-capacity', headers={'X-Instance-ID': 'alpha'})
            self.assertEqual(capacity.json, dict(configured_limit=64, effective_limit=1, inflight=1,
                                                 memory_limited=True))

        headers = {**self.headers, 'X-Instance-ID': 'alpha'}
        paused = workbench_action(self, job, 'pause', headers)
        self.assertEqual(paused.status_code, 200, paused.json)
        alpha_card = cards()['alpha']
        self.assertEqual((alpha_card['paused'], alpha_card['stop_requested'], alpha_card['transferring']), (True, False, 1))
        self.assertFalse(cards()['beta']['paused'])
        self.assertIsNone(claim(self.a, job))
        beta_next = claim(self.b, job)
        self.assertIsNotNone(beta_next)

        stopped = workbench_action(self, job, 'stop', headers)
        self.assertEqual(stopped.status_code, 200, stopped.json)
        self.assertTrue(cards()['alpha']['cleaning_temporary'])
        self.assertIsNone(claim(self.a, job))
        early = workbench_action(self, job, 'start', headers)
        self.assertEqual(early.status_code, 409, early.json)
        cancellation = Event()
        cancellation.set()
        run_one(self.a, lambda: ({}, self.root), alpha, cancellation=cancellation)
        settle(self.b, *beta)
        settle(self.b, *beta_next)
        with self.manager.connect() as db:
            item = db.execute(select(dataset_objects).where(dataset_objects.c.seq == alpha[1]['seq'])).mappings().one()
            self.assertEqual((item['state'], item['attempts']), ('queued', 0))
            receipts = list(db.execute(select(dataset_delivery_receipts.c.instance_id)).scalars())
            self.assertEqual(receipts, ['beta', 'beta'])
        with patch('webapp.fleet_routes.rpc') as preflight:
            resumed = self.client.put('/api/instances/alpha', json={'action': 'resume'}, headers=self.headers)
            self.assertEqual(resumed.status_code, 200, resumed.json)
            preflight.assert_not_called()
        self.assertIsNotNone(claim(self.a, job))

    def test_header_reports_each_instance_session_and_discards_previous_session_after_resume(self):
        from webapp.tasks.datasets.metrics import read_session
        from webapp.fleet import database_time
        from webapp.progress_cache import ProgressCache
        from tests.test_progress_cache import MemoryRedis

        cache = ProgressCache(self.manager.db.url, client=MemoryRedis())
        self.manager.progress_cache = cache
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            response = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='Fixture', name='Dataset rates', storage={'storage_mode': 'test'}), headers=self.headers)
        self.assertEqual(response.status_code, 201, response.json)
        job = response.json['id']

        for instance in ('alpha', 'beta'):
            chosen = choose_task(self, job, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(chosen.status_code, 200, chosen.json)

        def control(action, instance):
            result = workbench_action(self, job, action, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(result.status_code, 200, result.json)

        def readings(instance, *, preview=False):
            query = {'summary': '1', **({'job_id': job} if preview else {})}
            response = self.client.get('/api/jobs/workbench', query_string=query,
                                       headers={'X-Instance-ID': instance})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['dataset']['id'], job)
            return response.json['dataset_metrics']

        control('start', 'alpha')
        self.assertIsNone(claim(self.b, job))
        control('start', 'beta')
        scan, _, owner = claim(self.a, job)
        save_page(self.a, scan, owner, [object_row(job, n, n * 1_000_000) for n in range(1, 6)], None)
        settle(self.a, *claim(self.a, job))
        settle(self.b, *claim(self.b, job))
        old = claim(self.a, job)
        cache.publish_dataset_speed('alpha', 8_000_000)
        cache.publish_dataset_speed('beta', 2_000_000)
        with self.manager.connect() as db:
            now = database_time(db, self.manager.db.mysql)
        with patch('webapp.workbench.database_time', return_value=now + 10):
            alpha, beta = readings('alpha'), readings('beta')
        self.assertEqual((alpha['download_bps'], beta['download_bps']), (8_000_000, 2_000_000))
        self.assertGreater(alpha['output_mbps'], 0)
        self.assertGreater(beta['output_mbps'], alpha['output_mbps'])
        control('pause', 'alpha')
        self.assertIsNotNone(readings('alpha')['output_mbps'])
        self.assertIsNotNone(readings('beta', preview=True)['output_mbps'])
        control('start', 'alpha')
        settle(self.a, *old)
        with self.manager.connect() as db:
            self.assertEqual(read_session(db, job, 'alpha')['bytes'], 0)
            self.assertEqual(read_session(db, job, 'beta')['bytes'], 2_000_000)
        settle(self.b, *claim(self.b, job))
        self.assertGreater(readings('beta')['output_mbps'], 0)

    def test_concurrent_video_and_dataset_starts_share_instance_admission(self):
        from threading import Barrier
        from werkzeug.exceptions import Conflict
        from webapp.tasks.video.jobs import Jobs
        from webapp.workbench import Workbench

        video = Jobs(self.manager).create(dict(customer='Fixture', name='Video', urls='npNnbj46_ik'),
                                          {}, self.root)['id']
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            response = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='Fixture', name='Dataset', storage={'storage_mode': 'test'}),
                headers=self.headers)
        self.assertEqual(response.status_code, 201, response.json)
        dataset = response.json['id']
        self.assertEqual([r['task_type'] for r in self.client.get('/api/jobs/catalog').json['items']],
                         ['huggingface', 'youtube'])
        headers = {**self.headers, 'X-Instance-ID': 'alpha'}
        chosen = choose_task(self, dataset, headers)
        self.assertEqual(chosen.status_code, 200, chosen.json)
        gate = Barrier(2, timeout=10)

        def start_video():
            gate.wait()
            try:
                Workbench(self.manager).control('alpha', 'start', video)
                return 200
            except Conflict:
                return 409

        def start_dataset():
            gate.wait()
            return workbench_action(self, dataset, 'start', headers).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(start_video), pool.submit(start_dataset)
            self.assertCountEqual([a.result(timeout=20), b.result(timeout=20)], [200, 409])

    def test_two_instances_claim_different_objects_and_recover_expired_lease(self):
        with patch.dict(os.environ, {'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}):
            r = self.client.post('/api/jobs/datasets', json=dict(source='nvidia/fixture',
                customer='测试客户', name='多实例任务', storage=TOS),
                headers=self.headers)
        self.assertEqual(r.status_code, 201, r.json)
        identity = r.json['id']
        for instance in ('alpha', 'beta'):
            response = start_dataset(self, identity, {**self.headers, 'X-Instance-ID': instance})
            self.assertEqual(response.status_code, 200, response.json)
        scan = claim(self.a, identity)
        save_page(self.a, scan[0], scan[2], [object_row(identity, 1)], 'next-page')
        scan = claim(self.b, identity)
        self.assertEqual(scan[0]['cursor'], 'next-page')
        save_page(self.b, scan[0], scan[2], [object_row(identity, 1), object_row(identity, 2)], None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(lambda store: claim(store, identity), (self.a, self.b)))
        self.assertNotEqual(a[1]['seq'], b[1]['seq'])
        settle(self.b, *b)
        with self.manager.connect() as db:
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == a[1]['seq']).values(lease_until=0))
        reassigned = claim(self.b, identity)
        self.assertEqual(reassigned[1]['seq'], a[1]['seq'])
        self.assertNotEqual(reassigned[2], a[2])
        with self.assertRaises(LeaseLost):
            settle(self.a, *a)
        settle(self.b, *reassigned)
        with self.assertRaises(LeaseLost):
            settle(self.b, *reassigned)
        with self.manager.connect() as db:
            result = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == identity)).mappings().one()
            receipts = db.execute(select(dataset_delivery_receipts.c.instance_id,
                dataset_delivery_receipts.c.size).order_by(dataset_delivery_receipts.c.object_seq)).all()
        self.assertEqual((result['state'], result['total'], result['busy'], result['completed_bytes']), ('complete', 2, 0, 200))
        self.assertEqual(receipts, [('beta', 100), ('beta', 100)])


class MySQLNemoScanTests(test_mysql.StandaloneMySQLFixture, unittest.TestCase):
    test_nemo_resume_and_review_preserve_receipts_and_compare_paths = (
        DatasetPageTests.test_nemo_resume_and_review_preserve_receipts_and_compare_paths)
    test_retry_file_preserves_nemo_scan_and_rejects_legacy_layout = (
        DatasetPageTests.test_retry_file_preserves_nemo_scan_and_rejects_legacy_layout)
    test_nemo_can_deliver_before_scan_completes_without_finishing_early = (
        DatasetPageTests.test_nemo_can_deliver_before_scan_completes_without_finishing_early)
    test_delete_large_manifest_defers_bounded_cleanup = DatasetPageTests.test_delete_large_manifest_defers_bounded_cleanup
    test_local_dataset_publishes_into_the_selected_instance_directory = (
        DatasetPageTests.test_local_dataset_publishes_into_the_selected_instance_directory)


class MySQLDatasetFleetTests(test_mysql.MySQLFixture, DatasetFleetTests):
    def setUp(self):
        test_mysql.MySQLFixture.setUp(self)
        self.url = self.store.db.url
        self.setup_fleet()
        for app in self.apps.values():
            self.addCleanup(app.extensions['task_store'].db.engine.dispose)
