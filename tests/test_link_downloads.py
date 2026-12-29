"""直链清单、实例准入、流式下载和交付回执。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import uuid
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

from tests import test_mysql, test_scale
from tests.test_datasets import start_dataset, workbench_action
from webapp.database import dataset_delivery_receipts, dataset_objects, dataset_jobs, link_failures, link_manifest_chunks
from webapp.tasks.datasets.activity import FileActivity, file_records
from webapp.tasks.datasets import link_imports
from webapp.tasks.datasets.sources import links
from webapp.tasks.datasets.transfer import claim, run_one


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith('/redirect-error'):
            self.send_response(302)
            self.send_header('Location', '/bad-gateway?signature=private-redirect')
        elif self.path.startswith('/bad-gateway'):
            self.send_response(502)
            self.send_header('Retry-After', '120')
        elif self.path.startswith('/go'):
            self.send_response(302)
            self.send_header('Location', '/content')
        elif self.path == '/page':
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
        elif self.path == '/blocked':
            self.send_response(302)
            self.send_header('Location', 'http://169.254.169.254/secret')
        elif self.path == '/chunks':
            self.send_response(200)
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            self.wfile.write(b'7\r\nfixture\r\n0\r\n\r\n')
            return
        elif self.path == '/truncated':
            self.send_response(200)
            self.send_header('Content-Length', '20')
        else:
            self.send_response(200)
            self.send_header('Content-Length', '7')
        self.end_headers()
        self.wfile.write(b'fixture')


class LinkContract:
    endpoint = '/api/jobs/datasets'

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            'VIDEO_ACCOUNT_ENCRYPTION_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA='}))

    def begin(self, size, mode='local'):
        result = self.client.post(self.endpoint + '/link-imports', headers=self.headers, json=dict(
            id=uuid.uuid4().hex,size=size,source_type='links',name='直链',customer='Fixture',
            storage=dict(storage_mode=mode,path=str(self.root/'out'),dir='')))
        self.assertEqual(result.status_code, 202, result.json)
        return result.json['id']

    def send(self, token, offset, data):
        from webapp.tasks.datasets.link_imports import gzip
        compressed=gzip.compress(data,compresslevel=1)
        return self.client.post(f'{self.endpoint}/link-imports/{token}?offset={offset}',
                                headers=self.headers, data=compressed, content_type='application/gzip')

    def post(self, text, mode='local'):
        data = text.encode()
        token = self.begin(len(data),mode)
        result = self.send(token, 0, data)
        return self.publish(token, mode) if result.status_code == 200 else result

    def publish(self, token, mode='local'):
        from webapp.tasks.datasets.link_imports import process_next
        for _ in range(1000):
            with self.store.connect() as db:
                state=db.execute(select(link_imports.uploads.c.state).where(link_imports.uploads.c.job_id==token)).scalar()
                row=db.execute(select(link_imports.uploads.c.error).where(link_imports.uploads.c.job_id==token)).first()
            if state=='published': return type('Published',(),{'status_code':201,'json':{'id':token}})()
            if state=='failed': return type('Failed',(),{'status_code':400,'json':{'error':row.error}})()
            process_next(self.store)
        return type('Pending',(),{'status_code':409,'json':{'error':'上传尚未完成'}})()

    def create(self, text, mode='local'):
        response = self.post(text, mode)
        self.assertEqual(response.status_code, 201, response.json)
        return response.json['id']

    def serve_files(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        public = links.public_address
        # 仅在本测试中放行夹具监听地址。重定向仍必须经过同一地址校验。
        self.enterContext(patch.object(links, 'public_address', lambda ip: str(ip) == '127.0.0.1' or public(ip)))
        return f'http://127.0.0.1:{server.server_port}'

    def test_file_url_is_loaded_on_demand_for_active_and_failed_rows(self):
        from webapp.tasks.datasets.errors import TransferError
        from webapp.tasks.datasets.transfer import settle

        original = 'https://example.org/file.bin?signature=private-value&part=1'
        identity = self.create(original)
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)

        work = claim(self.store, identity)
        running = self.client.get(f'{self.endpoint}/{identity}/objects?state=running').json['items'][0]
        self.assertNotIn('url', running)
        copied = self.client.get(f'{self.endpoint}/{identity}/objects/{running["seq"]}/url')
        self.assertEqual((copied.status_code, copied.json), (200, {'url': original}))
        self.assertIn('no-store', copied.headers['Cache-Control'])

        settle(self.store, *work, error=TransferError('fixture', retry=False))
        failed = self.client.get(f'{self.endpoint}/{identity}/objects?state=failed').json['items'][0]
        self.assertNotIn('url', failed)
        copied = self.client.get(f'{self.endpoint}/{identity}/objects/{failed["seq"]}/url')
        self.assertEqual((copied.status_code, copied.json), (200, {'url': original}))

    def test_batch_claims_and_mixed_settlement_keep_distinct_leases(self):
        from webapp.tasks.datasets.transfer import claim_links, settle_links, FileResult, LeaseLost
        from webapp.tasks.datasets.errors import TransferError
        from webapp.tasks.datasets.metrics import read_session
        job = self.create('\n'.join(f'https://example.org/{i}.bin' for i in range(50)), 'test')
        self.assertEqual(start_dataset(self, job, self.headers).status_code, 200)
        with ThreadPoolExecutor(max_workers=3) as pool:
            batches = list(pool.map(lambda _: claim_links(self.store, job, 6), range(3)))
        work = [entry for batch in batches for entry in batch]
        self.assertEqual(len({w[1]['seq'] for w in work}), 18)
        self.assertEqual(len({w[2] for w in work}), 18)
        batch = [FileResult(i, owner) for _, i, owner in batches[0]]
        for idx, result in enumerate(batch):
            result.item.update(size=idx+1, verified_size=idx+1, verified_md5='0'*32)
        batch[1].error = TransferError('服务繁忙')
        batch[2].error = TransferError('已删除', retry=False)
        batch[3].stopped = True
        batch[4].owner = 'invalid'
        signals = settle_links(self.store, job, batch + [batch[0]])
        self.assertEqual(signals[:4], [None]*4)
        self.assertIsInstance(signals[4], LeaseLost)
        self.assertEqual(signals[5], None)
        self.assertIsInstance(signals[6], LeaseLost)
        self.assertTrue(all(isinstance(x, LeaseLost) for x in settle_links(self.store, job, batch)))
        with self.store.connect() as db:
            j = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == job)).one()
            self.assertEqual((j.completed, j.failed, j.busy, j.completed_bytes, j.total_bytes), (2, 1, 13, 7, 7))
            self.assertEqual(read_session(db, job, 'local')['bytes'], 7)
            self.assertEqual(sorted(db.execute(select(dataset_delivery_receipts.c.size)).scalars()), [1, 6])
            self.assertEqual(db.execute(select(link_failures.c.object_seq)).scalar_one(), batch[2].item['seq'])
            for idx, attempts in ((1, 1), (3, 0)):
                row = db.execute(select(dataset_objects).where(
                    dataset_objects.c.seq == batch[idx].item['seq'])).one()
                self.assertEqual((row.state, row.attempts, row.owner), ('queued', attempts, None))
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == batch[1].item['seq'])
                       .values(available_at=1))
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == batch[4].item['seq'])
                       .values(lease_until=1))
        again = claim_links(self.store, job, 3)
        self.assertEqual([w[1]['seq'] for w in again[:2]], [batch[4].item['seq'], batch[1].item['seq']])
        self.assertNotEqual(again[0][2], batches[0][4][2])
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(dataset_jobs.c.busy)).scalar_one(), 15)
        self.assertEqual(claim_links(self.store, job, 0), [])

    def test_link_batches_pause_and_transfer_expired_lease_across_instances(self):
        from tests.test_fleet import FleetTests
        from webapp.tasks.datasets.transfer import claim_links, settle_links, FileResult, LeaseLost
        self.url = self.store.db.url
        FleetTests.setup_fleet(self)
        self.store = self.manager
        job = self.create('\n'.join(f'https://cdn.example/{i}.bin' for i in range(9)), 'test')
        alpha = {**self.headers, 'X-Instance-ID': 'alpha'}
        beta = {**self.headers, 'X-Instance-ID': 'beta'}
        for headers in (alpha, beta):
            self.assertEqual(start_dataset(self, job, headers).status_code, 200)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(lambda node: claim_links(node, job, 4), (self.a, self.b)))
        self.assertEqual(len({i['seq'] for _, i, _ in a + b}), 8)
        self.assertEqual(workbench_action(self, job, 'pause', alpha).status_code, 200)
        self.assertEqual(claim_links(self.a, job, 4), [])
        with self.store.connect() as db:
            db.execute(dataset_objects.update().where(dataset_objects.c.seq == a[0][1]['seq']).values(lease_until=0))
        b.extend(claim_links(self.b, job, 4))
        self.assertEqual(b[4][1]['seq'], a[0][1]['seq'])

        def finish(node, work):
            batch = []
            for _, item, owner in work:
                item.update(size=7, verified_size=7, verified_md5='0'*32)
                batch.append(FileResult(item, owner))
            return settle_links(node, job, batch)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(finish, self.a, a), pool.submit(finish, self.b, b)
            signals = first.result()
            self.assertIsInstance(signals[0], LeaseLost)
            self.assertEqual(signals[1:], [None]*3)
            self.assertEqual(second.result(), [None]*6)
        with self.store.connect() as db:
            counts = db.execute(select(dataset_delivery_receipts.c.instance_id, func.count()).group_by(
                dataset_delivery_receipts.c.instance_id)).all()
            self.assertEqual(dict(counts), {'alpha': 3, 'beta': 6})
            row = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == job)).one()
            self.assertEqual((row.completed, row.busy, row.completed_bytes, row.state), (9, 0, 63, 'complete'))

    def test_batch_rollback_does_not_repeat_placeholder_write(self):
        from sqlalchemy.exc import OperationalError
        from webapp.tasks.datasets import transfer
        from webapp.tasks.datasets.transfer import claim_links, settle_links, FileResult
        job = self.create('https://example.org/a.bin\nhttps://example.org/b.bin', 'test')
        self.assertEqual(start_dataset(self, job, self.headers).status_code, 200)
        items = [FileResult(item, owner, placeholder=self.root / item['path'])
                 for _, item, owner in claim_links(self.store, job, 2)]
        for result in items:
            result.item.update(size=7, verified_size=7, verified_md5='0'*32)
        record = transfer.metrics.record_delivery
        calls = 0

        def conflict(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OperationalError(None, None, Exception(1213, 'deadlock'))
            return record(*args)

        with patch.object(transfer.metrics, 'record_delivery', side_effect=conflict), \
             patch.object(transfer, 'save_placeholder', wraps=transfer.save_placeholder) as save:
            self.assertEqual(settle_links(self.store, job, items), [None, None])
            self.assertEqual((calls, save.call_count), (2, 2))
        with self.store.connect() as db:
            row = db.execute(select(dataset_jobs)).one()
            self.assertEqual((row.state, row.completed, row.completed_bytes, row.busy), ('complete', 2, 14, 0))
            self.assertEqual(db.execute(select(func.count()).select_from(dataset_delivery_receipts)).scalar_one(), 2)

    def test_large_import_cross_chunk_dedup_and_cleanup(self):
        # 同时超过原先文件和条数上限，且大量大小写相同的文件名跨事务冲突。
        chunks = [b''.join(f'https://example.org/a.bin?i={i}&s={"z"*390}\r\n'.encode()
                           for i in range(start, start + 1000)) for start in range(0, 11000, 1000)]
        chunks.append(chunks[0].splitlines()[0] + b'#fragment\nhttps://example.org/A.BIN')
        token = self.begin(sum(map(len, chunks)))
        offset = 0
        for chunk in chunks:
            result = self.send(token, offset, chunk)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(self.send(token, offset, chunk).json, result.json)
            offset += len(chunk)
        self.assertEqual(result.json, dict(received=offset))
        self.assertEqual(self.client.get('/api/jobs/catalog').json['items'], [])
        self.assertEqual(self.publish(token).status_code, 201)
        with self.store.connect() as db:
            imported=db.execute(select(link_imports.uploads.c.files,link_imports.uploads.c.duplicates,
                link_imports.uploads.c.lines).where(link_imports.uploads.c.job_id==token)).one()
        self.assertEqual(imported,(11001,1,11002))
        self.assertEqual(self.publish(token).status_code, 201)
        link_imports.clean_expired(self.store, seconds=10)
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(link_imports.uploads)).first())
            payloads = db.execute(select(link_manifest_chunks.c.payload).where(
                link_manifest_chunks.c.job_id == token).order_by(link_manifest_chunks.c.chunk_no)).scalars().all()
            names = [row['path'] for payload in payloads for row in link_imports.link_manifest.decoded_chunk(payload)]
            self.assertEqual(len({name.casefold() for name in names}), 11001)
        page = self.client.get(f'{self.endpoint}/{token}/objects?state=queued').json
        self.assertEqual((page['total'], page['items']), (11001, []))

    def test_partial_import_cannot_publish_or_overwrite(self):
        first = '\ufeffhttps://example.org/测试\n\n'.encode()
        token = self.begin(1102929108)
        self.assertEqual(self.send(token, 0, first).status_code, 200)
        self.assertEqual(self.publish(token).status_code, 409)
        self.assertEqual(self.send(token, 0, first.replace(b'org', b'com')).status_code, 409)
        self.assertEqual(self.send(token, len(first)+1, first).status_code, 409)
        too_big=b'\x00'*(5*1024*1024+1)
        self.assertEqual(self.client.post(f'{self.endpoint}/link-imports/{token}?offset={len(first)}',
            headers=self.headers,data=too_big,content_type='application/gzip').status_code,413)
        for invalid in (b'bad\n', b'\xff\n'):
            with self.assertRaisesRegex(ValueError,'第 3 行'):
                links.parse_chunk(invalid,len(first),2)
        self.assertEqual(self.client.get(f'{self.endpoint}/{token}/objects?state=queued').status_code, 404)
        self.client.delete(f'{self.endpoint}/link-imports/{token}', headers=self.headers)
        self.assertEqual(self.send(token, len(first), first).status_code, 409)
        link_imports.clean_expired(self.store)
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(dataset_objects)).first())
            self.assertIsNone(db.execute(select(link_manifest_chunks)).first())

    def test_compressed_upload_stages_until_background_submit_and_recovers(self):
        from webapp.tasks.datasets.link_imports import process_next
        urls=[f'https://example.org/file.bin?id={i}&q={"x"*620}' for i in range(9000)]
        payload=('\r\n'.join(urls)+'\r\n').encode()
        token=self.begin(len(payload))
        offset=0
        while offset<len(payload):
            part=payload[offset:offset+4*1024*1024]
            if offset+len(part)<len(payload):part=part[:part.rfind(b'\n')+1]
            response=self.send(token,offset,part)
            self.assertEqual(response.status_code,200,response.json)
            offset+=len(part)
            with self.store.connect() as db:
                self.assertIsNone(db.execute(select(dataset_objects.c.seq).where(
                    dataset_objects.c.job_id==token)).first())
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(link_imports.uploads.c.state).where(
                link_imports.uploads.c.job_id==token)).scalar(),'importing')
            self.assertIsNotNone(db.execute(select(link_imports.chunks.c.start_byte).where(
                link_imports.chunks.c.import_id==db.execute(select(link_imports.uploads.c.id).where(
                    link_imports.uploads.c.job_id==token)).scalar())).first())
        original=link_imports.parse_chunk
        calls=[0]
        def interrupt_after_commit(*args):
            calls[0]+=1
            if calls[0]==2:
                raise ValueError('simulated process interruption')
            return original(*args)
        with patch.object(link_imports,'parse_chunk',side_effect=interrupt_after_commit):
            process_next(self.store)
        with self.store.connect() as db:
            row=db.execute(select(link_imports.uploads.c.state,link_imports.uploads.c.processed)
                .where(link_imports.uploads.c.job_id==token)).one()
        self.assertEqual(row.state,'failed')
        self.assertGreater(row.processed,0)
        link_imports.control(self.store,'',token,retry=True)
        for _ in range(1000):
            process_next(self.store)
            with self.store.connect() as db:
                state=db.execute(select(link_imports.uploads.c.state).where(
                    link_imports.uploads.c.job_id==token)).scalar()
            if state=='published':break
        self.assertEqual(state,'published')
        detail=self.client.get('/api/jobs/'+token)
        self.assertEqual((detail.json['state'],detail.json['total']),('draft',len(urls)))
        link_imports.clean_expired(self.store, seconds=10)
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(link_imports.chunks.c.start_byte)).first())
            self.assertEqual(sum(db.execute(select(link_manifest_chunks.c.row_count).where(
                link_manifest_chunks.c.job_id == token).order_by(link_manifest_chunks.c.chunk_no)).scalars()),
                len(urls))

    def test_batch_import_draft_and_concurrent_claims(self):
        text = '\ufeff' + '\r\n'.join(f'https://example.org/file.bin?id={i}' for i in range(100))
        text += '\n\n https://example.org/file.bin?id=0#fragment\n'
        with patch.object(links.socket, 'getaddrinfo', side_effect=AssertionError):
            token = self.begin(len(text.encode()))
            preview = self.send(token, 0, text.encode())
            self.assertEqual(preview.status_code,200)
            identity = self.publish(token).json['id']
        detail = self.client.get('/api/jobs/' + identity).json
        self.assertEqual((detail['task_type'], detail['state'], detail['total']), ('links', 'draft', 100))
        self.assertIsNone(claim(self.store, identity))
        with self.store.connect() as db:
            rows = db.execute(select(dataset_objects)).mappings().all()
            payloads = db.execute(select(link_manifest_chunks.c.payload).where(
                link_manifest_chunks.c.job_id == identity).order_by(link_manifest_chunks.c.chunk_no)).scalars().all()
        self.assertEqual(rows, [])
        records = [record for payload in payloads for record in link_imports.link_manifest.decoded_chunk(payload)]
        self.assertEqual(len({r['path'] for r in records}), 100)
        self.assertEqual({r['url'] for r in records}, set(text.lstrip('\ufeff').splitlines()[:100]))
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claimed = list(pool.map(lambda _: claim(self.store, identity), range(8)))
        self.assertEqual(len({row[1]['seq'] for row in claimed}), 8)
        self.assertEqual(workbench_action(self, identity, 'pause', self.headers).status_code, 200)
        self.assertIsNone(claim(self.store, identity))

    def test_link_queue_stays_bounded_and_refills_from_manifest(self):
        base = self.serve_files()
        payload = ('\n'.join(f'{base}/file-{number}.bin' for number in range(12)) + '\n').encode()
        token = self.begin(len(payload))
        self.assertEqual(self.send(token, 0, payload).status_code, 200)
        self.assertEqual(self.publish(token).status_code, 201)
        self.assertEqual(start_dataset(self, token, self.headers).status_code, 200)
        with patch.object(link_imports, 'QUEUE_HIGH_WATER', 5), \
                patch.object(link_imports, 'QUEUE_LOW_WATER', 3), \
                patch.object(link_imports, 'QUEUE_BATCH', 2):
            first = claim(self.store, token)
            self.assertIsNotNone(first)
            with self.store.connect() as db:
                counts = dict(db.execute(select(dataset_objects.c.state, func.count()).where(dataset_objects.c.job_id == token)
                    .group_by(dataset_objects.c.state)).all())
            self.assertEqual(counts, {'queued': 4, 'running': 1})
            for _ in range(3):
                item = claim(self.store, token)
                run_one(self.store, lambda: ({'proxy_mode': 'direct'}, self.root), item)
            with self.store.connect() as db:
                before = db.execute(select(func.sum(
                    link_manifest_chunks.c.queued_offset)).where(link_manifest_chunks.c.job_id == token)).scalar_one()
            self.assertEqual(before, 5)
            next_item = claim(self.store, token)
            self.assertIsNotNone(next_item)
            with self.store.connect() as db:
                after = db.execute(select(func.sum(
                    link_manifest_chunks.c.queued_offset)).where(link_manifest_chunks.c.job_id == token)).scalar_one()
                counts = dict(db.execute(select(dataset_objects.c.state, func.count()).where(dataset_objects.c.job_id == token)
                    .group_by(dataset_objects.c.state)).all())
            self.assertEqual(after, 8)
            self.assertLessEqual(sum(counts.values()), 8)

    def test_invalid_line_does_not_create_partial_job(self):
        for url in ('ftp://example.org/file', 'https://foo:pass@example.org/file', 'not a url',
                    'http://localhost/a', 'http://127.0.0.1/', 'http://[::1]/', 'http://10.1.2.3/'):
            response = self.post('https://example.org/ok\n\n' + url)
            self.assertEqual(response.status_code, 400)
            self.assertIn('第 3 行', response.json['error'])
        self.assertEqual(self.post('\n').status_code, 400)
        rejected=self.client.post(self.endpoint+'/link-imports',headers=self.headers,json=dict(
            id=uuid.uuid4().hex,size=29,source_type='links',name='直链',customer='Fixture',
            storage=dict(storage_mode='ks3')))
        self.assertEqual(rejected.status_code,400)
        self.assertEqual(self.client.get('/api/jobs/catalog').json['items'], [])

    def test_long_signed_url_is_plaintext_and_excluded_from_file_pages(self):
        prefix = 'https://example.org/a.bin?signature='
        url = prefix + '签' * (8192 - len(prefix))
        identity = self.create(url)
        with self.store.connect() as db:
            row = db.execute(select(link_manifest_chunks.c.payload).where(
                link_manifest_chunks.c.job_id == identity)).scalar_one()
        manifest = list(link_imports.link_manifest.decoded_chunk(row))
        self.assertEqual(manifest[0]['url'], url)
        page = self.client.get(f'{self.endpoint}/{identity}/objects?state=queued')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('signature=', page.text)
        self.assertEqual(self.post(url + 'x').status_code, 400)
        self.assertEqual(self.post(url.replace('example.org', '例子.测试')).status_code, 400)

    def test_live_size_and_bytes_share_current_lease_without_persisting_unverified_size(self):
        previous = None
        for total, chunks in ((7, [b'fix', b'ture']), (None, [b'fix', b'ture']), (0, [])):
            with self.subTest(total=total):
                identity = self.create('https://example.org/live.bin', 'test')
                self.assertEqual(start_dataset(self, identity, self.headers, previous).status_code, 200)
                previous = identity
                work = claim(self.store, identity)
                activity = FileActivity()
                checked = []
                with self.store.connect() as db:
                    instance = db.execute(select(dataset_objects.c.instance_id).where(
                        dataset_objects.c.seq == work[1]['seq'])).scalar_one()

                def observe(downloaded):
                    self.store.progress_cache.publish_dataset_activity(instance, {work[2]: activity.snapshot()})
                    responses = [
                        self.client.get('/api/workbench/dataset-files', query_string={'job_id': identity}),
                        self.client.get(f'{self.endpoint}/{identity}/objects?state=running'),
                        self.client.get(f'{self.endpoint}/{identity}/objects/{work[1]["seq"]}/log')]
                    for response in responses:
                        self.assertEqual(response.status_code, 200, response.json)
                    rows = [responses[0].json['files'][0], responses[1].json['items'][0], responses[2].json]
                    for row in rows:
                        self.assertEqual((row['size'], row['size_estimated'], row['downloaded_bytes']),
                                         (total or 0, total is None, downloaded))
                    with self.store.connect() as db:
                        self.assertEqual(db.execute(select(dataset_objects.c.size).where(
                            dataset_objects.c.job_id == identity)).scalar_one(), 0)
                        self.assertIsNone(db.execute(select(dataset_delivery_receipts).where(
                            dataset_delivery_receipts.c.object_seq == work[1]['seq'])).first())
                    checked.append(downloaded)

                def stream(*args, **kwargs):
                    observe(0)
                    downloaded = 0
                    for chunk in chunks:
                        yield chunk
                        downloaded += len(chunk)
                        observe(downloaded)

                headers = {} if total is None else {'Content-Length': str(total)}
                response = SimpleNamespace(status=200, headers=headers, chunked=total is None, stream=stream)
                with patch.object(links, 'request_file', return_value=nullcontext(response)) as request:
                    self.assertIsNone(run_one(self.store, lambda: ({}, self.root), work, activity=activity))
                self.assertEqual(request.call_count, 1)
                final = self.client.get(f'{self.endpoint}/{identity}/objects/{work[1]["seq"]}/log').json
                self.assertEqual(checked, [0, 3, 7] if chunks else [0], final)
                self.assertEqual((final['state'], final['size'], final['size_estimated'], final['live']),
                                 ('complete', sum(map(len, chunks)), False, False))
                self.assertNotIn('downloaded_bytes', final)

    def test_download_and_test_processing(self):
        base = self.serve_files()
        previous = None
        for mode in ('local', 'test'):
            identity = self.create(base + '/go.bin?signature=hide-me', mode)
            self.assertEqual(start_dataset(self, identity, self.headers, previous).status_code, 200)
            previous = identity
            work = claim(self.store, identity)
            seen = []
            result = run_one(self.store, lambda: ({'proxy_mode': 'direct'}, self.root), work, received=seen.append)
            self.assertIsNone(result)
            detail = self.client.get('/api/jobs/' + identity).json
            self.assertEqual((detail['state'], detail['completed_bytes'], detail['total_bytes']),
                             ('complete', 7, 7), detail)
            self.assertEqual(sum(seen), 7)
            root = self.root / 'out'
            if mode == 'test':
                root = root / 'test-datasets' / identity
            self.assertEqual((root/'links'/identity/'go.bin').read_bytes(),b'' if mode=='test' else b'fixture')
            log = self.client.get(f'{self.endpoint}/{identity}/objects/{work[1]["seq"]}/log')
            self.assertEqual(log.status_code, 200)
            self.assertNotIn('hide-me', log.text)
            redirect = next(e for e in log.json['logs'] if 'HTTP 302' in e['message'])
            self.assertEqual(redirect['level'], 'info')
            self.assertIn('继续请求目标', redirect['message'])
            self.assertTrue(any('重定向目标开始传输' in e['message'] for e in log.json['logs']))
            self.assertFalse(log.json['size_estimated'])
            self.assertEqual(log.json['source_line'], 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(dataset_delivery_receipts.c.size)).scalars().all(), [7, 7])

    def test_disk_full_at_placeholder_commit_is_not_a_success(self):
        job = self.create(self.serve_files() + '/file.bin', 'test')
        self.assertEqual(start_dataset(self, job, self.headers).status_code, 200)
        with patch('webapp.tasks.datasets.transfer.save_placeholder', side_effect=OSError(errno.ENOSPC, 'full')):
            result = run_one(self.store, lambda: ({}, self.root), claim(self.store, job))
        self.assertIsNone(result)
        with self.store.connect() as db:
            row = db.execute(select(dataset_objects.c.state, dataset_objects.c.attempts)).one()
            self.assertEqual(tuple(row), ('queued', 0))
            self.assertIsNone(db.execute(select(dataset_delivery_receipts)).first())

    def test_gateway_retry_precedes_fresh_links_only_after_backoff(self):
        from webapp.tasks.datasets.transfer import clock
        base = self.serve_files()
        job = self.create('\n'.join(base + '/' + name for name in (
            'bad-gateway', 'redirect-error', 'fresh.bin', 'another.bin')), 'test')
        self.assertEqual(start_dataset(self, job, self.headers).status_code, 200)
        seqs = []
        for stage in ('直链源站', '重定向目标'):
            work = claim(self.store, job)
            seqs.append(work[1]['seq'])
            self.assertIsNone(run_one(self.store, lambda: ({}, self.root), work))
            log = self.client.get(f'{self.endpoint}/{job}/objects/{seqs[-1]}/log')
            self.assertNotIn('private-redirect', log.text)
            self.assertEqual(log.json['state'], 'queued')
            self.assertGreaterEqual(log.json['retry_at'] - log.json['finished_at'], 119)
            event = next(e for e in log.json['logs'] if 'HTTP 502' in e['message'])
            self.assertEqual(event['level'], 'error')
            self.assertIn(stage + '请求失败', event['message'])
        fresh = claim(self.store, job)
        self.assertEqual(fresh[1]['path'], 'fresh.bin')
        run_one(self.store, lambda: ({}, self.root), fresh)
        # 人工推进退避截止时间，第二条更早到期。原清单仍有新文件可领。
        with self.store.connect() as db:
            now = clock(db, self.store)
            for i, seq in enumerate(seqs):
                db.execute(dataset_objects.update().where(dataset_objects.c.seq == seq)
                           .values(available_at=now - 10 - i))
        for seq in reversed(seqs):
            work = claim(self.store, job)
            self.assertEqual((work[1]['seq'], work[1]['attempts']), (seq, 2))
            run_one(self.store, lambda: ({}, self.root), work)
        self.assertEqual(claim(self.store, job)[1]['path'], 'another.bin')

    def test_redirect_target_timeout_is_not_reported_as_redirect_failure(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from webapp.tasks.datasets.activity import FileActivity
        from webapp.tasks.datasets.errors import TransferError
        from webapp.tasks.datasets.external_log import collect

        redirect = SimpleNamespace(status=302, headers={'Location': 'https://example.org/file?signature=private'})
        timeout = links.urllib3.exceptions.ReadTimeoutError(None, '/file?signature=private', 'timeout')
        item = dict(source_meta='{"line": 7}', url='https://example.org/a.bin')
        activity = FileActivity()
        with collect(activity), patch.object(links, 'request_file', side_effect=[nullcontext(redirect), timeout]):
            with self.assertRaisesRegex(TransferError, '重定向目标读取超时') as caught:
                links.LinkSource().download({}, item, {}, None, lambda: None, lambda _: None)
        self.assertTrue(caught.exception.retry)
        logs = activity.snapshot()['logs']
        self.assertEqual([e['level'] for e in logs[-2:]], ['info', 'error'])
        self.assertIn('重定向目标读取超时', logs[-1]['message'])
        self.assertNotIn('signature', str(logs))

    def test_chunked_transfer_counts_received_bytes(self):
        base = self.serve_files()
        identity = self.create(base + '/chunks')
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        run_one(self.store, lambda: ({}, self.root), claim(self.store, identity))
        self.assertEqual((self.root / 'out' / 'links' / identity / 'chunks').read_bytes(), b'fixture')
        self.assertEqual(self.client.get('/api/jobs/' + identity).json['total_bytes'], 7)

    def test_bad_responses_never_publish_and_interruptions_retry(self):
        base = self.serve_files()
        identity = self.create('\n'.join(base + '/' + name for name in ('page', 'blocked', 'truncated')))
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        for _ in range(3):
            run_one(self.store, lambda: ({}, self.root), claim(self.store, identity))
        with self.store.connect() as db:
            states = dict(db.execute(select(dataset_objects.c.path, dataset_objects.c.state)).all())
            failed = db.execute(select(link_failures.c.object_seq, link_failures.c.error)
                                .where(link_failures.c.job_id == identity)).all()
            self.assertIsNone(db.execute(select(dataset_delivery_receipts)).first())
        self.assertEqual(states, {'truncated': 'queued'})
        self.assertEqual(len(failed), 2)
        page = self.client.get(f'{self.endpoint}/{identity}/objects?state=failed')
        self.assertEqual((page.status_code, page.json['total']), (200, 2))
        exported = self.client.get(f'{self.endpoint}/{identity}/objects/export')
        self.assertEqual(exported.status_code, 200)
        urls = exported.text.splitlines()
        self.assertEqual(len(urls), 2)
        self.assertTrue(all(url.startswith(base + '/') for url in urls))
        self.assertTrue(all('\t' not in url and 'signature' not in url for url in urls))
        self.assertEqual(list((self.root / 'out' / 'links' / identity).iterdir()), [])

    def test_link_failure_bulk_retry_is_bounded_and_one_generation(self):
        from webapp.tasks.datasets.errors import TransferError
        from webapp.tasks.datasets.transfer import settle, transaction
        from webapp.tasks.datasets.control import retry_files
        identity = self.create('\n'.join(f'https://example.org/{i}.bin' for i in range(17)))
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        def fail_one():
            job, item, owner = claim(self.store, identity)
            settle(self.store, job, item, owner, TransferError('夹具失败', retry=False))
        with patch.object(link_imports, 'QUEUE_HIGH_WATER', 5), patch.object(link_imports, 'QUEUE_LOW_WATER', 3), patch.object(link_imports, 'QUEUE_BATCH', 2):
            for _ in range(17):
                fail_one()
            with transaction(self.store) as db:
                job = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == identity).with_for_update()).mappings().one()
                self.assertEqual((job['state'], job['failed']), ('failed', 17))
                retry_files(db, job)
                self.assertIsNone(db.execute(select(dataset_objects.c.seq).where(dataset_objects.c.job_id == identity)).first())
            for _ in range(17):
                fail_one()
                with self.store.connect() as db:
                    self.assertLessEqual(db.execute(select(func.count()).select_from(dataset_objects)
                        .where(dataset_objects.c.job_id == identity)).scalar(), 5)
            self.assertIsNone(claim(self.store, identity))
        failed = self.client.get(f'{self.endpoint}/{identity}/objects?state=failed').json
        self.assertEqual(failed['total'], 17)
        seq = failed['items'][0]['seq']
        log = self.client.get(f'{self.endpoint}/{identity}/objects/{seq}/log')
        self.assertEqual(log.status_code, 200, log.json)
        response = self.client.post(f'{self.endpoint}/{identity}/control', headers=self.headers,
                                   json=dict(action='retry_file', seq=seq))
        self.assertEqual(response.status_code, 200, response.json)
        work = claim(self.store, identity)
        self.assertEqual((work[1]['seq'], work[1]['attempts']), (seq, 1))

    def test_link_failures_cursor_and_sparse_export(self):
        from webapp.tasks.datasets.errors import TransferError
        from webapp.tasks.datasets.transfer import settle
        identity = self.create('\n'.join(f'https://example.org/a{i}.dat' for i in range(113)))
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        for _ in range(113):
            job, item, owner = claim(self.store, identity)
            settle(self.store, job, item, owner, TransferError('fixture', retry=False))
        seen, before = [], None
        for page in range(1, 4):
            result = self.client.get(f'{self.endpoint}/{identity}/objects?state=failed&page={page}' +
                                     (f'&before={before}' if before else '')).json
            seen.extend(item['seq'] for item in result['items'])
            before = result['next_before']
        self.assertEqual((len(seen), len(set(seen)), before), (113, 113, None))
        exported = self.client.get(f'{self.endpoint}/{identity}/objects/export').text.splitlines()
        self.assertEqual(len(set(exported)), 113)
        self.assertTrue(all(url.startswith('https://example.org/') for url in exported))

    def test_manifest_build_resume_keeps_seq_and_published_chunks(self):
        from webapp.tasks.datasets.link_imports import process_next
        identity = self.begin(len(data := ('\n'.join(f'https://example.org/{i}.bin' for i in range(6201))).encode()))
        self.send(identity, 0, data)
        commit = link_imports.commit_manifest_chunk
        calls = []
        def interrupt(*args):
            if len(calls) == 1:
                raise ValueError('fixture interruption')
            commit(*args)
            calls.append(args[3])
        with patch.object(link_imports, 'commit_manifest_chunk', side_effect=interrupt):
            process_next(self.store)
        with self.store.connect() as db:
            row = db.execute(select(link_imports.uploads).where(link_imports.uploads.c.job_id == identity)).first()
            self.assertEqual((row.state, row.written, row.next_chunk), ('failed', 2000, 1))
            original = db.execute(select(link_manifest_chunks.c.payload).where(link_manifest_chunks.c.job_id == identity)).scalar_one()
        link_imports.control(self.store, '', identity, retry=True)
        with patch.object(link_imports, 'parse_chunk', side_effect=AssertionError('must reuse sorted checkpoint')):
            self.assertEqual(self.publish(identity).status_code, 201)
        with self.store.connect() as db:
            shards = db.execute(select(link_manifest_chunks).where(link_manifest_chunks.c.job_id == identity)
                                .order_by(link_manifest_chunks.c.chunk_no)).all()
        self.assertEqual(shards[0].payload, original)
        seqs = [item['seq'] for shard in shards for item in link_imports.link_manifest.checked_rows(shard)]
        self.assertEqual(seqs, list(range(row.first_seq, row.first_seq + 6201)))

    def test_name_collision_with_original_suffix_and_cross_source_seq(self):
        from webapp.tasks.datasets.object_ids import allocate
        from webapp.tasks.datasets.transfer import transaction
        identity = self.create('https://example.org/a.bin?1\nhttps://example.org/a.bin?2\nhttps://example.org/a_2.bin')
        with self.store.connect() as db:
            shard = db.execute(select(link_manifest_chunks).where(link_manifest_chunks.c.job_id == identity)).one()
            names = [item['path'].casefold() for item in link_imports.link_manifest.checked_rows(shard)]
        self.assertEqual(len(set(names)), 3)
        with transaction(self.store) as db:
            first = allocate(db, self.store, 100000000)
            second = allocate(db, self.store, 3)
        self.assertGreater(first, shard.last_seq)
        self.assertEqual(second, first + 100000000)


    def test_recent_success_retention_and_delete_keep_all_receipts(self):
        from webapp.tasks.datasets.transfer import heartbeat, settle, transaction
        from webapp.tasks.datasets.cleanup import finish
        from webapp.tasks.datasets.control import delete_job
        identity = self.create('\n'.join(f'https://example.org/{i}.bin' for i in range(610)))
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        held = claim(self.store, identity)
        def success(work):
            job, item, owner = work
            item.update(size=7, verified_size=7, verified_md5='0' * 32)
            settle(self.store, job, item, owner)
        # 持有首条任务时模拟正常执行器续租，避免慢磁盘把排序断言变成租约超时测试。
        with heartbeat(self.store, *held):
            for _ in range(609):
                success(claim(self.store, identity))
            success(held)
        with self.store.connect() as db:
            row = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == identity)).mappings().one()
            self.assertEqual((row['state'], row['completed']), ('complete', 610))
            self.assertLessEqual(db.execute(select(func.count()).select_from(dataset_objects)
                .where(dataset_objects.c.job_id == identity)).scalar_one(), 599)
            self.assertEqual(db.execute(select(func.count()).select_from(dataset_delivery_receipts)).scalar_one(), 610)
        page = self.client.get(f'{self.endpoint}/{identity}/objects?state=complete').json
        self.assertEqual((len(page['items']), page['total'], page['items'][0]['seq']), (50, 610, held[1]['seq']))
        with transaction(self.store) as db:
            delete_job(db, self.store, row, row['name'])
        from webapp.tasks.datasets.cleanup import clean_next
        while clean_next(self.store, lambda: ({'proxy_mode': 'direct'}, self.root)):
            pass
        for _ in range(10):
            with transaction(self.store) as db:
                if finish(db, identity):
                    break
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(link_manifest_chunks).where(link_manifest_chunks.c.job_id == identity)).first())
            self.assertEqual(db.execute(select(func.count()).select_from(dataset_delivery_receipts)).scalar_one(), 610)

    def test_import_lease_lost_cannot_publish_or_write(self):
        from webapp.tasks.datasets.transfer import transaction
        identity = self.begin(len(data := b'https://example.org/a.bin'))
        self.send(identity, 0, data)
        upload, owner = link_imports.claim_chunk(self.store)
        with transaction(self.store) as db:
            db.execute(link_imports.uploads.update().where(link_imports.uploads.c.id == upload.id)
                .values(owner='other-worker'))
        self.assertFalse(link_imports.update_progress(self.store, upload, owner, lines=99))
        with self.assertRaises(link_imports.ImportLeaseLost):
            link_imports.commit_manifest_chunk(self.store, upload, owner, 0, 1, [b'{}'], 2)
        with self.store.connect() as db:
            self.assertIsNone(db.execute(select(link_manifest_chunks).where(link_manifest_chunks.c.job_id == identity)).first())



class LinkWorkerTests(unittest.TestCase):
    def test_writer_routes_results_and_survives_failed_commit(self):
        from concurrent.futures import Future
        from webapp.tasks.datasets.settlements import LinkWriter
        from webapp.tasks.datasets.transfer import LeaseLost

        calls = []

        def commit(job_id, items):
            calls.append((job_id, items))
            if job_id == 'failed':
                raise RuntimeError('写入失败')
            if job_id == 'missing':
                return []
            return items

        writer = LinkWriter(commit)
        pending = [Future() for _ in range(4)]
        # 启动前排入同一批，确定性覆盖不同任务混排、部分失租和写库异常。
        for (job, item), done in zip([('a', 'ok'), ('failed', 'disk'), ('a', LeaseLost()), ('missing', 'ok')],
                                     pending, strict=True):
            writer.queue.put((job, item, done))
        with writer:
            self.assertEqual(pending[0].result(timeout=5), 'ok')
            with self.assertRaisesRegex(RuntimeError, '写入失败'):
                pending[1].result(timeout=5)
            with self.assertRaises(LeaseLost):
                pending[2].result(timeout=5)
            with self.assertRaisesRegex(RuntimeError, '文件数'):
                pending[3].result(timeout=5)
            self.assertEqual(writer.submit('a', 'source'), 'source')
        self.assertEqual([(job, len(rows)) for job, rows in calls],
                         [('a', 2), ('failed', 1), ('missing', 1), ('a', 1)])
        self.assertFalse(writer.thread.is_alive())

    def test_directory_creation_race_requires_confirmed_path(self):
        from pathlib import PureWindowsPath
        from webapp.tasks.datasets.destinations.local import resolves_to_self

        path = PureWindowsPath('C:/links/file.dat')
        extended = PureWindowsPath('//?/C:/links/file.dat')
        elsewhere = PureWindowsPath('C:/outside/file.dat')
        with patch.object(PureWindowsPath, 'resolve', create=True, side_effect=[extended, path]):
            self.assertTrue(resolves_to_self(path))
        for results in ([extended, elsewhere], [extended, extended], [elsewhere]):
            with patch.object(PureWindowsPath, 'resolve', create=True, side_effect=results):
                self.assertFalse(resolves_to_self(path))


class SQLiteFixture:
    setUp = test_scale.ScaleTests.setUp


class LinkTests(LinkContract, SQLiteFixture, unittest.TestCase):
    pass


class LinkMySQLTests(LinkContract, test_mysql.StandaloneMySQLFixture, unittest.TestCase):
    def test_first_import_after_legacy_auto_increment_uses_integer_sequences(self):
        # 历史清单已回收，但 MySQL 仍保留较高的自增起点。首次导入应直接发布成功。
        with self.store.connect() as db:
            db.exec_driver_sql('ALTER TABLE dataset_objects AUTO_INCREMENT = 14375096')
        job = self.create('https://example.org/a.bin\nhttps://example.org/b.bin')
        with self.store.connect() as db:
            shard = db.execute(select(link_manifest_chunks).where(link_manifest_chunks.c.job_id == job)).one()
            rows = link_imports.link_manifest.checked_rows(shard)
        self.assertEqual([item['seq'] for item in rows], [14375096, 14375097])
        self.assertTrue(all(type(item['seq']) is int for item in rows))
