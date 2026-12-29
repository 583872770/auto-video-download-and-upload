"""工作台和文件清单共用的执行阶段日志。"""
import json
import threading
import time
from collections import deque

from sqlalchemy import func, select

from webapp.database import dataset_file_runs, dataset_objects as objects, download_instance_tasks as assignments
from webapp.database import dataset_jobs as jobs
from webapp.database import dataset_delivery_receipts as receipts
from webapp.database import link_failures
from webapp.tasks.datasets.metrics import DownloadMeter
from webapp.fleet import database_time


MESSAGES = {
    'preparing': '已领取文件，正在检查源文件和目标位置。',
    'downloading': '正在从源站下载文件。',
    'testing': '正在下载并核验文件。',
    'streaming': '正在读取源文件并分段写入目标位置。',
    'saving': '源文件读取完成，正在保存到目标位置。',
    'settling': '正在登记处理结果。',
    'disk_wait': '空间不足，等待重新领取。',
    'stopping': '正在停止并释放文件租约。',
}
TRANSFER_STAGES = ('downloading', 'testing', 'streaming')
ATTEMPT_LOG_LIMIT = 24
HISTORY_LOG_LIMIT = 128
HISTORY_BYTE_LIMIT = 48 * 1024


class FileActivity:
    def __init__(self, started_at=None):
        self.meter = DownloadMeter()
        self.lock = threading.Lock()
        self.started_at = time.time() if started_at is None else started_at
        self.state = 'preparing'
        self.downloaded_bytes = 0
        self.total_size = None
        self.connection = None
        self.logs = deque([dict(time=self.started_at, message=MESSAGES[self.state])], maxlen=ATTEMPT_LOG_LIMIT)

    def set_connection(self, connection):
        # 只保存连接方式及 Clash 节点名，代理地址和认证信息不进入进度缓存。
        with self.lock:
            self.connection = dict(connection) if connection else None

    def set_total_size(self, size):
        # 响应头只用于当前租约的实时展示；完整性核验通过后才写入正式文件大小。
        with self.lock:
            self.total_size = size

    def received(self, size):
        if size > 0:
            # 与 snapshot 保持相同锁序，避免采样和接收字节时交叉等待。
            with self.lock:
                self.downloaded_bytes += size
                self.meter.received(size)

    def event(self, message, *, level='info', details=''):
        with self.lock:
            self.logs.append(dict(time=time.time(), message=message, level=level, details=details))

    def stage(self, state):
        with self.lock:
            if state != self.state:
                self.state = state
                self.logs.append(dict(time=time.time(), message=MESSAGES[state]))

    def snapshot(self):
        with self.lock:
            speed = self.meter.speed() if self.state in TRANSFER_STAGES else 0
            return dict(state=self.state, started_at=self.started_at, download_bps=speed,
                        downloaded_bytes=self.downloaded_bytes, total_size=self.total_size,
                        connection=dict(self.connection) if self.connection else None, logs=list(self.logs))


def file_run(item, activity, finished_at, message, *, error=None):
    # 结算已校验租约。同一事务保存文件结果和原始阶段日志，旧执行者无法覆盖新执行的记录。
    if activity is None:
        activity = FileActivity(item['started_at'])
    outcome = dict(time=finished_at, message=message)
    if error:
        outcome.update(level='error', details=error[:360])
    entries = [*json.loads(item.get('previous_logs') or '[]'), *activity.snapshot()['logs'], outcome]
    # Text 列按字节限制。保留最近的执行记录，让历史重试有界且不影响结算。
    logs = deque()
    used = 2
    for entry in reversed(entries[-HISTORY_LOG_LIMIT:]):
        line = json.dumps(entry, ensure_ascii=False)
        used += len(line.encode('utf-8')) + 1
        if used > HISTORY_BYTE_LIMIT:
            break
        logs.appendleft(line)
    return dict(object_seq=item['seq'], started_at=activity.started_at,
                finished_at=finished_at, logs='[' + ','.join(logs) + ']')


def live_samples(store, rows):
    # 一页可能包含多个实例，只读取每个实例的一份快照。用租约编号匹配同一次执行。
    instances = {row['instance_id'] for row in rows if row['instance_id'] and row['owner']}
    return {owner: sample for instance in instances
            for owner, sample in store.progress_cache.read_dataset_activity(instance).items()}


def transfer_progress(public, sample):
    # 仅叠加有效租约对应的快照，重试时不继承上一次执行的大小与进度。
    public['downloaded_bytes'] = sample.get('downloaded_bytes')
    if sample.get('total_size') is not None:
        public.update(size=sample['total_size'], size_estimated=False)
    return public


def file_records(*, include_logs=False):
    fields = ('seq', 'path', 'size', 'source_meta', 'state', 'instance_id', 'attempts', 'error', 'owner', 'lease_until', 'available_at')
    columns = [*(objects.c[field] for field in fields), dataset_file_runs.c.started_at,
               func.coalesce(dataset_file_runs.c.finished_at, receipts.c.completed_at).label('finished_at')]
    if include_logs:
        columns.append(dataset_file_runs.c.logs)
    # 旧文件的成功交付时间可由回执提供。分页查询只读取时间，展开单个文件时才取日志文本。
    source = objects.outerjoin(dataset_file_runs, dataset_file_runs.c.object_seq == objects.c.seq).outerjoin(
        receipts, receipts.c.object_seq == objects.c.seq)
    return select(*columns).select_from(source)


def failure_rows(db, identity, failures):
    from webapp.tasks.datasets.link_imports import manifest_records
    records = manifest_records(db, identity, (failure.object_seq for failure in failures))
    for failure in failures:
        item = records[failure.object_seq]
        yield dict(seq=failure.object_seq, path=item['path'], size=0,
            source_meta=json.dumps(dict(line=item['line'], size_estimated=True)), state='failed',
            instance_id=failure.instance_id, attempts=failure.attempts, error=failure.error,
            owner=None, lease_until=0, available_at=0, started_at=None, finished_at=failure.failed_at,
            logs=json.dumps([dict(time=failure.failed_at, message='文件处理失败。', level='error',
                                  details=failure.error)], ensure_ascii=False))


def file_page(db, store, identity, state, requested_page, now, page_size=50, before=None):
    predicate = (objects.c.job_id == identity) & (objects.c.state == state)
    job = db.execute(select(jobs.c.total, jobs.c.completed, jobs.c.failed, jobs.c.busy, jobs.c.cursor)
                     .where(jobs.c.id == identity, jobs.c.source_type == 'links')).first()
    if job and state == 'failed':
        from webapp.tasks.datasets.link_imports import failure_generation
        f = link_failures.c
        query = select(link_failures).where(f.job_id == identity, f.generation == failure_generation(job.cursor))
        if before is not None:
            query = query.where(f.object_seq < before)
        failures = db.execute(query.order_by(f.object_seq.desc()).limit(page_size + 1)).all()
        rows = list(failure_rows(db, identity, failures[:page_size]))
        return dict(items=list(file_history(store, rows, now)), page=requested_page,
                    total_pages=(job.failed + page_size - 1) // page_size, total=job.failed,
                    next_before=rows[-1]['seq'] if len(failures) > page_size else None)
    if job and state in ('queued', 'complete'):
        if state == 'queued':
            total = job.total - job.completed - job.failed - job.busy
            order = (objects.c.seq,)
        else:
            total = job.completed
            order = (dataset_file_runs.c.finished_at.desc(), objects.c.seq.desc())
        rows = db.execute(file_records().where(predicate).order_by(*order).limit(page_size)).mappings().all()
        return dict(items=list(file_history(store, rows, now)), page=1, total_pages=int(total > 0), total=total)
    total = job.busy if job else db.execute(select(func.count()).select_from(objects).where(predicate)).scalar_one()
    total_pages = (total + page_size - 1) // page_size
    page = min(requested_page, max(total_pages, 1))
    offset = (page - 1) * page_size
    if not total:
        return dict(items=[], page=page, total_pages=total_pages, total=total)

    if state == 'running':
        # 当前执行的时间在租约快照里。先给全部执行中的文件排序，再读取本页详情。
        leases = db.execute(select(objects.c.seq, objects.c.instance_id, objects.c.owner, objects.c.lease_until)
                            .where(predicate)).mappings().all()
        active = [row for row in leases if row['lease_until'] > now]
        samples = live_samples(store, active)
        starts = {row['seq']: samples.get(row['owner'], {}).get('started_at') for row in active}

        def ordering(row):
            start = starts.get(row['seq'])
            return start is not None, start or 0, row['seq']

        leases.sort(key=ordering, reverse=True)
        page_ids = [row['seq'] for row in leases[offset:offset + page_size]]
        fetched = db.execute(file_records().where(objects.c.seq.in_(page_ids))).mappings()
        by_id = {row['seq']: row for row in fetched}
        rows = [by_id[seq] for seq in page_ids]
    else:
        # 先排序文件序号和时间，再展开路径、失败原因和交付回执，缩小排序的数据量。
        started_at = dataset_file_runs.c.started_at
        selected = (select(objects.c.seq, started_at).outerjoin(dataset_file_runs,
            dataset_file_runs.c.object_seq == objects.c.seq).where(predicate)
            .order_by(started_at.desc(), objects.c.seq.desc()).limit(page_size).offset(offset).subquery())
        rows = db.execute(file_records().join(selected, selected.c.seq == objects.c.seq)
                          .order_by(selected.c.started_at.desc(), selected.c.seq.desc())).mappings().all()
        samples = {}
    return dict(items=list(file_history(store, rows, now, samples=samples)), page=page,
                total_pages=total_pages, total=total)


def file_history(store, rows, now, *, include_logs=False, samples=None):
    if samples is None:
        samples = live_samples(store, [row for row in rows if row['state'] == 'running' and row['lease_until'] > now])
    for row in rows:
        public = dict(row)
        metadata = json.loads(public.pop('source_meta'))
        public['size_estimated'] = bool(metadata.get('size_estimated'))
        if 'line' in metadata:
            public['source_line'] = metadata['line']
        owner = public.pop('owner')
        lease_until = public.pop('lease_until')
        available_at = public.pop('available_at')
        public['retry_at'] = (available_at or None) if row['state'] == 'queued' and row['error'] else None
        saved_logs = public.pop('logs', None)
        if row['state'] == 'running':
            # 当前时间取实时租约，已结算的尝试仅在打开日志时追加到时间线。
            sample = samples.get(owner, {}) if lease_until > now else {}
            transfer_progress(public, sample)
            public.update(started_at=sample.get('started_at'), finished_at=None)
            if include_logs:
                public.update(logs=[*json.loads(saved_logs or '[]'), *sample.get('logs', [])], live=lease_until > now)
        elif include_logs:
            public.update(logs=json.loads(saved_logs) if saved_logs else [], live=False)
        yield public


def active_files(store, instance, job_id):
    with store.connect() as db:
        now = database_time(db, store.db.mysql)
        # 只读选中实例的有效租约。暂停领取后的在途文件仍保留在清单内。
        rows = db.execute(select(objects.c.seq, objects.c.path, objects.c.size, objects.c.source_meta, objects.c.attempts,
            objects.c.owner, objects.c.instance_id, assignments.c.dataset_state).join(assignments,
                (assignments.c.instance_id == objects.c.instance_id) & (assignments.c.job_id == objects.c.job_id))
            .where(objects.c.instance_id == instance, objects.c.job_id == job_id, objects.c.state == 'running',
                   objects.c.lease_until > now, assignments.c.dataset_state.is_not(None))
            .order_by(objects.c.seq)).mappings().all()
    samples = live_samples(store, rows)
    files = []
    for row in rows:
        # 租约编号随重新领取变化，避免把上一轮执行的速度和日志套到新一轮上。
        sample = samples.get(row['owner'])
        state = sample['state'] if sample else 'claimed'
        if row['dataset_state'] == 'stopping':
            state = 'stopping'
        files.append(transfer_progress(dict(seq=row['seq'], path=row['path'], size=row['size'], attempts=row['attempts'],
            size_estimated=bool(json.loads(row['source_meta']).get('size_estimated')),
            state=state, download_bps=sample['download_bps'] if sample else None,
            started_at=sample.get('started_at') if sample else None,
            logs=sample['logs'][-8:] if sample else []), sample or {}))
    return dict(job_id=job_id, files=files)
