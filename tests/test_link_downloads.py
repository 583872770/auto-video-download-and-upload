"""直链清单、实例准入、流式下载和交付回执。"""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Thread
import unittest
from unittest.mock import patch

from sqlalchemy import select

from tests import test_mysql, test_scale
from tests.test_datasets import start_dataset, workbench_action
from webapp.database import dataset_delivery_receipts, dataset_objects
from webapp.tasks.datasets.activity import file_records
from webapp.tasks.datasets.sources import links
from webapp.tasks.datasets.transfer import claim, run_one


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith('/go'):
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

    def post(self, text, mode='local', suffix=''):
        return self.client.post(self.endpoint + suffix, headers=self.headers, json=dict(
            source_type='links', name='直链', customer='Fixture', links_text=text,
            storage=dict(storage_mode=mode, path=str(self.root / 'out'), dir='')))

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

    def test_batch_import_draft_and_concurrent_claims(self):
        text = '\ufeff' + '\r\n'.join(f'https://example.org/file.bin?id={i}' for i in range(100))
        text += '\n\n https://example.org/file.bin?id=0#fragment\n'
        with patch.object(links.socket, 'getaddrinfo', side_effect=AssertionError):
            preview = self.post(text, suffix='/source')
            self.assertEqual(preview.json, dict(files=100, duplicates=1, bytes=None))
            identity = self.create(text)
        detail = self.client.get('/api/jobs/' + identity).json
        self.assertEqual((detail['task_type'], detail['state'], detail['total']), ('links', 'draft', 100))
        self.assertIsNone(claim(self.store, identity))
        with self.store.connect() as db:
            rows = db.execute(select(dataset_objects)).mappings().all()
        self.assertEqual(len({r['path'] for r in rows}), 100)
        self.assertEqual({r['url'] for r in rows}, set(text.lstrip('\ufeff').splitlines()[:100]))
        self.assertEqual(start_dataset(self, identity, self.headers).status_code, 200)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claimed = list(pool.map(lambda _: claim(self.store, identity), range(8)))
        self.assertEqual(len({row[1]['seq'] for row in claimed}), 8)
        self.assertEqual(workbench_action(self, identity, 'pause', self.headers).status_code, 200)
        self.assertIsNone(claim(self.store, identity))

    def test_invalid_line_does_not_create_partial_job(self):
        for url in ('ftp://example.org/file', 'https://foo:pass@example.org/file', 'not a url',
                    'http://localhost/a', 'http://127.0.0.1/', 'http://[::1]/', 'http://10.1.2.3/'):
            response = self.post('https://example.org/ok\n\n' + url)
            self.assertEqual(response.status_code, 400)
            self.assertIn('第 3 行', response.json['error'])
        self.assertEqual(self.post('\n').status_code, 400)
        self.assertEqual(self.post('https://example.org/ok', 'ks3').status_code, 400)
        self.assertEqual(self.client.get('/api/jobs/catalog').json['items'], [])

    def test_long_signed_url_is_plaintext_and_excluded_from_file_pages(self):
        prefix = 'https://example.org/a.bin?signature='
        url = prefix + '签' * (8192 - len(prefix))
        identity = self.create(url)
        with self.store.connect() as db:
            row = db.execute(select(dataset_objects)).mappings().one()
            for logs in (False, True):
                record = db.execute(file_records(include_logs=logs)).mappings().one()
                self.assertNotIn('url', record)
                self.assertEqual(json.loads(record['source_meta']), {'line': 1, 'size_estimated': True})
        self.assertEqual(row['url'], url)
        page = self.client.get(f'{self.endpoint}/{identity}/objects?state=queued')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('signature=', page.text)
        self.assertEqual(self.post(url + 'x').status_code, 400)
        self.assertEqual(self.post(url.replace('example.org', '例子.测试')).status_code, 400)

    def test_download_and_test_processing(self):
        base = self.serve_files()
        previous = None
        for mode in ('local', 'test'):
            identity = self.create(base + '/go.bin?signature=hide-me', mode)
            self.assertEqual(start_dataset(self, identity, self.headers, previous).status_code, 200)
            previous = identity
            work = claim(self.store, identity)
            seen = []
            run_one(self.store, lambda: ({'proxy_mode': 'direct'}, self.root), work, received=seen.append)
            detail = self.client.get('/api/jobs/' + identity).json
            self.assertEqual((detail['state'], detail['completed_bytes'], detail['total_bytes']),
                             ('complete', 7, 7), detail)
            self.assertEqual(sum(seen), 7)
            root = self.root / 'out'
            if mode == 'test':
                root = root / 'test-datasets' / identity
            self.assertEqual((root / 'links' / identity / 'go.bin').read_bytes(), b'' if mode == 'test' else b'fixture')
            log = self.client.get(f'{self.endpoint}/{identity}/objects/{work[1]["seq"]}/log')
            self.assertEqual(log.status_code, 200)
            self.assertNotIn('hide-me', log.text)
            self.assertFalse(log.json['size_estimated'])
            self.assertEqual(log.json['source_line'], 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute(select(dataset_delivery_receipts.c.size)).scalars().all(), [7, 7])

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
            self.assertIsNone(db.execute(select(dataset_delivery_receipts)).first())
        self.assertEqual(states, {'page': 'failed', 'blocked': 'failed', 'truncated': 'queued'})
        self.assertEqual(list((self.root / 'out' / 'links' / identity).iterdir()), [])


class SQLiteFixture:
    setUp = test_scale.ScaleTests.setUp


class LinkTests(LinkContract, SQLiteFixture, unittest.TestCase):
    pass


class LinkMySQLTests(LinkContract, test_mysql.StandaloneMySQLFixture, unittest.TestCase):
    pass
