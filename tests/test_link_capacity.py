from concurrent.futures import Future
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from webapp.tasks.datasets.capacity import file_capacity_limits
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources import links
from webapp.tasks.datasets import transfer


class LinkCapacityTests(unittest.TestCase):
    def test_fixed_concurrency_ignores_resource_pressure_and_starts_at_saved_limit(self):
        for resources in ({}, dict(cpu_cores=.25, memory_total=128*1024**2,
                                   memory_available=1024, cpu_percent=100, io_pressure=100, free_slots=0),
                          dict(cpu_cores=64, memory_total=256*1024**3, memory_available=200*1024**3)):
            for requested in (1, 32, 64, 100, 256):
                with self.subTest(resources=resources, requested=requested):
                    self.assertEqual(file_capacity_limits(resources, dict(links_file_concurrency=requested), 'links'),
                                     (requested, requested))
        self.assertEqual(file_capacity_limits({}, {}, 'links'), (64, 64))

    def test_scheduler_fills_saved_limit_and_applies_edits_without_ramp(self):
        # 运行真实调度循环，阻塞文件 Future；验证首次补齐、完成后补位和调低时的在途保留。
        class StopScheduler(BaseException):
            pass

        config = dict(links_file_concurrency=64)
        store = SimpleNamespace(fleet=None, directory=Path('.'), progress_cache=Mock())
        selected = SimpleNamespace(id='job', source_type='links', paused=False,
                                   selection_state='running', state='transferring')
        pool = Mock()
        pool.__enter__ = Mock(return_value=pool)
        pool.__exit__ = Mock(return_value=False)
        files = []
        turns = []

        def submit(fn, *args, **kwargs):
            future = Future()
            if fn != transfer.clean_next:
                files.append(future)
            return future

        def claim(store, job, count):
            return [(dict(id=job), dict(started_at=0), f'owner-{len(files)+i}') for i in range(count)]

        def wait(pending, **kwargs):
            turns.append(len(pending))
            if len(turns) == 1:
                self.assertEqual(len(files), 64)
                for future in pending[:7]:
                    future.set_result(None)
                config['links_file_concurrency'] = 100
            elif len(turns) == 2:
                self.assertEqual(len(files), 107)
                for future in pending[:95]:
                    future.set_result(None)
                config['links_file_concurrency'] = 3
            else:
                self.assertEqual(len(files), 107)
                raise StopScheduler()

        pool.submit.side_effect = submit
        with patch.object(transfer, 'file_lock', return_value=nullcontext(True)), \
             patch.object(transfer, 'LinkWriter', return_value=nullcontext(Mock())), \
             patch.object(transfer, 'ThreadPoolExecutor', return_value=pool), \
             patch.object(transfer.threading, 'Thread') as thread, \
             patch.object(transfer, 'selection', return_value=selected), \
             patch.object(transfer, 'local_manifest_job', return_value=None), \
             patch.object(transfer, 'claim_links', side_effect=claim), \
             patch.object(transfer, 'wait', side_effect=wait), \
             patch('webapp.throughput.resource_limits', side_effect=AssertionError('直链不应采样容量')):
            transfer.start_worker(store, lambda: (config, None))
            with self.assertRaises(StopScheduler):
                copy_context().run(thread.call_args.kwargs['target'])
        self.assertEqual(turns, [64, 100, 5])

    def test_http_retry_policy_is_independent_of_file_concurrency(self):
        item = dict(source_meta='{"line": 3}', url='https://example.org/file')
        for status, temporary in ((429, True), (408, True), (502, True), (403, False), (404, False)):
            response = SimpleNamespace(status=status, headers={'Retry-After': '60'})
            with patch.object(links, 'request_file', return_value=nullcontext(response)):
                with self.assertRaises(TransferError) as caught:
                    links.LinkSource().download({}, item, {}, None, lambda: None, lambda _: None)
            self.assertEqual(caught.exception.retry, temporary)
            if temporary:
                self.assertEqual(caught.exception.retry_after, 60)
