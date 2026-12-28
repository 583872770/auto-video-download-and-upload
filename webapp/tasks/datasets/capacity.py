"""直链文件的实例内并发控制。只有持有调度锁的线程更新状态。"""
from collections import Counter, deque
from dataclasses import dataclass
import time

import psutil

from webapp.config.schema import DEFAULTS
from webapp.tasks.datasets.sources import dataset_source
from webapp.tasks.storage.workspace import MIB
from webapp.resource_pressure import (CPU_HIGH, CPU_RECOVER, IO_HIGH, PRESSURE_SAMPLES,
                                      memory_thresholds, sample_io_pressure)


MAX_FILE_CONCURRENCY = 2**31 - 1
MAX_AUTOMATIC_WORKERS = 16
SAMPLE_SECONDS = 2
RECOVERY_SECONDS = 10
START_LIMIT = 32


@dataclass(frozen=True)
class Capacity:
    limit: int
    reason: str = ''


def automatic_workers(resources):
    return min(MAX_AUTOMATIC_WORKERS, max(4, int(resources['cpu_cores'] * 2)))


def worker_capacity(resources):
    # 对象存储按两路分片传输估算，覆盖源站和 SDK 的缓冲。直链走单独的反馈控制。
    budget = min(resources['memory_available'] // 3, resources['memory_total'] // 4)
    return max(1, min(MAX_FILE_CONCURRENCY, int(budget // (80 * MIB)))), automatic_workers(resources)


def file_capacity_limits(resources, config, source_type):
    key = dataset_source(source_type).concurrency_key
    requested = config.get(key, DEFAULTS[key]) or automatic_workers(resources)
    if source_type == 'links':
        return initial_capacity(resources, requested).limit, requested
    maximum, _ = worker_capacity(resources)
    return min(maximum, requested), requested


def memory_bounds(total):
    # 小容器不能沿用高于自身容量的绝对水位。恢复线高于降容线，避免频繁反复调整。
    low, recover = memory_thresholds(total)
    return min(low, total / 4), min(recover, total * .4)


def initial_capacity(resources, requested):
    low, recover = memory_bounds(resources['memory_total'])
    available = resources['memory_available']
    if available < low:
        return Capacity(1, 'memory')
    # 小容器先少量开工，后续按真实水位试探，不按固定单文件开销封顶。
    start = 4 if available < 512 * MIB else 8 if available < 1024 * MIB else START_LIMIT
    if available < recover:
        start = min(start, 8)
    reason = 'memory' if available < recover else 'ramp'
    return Capacity(min(start, requested), reason if requested > start else '')


def sample():
    from webapp.throughput import cgroup_paths, resource_limits
    values = {**resource_limits(), **sample_io_pressure(), 'cpu_percent': psutil.cpu_percent(None)}
    slots = MAX_FILE_CONCURRENCY
    for path in cgroup_paths():
        # 只看有配额的组，避免把整台宿主机的累计消耗除以容器的核数。
        try:
            quota, period = (path / 'cpu.max').read_text().split()
            cores = int(quota) / int(period)
            if 0 < cores <= values.get('quota_cores', float('inf')):
                stats = (path / 'cpu.stat').read_text()
                values['cpu_usec'] = int(stats.split('usage_usec ')[1].splitlines()[0])
                values['quota_cores'] = cores
        except (OSError, ValueError, IndexError, ZeroDivisionError):
            pass
        # 每个文件最多新增一个执行线程和一个续租线程，为其他工作预留线程。
        try:
            free = int((path / 'pids.max').read_text()) - int((path / 'pids.current').read_text())
            slots = min(slots, (free - 8) // 2)
        except (OSError, ValueError):
            pass
    try:
        import resource
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft != resource.RLIM_INFINITY:
            # 套接字、输出文件与短时校验句柄，另给日志和数据库留出余量。
            slots = min(slots, (soft - psutil.Process().num_fds() - 32) // 3)
    except (ImportError, AttributeError, OSError, psutil.Error):
        pass
    values['free_slots'] = max(0, slots)
    return values


class LinkCapacity:
    def __init__(self, job):
        self.job = job
        self.snapshot = None
        self.results = Counter()
        self.previous = None
        self.last = 0
        self.cpu_hits = self.io_hits = 0
        self.hold_until = 0
        self.pressure = ''
        self.awaiting_success = False
        self.windows = deque(maxlen=3)
        self.next_source_cut = 0
        self.last_cut_limit = None

    def record(self, job, result):
        # 仅计入本轮任务已结算的文件。重定向、取消、失租及永久错误不参与故障率。
        if job == self.job and result:
            self.results[result] += 1

    def current(self, configured):
        # 设置接口在本实例内读取不可变快照，不参与采样，避免页面轮询改变调度。
        snapshot = self.snapshot
        if snapshot:
            tick, setting, value = snapshot
            if setting == configured and 0 <= time.monotonic() - tick < 10:
                return value
        return None

    def update(self, configured, used, now):
        if self.snapshot and now - self.last < SAMPLE_SECONDS:
            tick, setting, value = self.snapshot
            if setting != configured:
                # 保存更低的上限立即生效，调高时仍等下一个采样窗口，不能跳过保护期。
                target = configured or automatic_workers(self.previous)
                value = Capacity(target) if target <= value.limit else Capacity(value.limit, value.reason or 'ramp')
                self.snapshot = (tick, configured, value)
            return value.limit
        values = sample()
        requested = configured or automatic_workers(values)
        if not self.snapshot:
            value = initial_capacity(values, requested)
        else:
            value = self.adjust(values, requested, used, now)
        ceiling = used + values.get('free_slots', MAX_FILE_CONCURRENCY)
        if ceiling < value.limit:
            value = Capacity(ceiling, 'system')
        self.previous = values
        self.last = now
        self.snapshot = (now, configured, value)
        return value.limit

    def adjust(self, values, requested, used, now):
        limit = min(requested, self.snapshot[2].limit)
        cpu = values['cpu_percent']
        elapsed = now - self.last
        if (elapsed > 0 and 'cpu_usec' in values and 'cpu_usec' in self.previous
                and values['quota_cores'] == self.previous['quota_cores']):
            delta = values['cpu_usec'] - self.previous['cpu_usec']
            cpu = max(cpu, delta / (elapsed * 10000 * values['quota_cores']))
        io = values.get('io_pressure') or 0
        self.cpu_hits = self.cpu_hits + 1 if cpu >= CPU_HIGH else 0
        self.io_hits = self.io_hits + 1 if io >= IO_HIGH else 0
        low, recover = memory_bounds(values['memory_total'])
        available = values['memory_available']
        errors, success = self.results['source'], self.results['ok']
        # 一批同时结算可能集中上报超时。连续两个有错误的窗口且近期占比达到
        # 20% 才小幅收缩；当前窗口至少一半失败时快速保护。空闲后的旧样本不参与。
        while self.windows and now - self.windows[0][0] >= 3 * SAMPLE_SECONDS:
            self.windows.popleft()
        self.windows.append((now, errors, success))
        recent_errors = sum(e for _, e, _ in self.windows)
        recent_ok = sum(n for _, _, n in self.windows)
        severe = errors >= 3 and errors >= success
        sustained = (len(self.windows) >= 2 and self.windows[-2][1] > 0 and errors > 0
                     and recent_errors >= 3 and recent_errors * 4 >= recent_ok)
        source_busy = severe or sustained
        reason = ''
        if available < low:
            reason = 'memory'
        elif self.results['disk']:
            reason = 'disk'
        elif source_busy:
            reason = 'source'
        elif self.cpu_hits >= PRESSURE_SAMPLES:
            reason = 'cpu'
        elif self.io_hits >= PRESSURE_SAMPLES:
            reason = 'io'
        # 冷却期间已有成功响应也算恢复信号，避免大文件必须恰好在采样时完成。
        if source_busy:
            self.awaiting_success = True
        elif success:
            self.awaiting_success = False
        self.results.clear()
        if reason:
            self.pressure = reason
            self.hold_until = now + RECOVERY_SECONDS
            if available < low / 2:
                return Capacity(1, reason)
            # 等待在途文件自然收尾，避免同一波延迟错误在每次采样时都触发降容。
            if reason == 'source':
                if used <= limit and now >= self.next_source_cut:
                    self.last_cut_limit = limit
                    self.next_source_cut = now + RECOVERY_SECONDS
                    limit = max(1, limit // 2 if severe else limit * 4 // 5)
            elif used <= limit or reason == 'memory':
                limit = max(1, limit // 2 if reason in ('memory', 'disk') else limit * 3 // 4)
            return Capacity(limit, reason)
        if limit == 0:
            return Capacity(1, 'ramp')
        if limit >= requested:
            if now >= self.hold_until:
                self.pressure = ''
            return Capacity(requested)
        if now < self.hold_until:
            return Capacity(limit, self.pressure)
        if available < recover:
            return Capacity(limit, 'memory')
        if cpu >= CPU_RECOVER or io >= IO_HIGH:
            return Capacity(limit, 'cpu' if cpu >= CPU_RECOVER else 'io')
        # 只有现有容量已被使用时才继续扩张。空队列和退避等待不会积累突发额度。
        if self.awaiting_success or (errors and errors * 4 >= success):
            return Capacity(limit, 'source')
        if used + success < limit:
            return Capacity(limit, 'ramp')
        step = max(1, min(START_LIMIT, limit // (4 if self.pressure else 2)))
        # 接近上次出错的并发数时降低增长幅度，避免恢复后马上回到拥塞点。
        if self.last_cut_limit and limit >= self.last_cut_limit * .75:
            step = min(step, max(1, limit // 10))
        limit = min(requested, limit + step)
        if self.last_cut_limit and limit >= min(requested, self.last_cut_limit):
            self.last_cut_limit = None
        if limit == requested:
            self.pressure = ''
        return Capacity(limit, 'ramp' if limit < requested else '')
