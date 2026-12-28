from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from webapp.tasks.datasets.capacity import Capacity, LinkCapacity, sample
from webapp.tasks.datasets.errors import LinkSourceUnavailable, TransferError
from webapp.tasks.datasets.sources import links
from webapp.tasks.storage.workspace import MIB


class LinkCapacityTests(unittest.TestCase):
    def setUp(self):
        self.values = dict(cpu_cores=4, memory_total=7538*MIB, memory_available=3740*MIB,
                           cpu_percent=15, io_pressure=None)
        self.control = LinkCapacity('current')
        self.probe = self.enterContext(patch('webapp.tasks.datasets.capacity.sample',
                                             side_effect=lambda: dict(self.values)))

    def tick(self, now, used, target=100):
        return self.control.update(target, used, now)

    def test_ramp_uses_demand_and_honors_edits_between_samples(self):
        self.assertEqual(self.tick(0, 0), 32)
        self.assertEqual(self.tick(2, 0), 32)
        self.assertEqual(self.tick(4, 32), 48)
        self.assertEqual(self.tick(6, 48), 72)
        self.assertEqual(self.tick(8, 72), 100)
        self.assertEqual(self.tick(8.1, 100, 14), 14)
        self.assertEqual(self.tick(8.2, 100), 14)
        self.assertEqual(self.probe.call_count, 5)
        self.assertEqual(self.tick(9, 100, 0), 8)
        with patch('webapp.tasks.datasets.capacity.time.monotonic', return_value=10):
            self.assertEqual(self.control.current(0), Capacity(8))
            self.assertIsNone(self.control.current(100))
        with patch('webapp.tasks.datasets.capacity.time.monotonic', return_value=19):
            self.assertIsNone(self.control.current(0))

    def test_small_container_can_exceed_start_but_respects_memory_and_cooldown(self):
        self.values.update(memory_total=512*MIB, memory_available=480*MIB)
        self.assertEqual(self.tick(0, 0), 4)
        self.assertEqual(self.tick(2, 4), 6)
        self.values.update(memory_available=96*MIB)
        self.assertEqual(self.tick(4, 6), 3)
        self.assertEqual(self.control.snapshot[2].reason, 'memory')
        self.values.update(memory_available=180*MIB)
        self.assertEqual(self.tick(14, 3), 3)
        self.values.update(memory_available=48*MIB)
        self.assertEqual(self.tick(16, 3), 1)
        self.values.update(memory_available=480*MIB)
        self.assertEqual(self.tick(24, 1), 1)
        self.assertEqual(self.tick(26, 1), 2)

    def test_container_cpu_and_io_need_separate_consecutive_samples(self):
        self.values.update(quota_cores=.5, cpu_usec=0)
        self.tick(0, 0)
        self.values.update(io_pressure=25)
        self.assertEqual(self.tick(2, 32), 32)
        self.values.update(io_pressure=0)
        for i in (1, 2, 3):
            self.values.update(cpu_usec=i*950000)
            self.assertEqual(self.tick(2 + i*2, 32), 32 if i < 3 else 24)
        self.assertEqual(self.control.snapshot[2], Capacity(24, 'cpu'))
        self.values.update(io_pressure=25)
        for now in (10, 12, 14):
            self.tick(now, 24)
        self.assertEqual(self.control.snapshot[2], Capacity(18, 'io'))

    def test_errors_are_per_job_and_source_recovery_needs_success(self):
        self.tick(0, 0)
        for _ in range(5):
            self.control.record('other', 'source')
            self.control.record('current', None)
        self.control.record('current', 'source')
        for _ in range(6):
            self.control.record('current', 'ok')
        self.assertEqual(self.tick(2, 26), 48)
        for _ in range(3):
            self.control.record('current', 'source')
        for _ in range(12):
            self.control.record('current', 'ok')
        self.assertEqual(self.tick(4, 33), 48)
        for _ in range(3):
            self.control.record('current', 'source')
        self.assertEqual(self.tick(6, 45), 24)
        self.assertEqual(self.tick(16, 24), 24)
        self.assertEqual(self.control.snapshot[2].reason, 'source')
        self.control.record('current', 'ok')
        self.assertEqual(self.tick(18, 23), 30)
        self.control.record('current', 'disk')
        self.assertEqual(self.tick(20, 28), 15)
        self.assertEqual(self.control.snapshot[2].reason, 'disk')

    def test_moderate_pressure_holds_then_reduces_once_and_recovers_gently(self):
        self.tick(0, 0)
        self.assertEqual(self.tick(2, 32), 48)
        for tick, expected in [(4, 48), (6, 38), (8, 38), (10, 38)]:
            for _ in range(3):
                self.control.record('current', 'source')
            for _ in range(9):
                self.control.record('current', 'ok')
            self.assertEqual(self.tick(tick, 32), expected)
        self.control.record('current', 'ok')
        self.assertEqual(self.tick(14, 38), 38)
        self.assertEqual(self.tick(20, 38), 41)
        self.assertEqual(self.tick(22, 41), 45)

    def test_system_headroom_limits_new_claims_only(self):
        self.values.update(free_slots=0)
        self.assertEqual(self.tick(0, 0), 0)
        self.assertEqual(self.control.snapshot[2].reason, 'system')
        self.values.update(free_slots=3)
        self.assertEqual(self.tick(2, 0), 1)
        self.assertEqual(self.tick(4, 1), 2)
        self.values.update(free_slots=0)
        self.assertEqual(self.tick(6, 2), 2)

    def test_linux_group_sample_reserves_threads_and_reads_quota(self):
        with TemporaryDirectory() as directory:
            group = Path(directory)
            for name, value in [('pids.max', '50'), ('pids.current', '20'),
                                ('cpu.max', '50000 100000'), ('cpu.stat', 'usage_usec 12345')]:
                (group / name).write_text(value)
            with patch('webapp.throughput.cgroup_paths', return_value=[group]):
                measured = sample()
            self.assertEqual(measured['quota_cores'], .5)
            self.assertEqual(measured['cpu_usec'], 12345)
            self.assertEqual(measured['free_slots'], 11)

    def test_http_rate_limit_is_temporary_but_missing_file_is_permanent(self):
        item = dict(source_meta='{"line": 3}', url='https://example.org/file')
        for status, temporary in ((429, True), (408, True), (502, True), (404, False)):
            response = SimpleNamespace(status=status, headers={'Retry-After': '60'})
            with patch.object(links, 'request_file', return_value=nullcontext(response)):
                with self.assertRaises(TransferError) as caught:
                    links.LinkSource().download({}, item, {}, None, lambda: None, lambda _: None)
            self.assertEqual(isinstance(caught.exception, LinkSourceUnavailable), temporary)
            self.assertEqual(caught.exception.retry, temporary)
            if temporary:
                self.assertEqual(caught.exception.retry_after, 60)
