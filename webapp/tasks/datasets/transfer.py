import json
import logging
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from contextvars import copy_context

from sqlalchemy import and_, case, select

from webapp.tasks.datasets import metrics, nemo_scan
from webapp.db_retry import transaction_retry
from webapp.tasks.datasets.sources.link_connections import link_connections
from webapp.tasks.datasets.errors import LinkSourceUnavailable, TransferError
from webapp.account_secrets import AccountSecrets
from webapp.config.schema import DEFAULTS
from webapp.database import dataset_delivery_receipts, dataset_file_runs, link_failures, settings as settings_table
from webapp.database import download_instance_tasks as assignments, dataset_jobs as jobs, dataset_objects as objects
from webapp.diagnostics import event, safe_text
from webapp.disk_budget import DiskPressure, file_lock, is_disk_full
from webapp.fleet import database_time
from webapp.network_proxy import use_proxy
from webapp.clash import ClashError
from webapp.tasks.admission import DATASET_ACTIVE_STATES
from webapp.tasks.datasets.activity import FileActivity, file_run
from webapp.tasks.datasets.settlements import LINK_BATCH, FileResult, LinkWriter
from webapp.tasks.datasets.external_log import collect, record_failure, secret_values
from webapp.tasks.datasets.destinations import DATASET_DESTINATIONS, storage_settings
from webapp.tasks.datasets.destinations.placeholders import save_placeholder, verify_test
from webapp.tasks.datasets.sources import dataset_source
from webapp.tasks.datasets.capacity import LinkCapacity, MAX_FILE_CONCURRENCY, file_capacity_limits
from webapp.tasks.datasets.sources.nemo_http import NemoRateLimited, SourcePacing, source_pacing
from webapp.tasks.datasets.cleanup import clean_next
from webapp.tasks.storage.configuration import CLOUD_MODES


LEASE = 120
LOGGER = logging.getLogger(__name__)


class LeaseLost(Exception):
    pass


class TransferStopped(Exception):
    pass


def clock(db, store):
    return database_time(db, store.db.mysql)


@contextmanager
def transaction(store):
    with store.connect() as db:
        if store.db.sqlite:
            db.exec_driver_sql('BEGIN IMMEDIATE')
        yield db


def selection(store, instance):
    with store.connect() as db:
        return db.execute(select(jobs.c.id, jobs.c.state, jobs.c.source_type, jobs.c.paused,
            assignments.c.dataset_state.label('selection_state'))
            .join(assignments, assignments.c.job_id == jobs.c.id)
            .where(assignments.c.instance_id == instance, assignments.c.dataset_state.is_not(None))).first()


def current_instance(db, store):
    if not store.fleet:
        return 'local'
    row = store.fleet.row(db)
    if not row or row['boot_id'] != store.fleet.boot_id:
        raise LeaseLost()
    return store.fleet.id


def claim(store, job_id, *, local_manifest=False, scan=None, nemo_download_enabled=True):
    with transaction(store) as db:
        # 所有对象结算与认领都先锁任务行。分页、下载和上传均在事务外执行。
        job = db.execute(select(jobs).where(jobs.c.id == job_id).with_for_update()).mappings().first()
        instance = current_instance(db, store)
        assigned = db.execute(select(assignments.c.dataset_state).where(
            assignments.c.job_id == job_id, assignments.c.instance_id == instance)).scalar()
        if not job or job['paused']:
            return None
        allow_transfer = job['source_type'] != 'nemo' or nemo_download_enabled
        stamp = clock(db, store)
        owner = uuid.uuid4().hex
        if job['state'] == 'finalizing':
            if scan is not None or not allow_transfer:
                return None
            local = job['storage_mode'] == 'local'
            slot = instance if local else '*'
            pending = json.loads(job['cursor'])['pending']
            if (assigned not in ('running', 'paused') or local_manifest and not local
                    or slot not in pending or job['scan_until'] > stamp):
                return None
            db.execute(jobs.update().where(jobs.c.id == job_id)
                       .values(scan_owner=owner, scan_instance_id=instance, scan_until=stamp + LEASE))
            return {**job, 'manifest_instance': slot}, None, owner
        if assigned != 'running' or local_manifest:
            return None
        if scan is not False and job['state'] == 'scanning' and job['scan_until'] <= stamp:
            if job['source_type'] == 'nemo':
                job = nemo_scan.claim_directory(db, job, stamp)
            db.execute(jobs.update().where(jobs.c.id == job_id)
                       .values(scan_owner=owner, scan_instance_id=instance, scan_until=stamp + LEASE))
            return dict(job), None, owner
        streaming_scan = job['state'] == 'scanning' and dataset_source(job['source_type']).concurrent_scan
        if not allow_transfer or scan is True or (job['state'] != 'transferring' and not streaming_scan):
            return None
        if job['source_type'] == 'links':
            return next(iter(_reserve_links(db, store, job, instance, stamp, 1)), None)
        available = objects.c.job_id == job_id
        history = select(dataset_file_runs.c.logs).where(dataset_file_runs.c.object_seq == objects.c.seq).scalar_subquery()
        file_with_history = select(objects, history.label('previous_logs'))
        expired = file_with_history.where(available, objects.c.state == 'running',
            objects.c.lease_until <= stamp).order_by(objects.c.lease_until, objects.c.seq).limit(1)
        item = db.execute(expired).mappings().first()
        if not item:
            ready = (available, objects.c.state == 'queued', objects.c.available_at <= stamp)
            queued = file_with_history.where(*ready).order_by(objects.c.available_at, objects.c.seq).limit(1)
            item = db.execute(queued).mappings().first()
        if not item:
            return None
        session = metrics.read_session(db, job_id, instance) or metrics.start_session(db, store, job_id, instance, stamp)
        tries = item['attempts'] + 1
        db.execute(objects.update().where(objects.c.seq == item['seq']).values(
            state='running', instance_id=instance, owner=owner, lease_until=stamp + LEASE,
            attempts=tries, error=None))
        if item['state'] == 'queued':
            db.execute(jobs.update().where(jobs.c.id == job_id).values(
                busy=jobs.c.busy + 1, transfer_started_at=job['transfer_started_at'] or stamp))
        return dict(job), {**item, 'attempts': tries, 'session_id': session['id'], 'started_at': stamp}, owner


def claim_links(store, job_id, slots):
    if slots <= 0:
        return []

    def reserve():
        with transaction(store) as db:
            job = db.execute(select(jobs).where(jobs.c.id == job_id).with_for_update()).mappings().first()
            if not job or job['paused'] or job['state'] != 'transferring' or job['source_type'] != 'links':
                return []
            instance = current_instance(db, store)
            assigned = db.execute(select(assignments.c.dataset_state).where(
                assignments.c.job_id == job_id, assignments.c.instance_id == instance)).scalar()
            if assigned != 'running':
                return []
            return _reserve_links(db, store, job, instance, clock(db, store), min(slots, LINK_BATCH))

    return transaction_retry(reserve)


def _reserve_links(db, store, job, instance, stamp, slots):
    from webapp.tasks.datasets.link_imports import fill_queue
    fill_queue(db, job)
    job_id = job['id']
    # 任务行已锁定。分三次走索引取队首，先回收超时租约，再取到期重试和新文件。
    # 只取当前空位数，不在内存中预领下一批。续租不锁任务行，锁对象后需再次核对到期时间。
    c = objects.c
    head = select(c.seq).where(c.job_id == job_id)
    expired = head.where(c.state == 'running', c.lease_until <= stamp).order_by(c.lease_until, c.seq)
    ready = head.where(c.state == 'queued', c.available_at <= stamp).order_by(c.available_at, c.seq)
    ids = []
    for query in (expired, ready.where(c.available_at > 0), ready.where(c.available_at == 0)):
        ids.extend(db.execute(query.limit(slots - len(ids))).scalars())
        if len(ids) >= slots:
            break
    if not ids:
        return []
    history = select(dataset_file_runs.c.logs).where(dataset_file_runs.c.object_seq == c.seq).scalar_subquery()
    locked = db.execute(select(objects, history.label('previous_logs')).where(
        c.job_id == job_id, c.seq.in_(ids)).order_by(c.seq).with_for_update()).mappings()
    rows = {row['seq']: row for row in locked if row['state'] == 'queued' or
            (row['state'] == 'running' and row['lease_until'] <= stamp)}
    if not rows:
        return []
    session = metrics.read_session(db, job_id, instance) or metrics.start_session(db, store, job_id, instance, stamp)
    owners = {seq: uuid.uuid4().hex for seq in rows}
    changed = db.execute(objects.update().where(c.job_id == job_id, c.seq.in_(list(rows))).values(
        state='running', owner=case(owners, value=c.seq), instance_id=instance,
        attempts=c.attempts + 1, error=None, lease_until=stamp + LEASE)).rowcount
    if changed != len(rows):
        raise LeaseLost()
    added = sum(row['state'] == 'queued' for row in rows.values())
    if added:
        db.execute(jobs.update().where(jobs.c.id == job_id).values(
            busy=jobs.c.busy + added, transfer_started_at=job['transfer_started_at'] or stamp))
    return [(dict(job), {**rows[seq], 'attempts': rows[seq]['attempts'] + 1,
             'session_id': session['id'], 'started_at': stamp}, owners[seq]) for seq in ids if seq in rows]


def lease_where(job, item, owner, stamp):
    if item is None:
        return jobs, and_(jobs.c.id == job['id'], jobs.c.scan_owner == owner, jobs.c.scan_until > stamp)
    return objects, and_(objects.c.seq == item['seq'], objects.c.owner == owner,
                         objects.c.state == 'running', objects.c.lease_until > stamp)


@contextmanager
def heartbeat(store, job, item, owner):
    stop = threading.Event()
    lost = threading.Event()

    def guard():
        if lost.is_set():
            raise LeaseLost()

    def renew():
        while not stop.wait(LEASE / 4):
            try:
                with store.connect() as db:
                    current_instance(db, store)
                    stamp = clock(db, store)
                    table, predicate = lease_where(job, item, owner, stamp)
                    field = 'scan_until' if item is None else 'lease_until'
                    if not db.execute(table.update().where(predicate).values({field: stamp + LEASE})).rowcount:
                        raise LeaseLost()
            except Exception:
                # 续租异常时停止继续上传。结算还会再次校验数据库中的租约。
                lost.set()
                return

    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield guard
    finally:
        stop.set()
        thread.join()


def checked_job(db, store, job, item, owner):
    saved = db.execute(select(jobs).where(jobs.c.id == job['id']).with_for_update()).mappings().first()
    if not saved or saved['state'] == 'deleted':
        raise LeaseLost()
    current_instance(db, store)
    table, predicate = lease_where(job, item, owner, clock(db, store))
    if not db.execute(select(table).where(predicate).with_for_update()).first():
        raise LeaseLost()
    return saved


def save_page(store, job, owner, entries, cursor):
    with transaction(store) as db:
        saved = checked_job(db, store, job, None, owner)
        source = dataset_source(saved['source_type'])
        if saved['total'] and is_legacy_layout(db, saved):
            raise TransferError(source.legacy_error, retry=False)
        # 对象和分页游标在同一个事务提交。重启后从上次成功提交的页继续。
        fresh = {}
        size_change = 0
        matched = 0
        for start in range(0, len(entries), 1000):
            page = entries[start:start + 1000]
            keys = [entry['path_hash'] for entry in page]
            existing = {item['path_hash']: item for item in db.execute(select(
                objects.c.seq, objects.c.path_hash, objects.c.path, objects.c.size, objects.c.content_hash, objects.c.source_meta
            ).where(objects.c.job_id == job['id'], objects.c.path_hash.in_(keys))).mappings()}
            if 'scan_round' in job:
                matched += nemo_scan.record_matches(db, job['scan_round'], (row['seq'] for row in existing.values()))
            for entry in page:
                key = entry['path_hash']
                previous = fresh.get(key) or existing.get(key)
                if previous is None:
                    fresh[key] = entry
                elif merged := source.merge_entry(previous, entry):
                    if key in fresh:
                        fresh[key] = {**previous, **merged}
                    else:
                        size_change += merged.get('size', previous['size']) - previous['size']
                        db.execute(objects.update().where(objects.c.job_id == job['id'],
                            objects.c.path_hash == key).values(**merged))
                        existing[key] = {**previous, **merged}
        if fresh:
            from webapp.tasks.datasets.object_ids import allocate
            rows = list(fresh.values())
            first = allocate(db, store, len(rows))
            db.execute(objects.insert(), [dict(row, seq=first + index) for index, row in enumerate(rows)])
        total = saved['total'] + len(fresh)
        stamp = clock(db, store)
        if 'scan_round' in job:
            cursor = nemo_scan.commit_directory(db, job, cursor, len(entries), len(fresh), matched, stamp)
        scan_complete, cursor = source.scan_result(cursor)
        state = 'scanning'
        started = saved['transfer_started_at']
        finished = None
        if scan_complete:
            if saved['completed'] + saved['failed'] < total:
                state, started = 'transferring', started or stamp
            elif delivers_manifest(saved):
                state, cursor = 'finalizing', manifest_slots(db, store, {**saved, 'cursor': cursor})
            else:
                state, finished = ('failed' if saved['failed'] else 'complete'), stamp
        db.execute(jobs.update().where(jobs.c.id == job['id']).values(
            total=total, total_bytes=saved['total_bytes'] + size_change + sum(entry['size'] for entry in fresh.values()),
            state=state, cursor=cursor, scan_owner=None, scan_instance_id=None, scan_until=0, error=None,
            transfer_started_at=started, finished_at=finished))


def delivers_manifest(job):
    return job['storage_mode'] in dataset_source(job['source_type']).manifest_modes


def is_legacy_layout(db, job):
    source = dataset_source(job['source_type'])
    return source.legacy_error and source.obsolete_entry(db.execute(select(objects.c.source_meta)
        .where(objects.c.job_id == job['id']).order_by(objects.c.seq).limit(1)).scalar())


def manifest_slots(db, store, job):
    progress = json.loads(job['cursor'] or '{}')
    if job['storage_mode'] != 'local':
        return json.dumps({**progress, 'pending': ['*']})
    prefix = metrics.session_prefix(job['id'])
    participants = {key.removeprefix(prefix) for key in db.execute(select(settings_table.c.key).where(
        settings_table.c.key.startswith(prefix, autoescape=True))).scalars()}
    return json.dumps({**progress, 'pending': sorted(participants or {current_instance(db, store)})})


def local_manifest_job(store, instance):
    with store.connect() as db:
        row = db.execute(select(jobs.c.id, jobs.c.cursor).join(assignments, assignments.c.job_id == jobs.c.id)
            .where(jobs.c.state == 'finalizing', jobs.c.storage_mode == 'local', jobs.c.paused == 0,
                jobs.c.scan_until <= clock(db, store), assignments.c.instance_id == instance,
                assignments.c.dataset_state.in_(['running', 'paused']))).first()
        return row.id if row and instance in json.loads(row.cursor)['pending'] else None


def settle(store, job, item, owner, error=None, *, space=False, destination_blocked=False, stopped=False,
           source_url=None, activity=None, placeholder=None, writer=None):
    result = FileResult(item, owner, error, space=space, destination_blocked=destination_blocked,
                        stopped=stopped, source_url=source_url, activity=activity, placeholder=placeholder)
    if item is not None and job['source_type'] == 'links':
        if writer is not None:
            return writer.submit(job['id'], result)
        signal, = settle_links(store, job['id'], [result])
        if isinstance(signal, Exception):
            raise signal
        return signal
    with transaction(store) as db:
        saved = checked_job(db, store, job, item, owner)
        target = jobs.update().where(jobs.c.id == job['id'])
        if item is None:
            if stopped or error:
                nemo_scan.interrupt(db, job, error, stopped, clock(db, store))
            if stopped:
                db.execute(target.values(scan_owner=None, scan_instance_id=None, scan_until=0))
                return
            if saved['state'] == 'finalizing':
                progress = json.loads(saved['cursor'])
                pending = progress['pending']
                if error is None:
                    pending.remove(job['manifest_instance'])
                stamp = clock(db, store)
                state = 'finalizing' if pending else 'failed' if saved['failed'] else 'complete'
                if not pending:
                    del progress['pending']
                db.execute(target.values(state=state, cursor=json.dumps(progress) if progress else None,
                    scan_owner=None, scan_instance_id=None, scan_until=stamp + 45 if error else 0,
                    paused=int(saved['paused'] or error is not None and not error.retry),
                    finished_at=None if pending else stamp, error=str(error) if error else None))
                return
            retry = error.retry
            # 复用无租约时的扫描时间作为退避截止，下一次继续处理同一个游标。
            delay = error.retry_after if isinstance(error, NemoRateLimited) else max(45, error.retry_after)
            db.execute(target.values(state='scanning' if retry else 'scan_failed', scan_owner=None, scan_instance_id=None,
                                     scan_until=clock(db, store) + delay if retry else 0,
                                     error=str(error)))
            return
        _save_results(db, store, saved, clock(db, store), [(0, result)], [None])


def _file_outcome(db, saved, result, stamp, instance):
    item, error, space = result.item, result.error, result.space
    stopped, destination_blocked = result.stopped, result.destination_blocked
    placeholder, source_url = result.placeholder, result.source_url
    meta = None
    size_change = 0
    if not stopped:
        meta, error, size_change = dataset_source(saved['source_type']).settlement_metadata(db, item, error)
        if error is None and placeholder is not None:
            # 先核对清单最新摘要和租约，再保存空文件。数据库提交中断后可复用空文件重试。
            try:
                save_placeholder(placeholder)
            except TransferError as failure:
                error = failure
            except OSError as failure:
                space = is_disk_full(failure)
                error = TransferError('等待当前实例的磁盘空间。' if space else '无法写入测试空文件，请检查保存目录。')
            result.placeholder = None
            result.error, result.space = error, space
    rate_limited = isinstance(error, NemoRateLimited)
    unspent_attempt = space or destination_blocked or stopped or rate_limited
    if stopped:
        state = 'queued'
    elif error is None:
        state = 'complete'
    elif unspent_attempt or (error.retry and item['attempts'] < 5):
        state = 'queued'
    else:
        state = 'failed'
    message = str(error) if error and not stopped else None
    if state == 'failed' and error.retry:
        message += '已用完自动重试次数，可从文件清单手动重试。'
    retry_at = 0
    if state == 'queued' and not stopped:
        # 429 使用源站冷却时长，避免通用退避覆盖限流开关与等待区间。
        delay = error.retry_after if rate_limited else max(
            min(300, 5 * 2 ** min(item['attempts'], 6)), error.retry_after)
        retry_at = stamp + delay
    values = dict(
        state=state, owner=None, lease_until=0,
        instance_id=None if stopped else instance,
        available_at=retry_at, attempts=item['attempts'] - int(unspent_attempt), error=message)
    if meta is not None and state in ('complete', 'failed'):
        if state == 'complete' and meta.get('size_estimated') and 'verified_size' in item:
            meta.pop('size_estimated')
            meta['size'] = str(item['size'])
            values['size'] = item['size']
        meta['downloaded_at'] = int(stamp)
        if source_url:
            meta['source_url'] = source_url
        values['source_meta'] = json.dumps(meta, ensure_ascii=False)
    if state == 'complete':
        outcome = '文件核验完成。' if saved['storage_mode'] == 'test' else '文件交付完成。'
    elif state == 'failed':
        outcome = '文件处理失败。'
    elif stopped:
        outcome = '已停止，文件已返回待领取队列。'
    elif destination_blocked:
        outcome = '目标位置需要处理，文件已返回待领取队列。'
    else:
        outcome = f'本次执行结束，文件将在 {int(values["available_at"] - stamp)} 秒后重新参与领取。'
        if rate_limited:
            outcome += '限流等待不占用自动重试次数。'
    return values, outcome, error, space, size_change


def settle_links(store, job_id, results):
    # 只重试已回滚的数据库事务。占位文件在租约校验后创建一次，重试复用创建结果。
    def commit():
        with transaction(store) as db:
            saved = db.execute(select(jobs).where(jobs.c.id == job_id).with_for_update()).mappings().first()
            if not saved or saved['state'] == 'deleted' or saved['source_type'] != 'links':
                raise LeaseLost()
            instance = current_instance(db, store)
            c = objects.c
            ids = [r.item['seq'] for r in results]
            # 与领取保持相同锁序。过期、已换主或重复提交的结果只拒绝该项。
            rows = db.execute(select(c.seq, c.owner, c.lease_until).where(
                c.job_id == job_id, c.seq.in_(ids), c.state == 'running', c.instance_id == instance
            ).order_by(c.seq).with_for_update()).all()
            stamp = clock(db, store)
            owners = {row.seq: row.owner for row in rows if row.lease_until > stamp}
            accepted = []
            signals = [LeaseLost() for _ in results]
            for index, result in enumerate(results):
                seq = result.item['seq']
                if seq in owners and owners[seq] == result.owner:
                    del owners[seq]
                    accepted.append((index, result))
            if accepted:
                _save_results(db, store, saved, stamp, accepted, signals)
            return signals
    return transaction_retry(commit)


def _save_results(db, store, saved, stamp, accepted, signals):
    # 已先锁定任务及各对象，统一写回状态、日志、回执和任务汇总。其他来源每次仅结算一个文件。
    job_id = saved['id']
    instance = store.fleet.id if store.fleet else 'local'
    updates, failures, runs, receipts = {}, [], [], []
    sessions = Counter()
    size_delta = failed_delta = 0
    blocked = None
    for index, result in accepted:
        item = result.item
        seq = item['seq']
        values, outcome, error, space, size_change = _file_outcome(db, saved, result, stamp, instance)
        state = values['state']
        if result.destination_blocked:
            blocked = str(error)
        if state == 'failed':
            failed_delta += 1
        if state == 'failed' and saved['source_type'] == 'links':
            failures.append(dict(job_id=job_id, object_seq=seq, attempts=item['attempts'],
                instance_id=instance, error=(values['error'] or '下载失败')[:128],
                generation=json.loads(saved['cursor'] or '{}').get('generation', 0), failed_at=stamp))
        else:
            updates[seq] = values
            runs.append(file_run(item, result.activity, stamp, outcome, error=values['error']))
        if state == 'complete':
            receipts.append(dict(object_seq=seq, instance_id=instance, completed_at=stamp, size=item['size']))
            sessions[item['session_id']] += item['size']
            size_delta += size_change
        if saved['source_type'] == 'links' and not result.stopped:
            if space:
                signals[index] = 'disk'
            elif isinstance(error, LinkSourceUnavailable):
                signals[index] = 'source'
            elif state == 'complete':
                signals[index] = 'ok'
            else:
                signals[index] = None
        else:
            signals[index] = None

    if updates:
        # 同批状态不同，未提供的元数据保持原值。相同常量只绑定一次。
        c = objects.c
        changes = {}
        for key in sorted(set().union(*updates.values())):
            fields = {seq: row[key] for seq, row in updates.items() if key in row}
            if len(fields) == len(updates) and len(set(fields.values())) == 1:
                changes[key] = next(iter(fields.values()))
            else:
                changes[key] = case(fields, value=c.seq, else_=c[key])
        changed = db.execute(objects.update().where(c.job_id == job_id, c.seq.in_(list(updates)),
            c.state == 'running').values(**changes)).rowcount
        if changed != len(updates):
            raise LeaseLost()
        db.execute(store.db.upsert(dataset_file_runs, runs, ['object_seq']))
    if failures:
        # 最终失败移出活跃表，保留可按清单序号反查的轻量失败记录。
        ids = [row['object_seq'] for row in failures]
        db.execute(dataset_file_runs.delete().where(dataset_file_runs.c.object_seq.in_(ids)))
        db.execute(link_failures.insert(), failures)
        removed = db.execute(objects.delete().where(objects.c.job_id == job_id,
            objects.c.seq.in_(ids), objects.c.state == 'running')).rowcount
        if removed != len(ids):
            raise LeaseLost()

    completed = saved['completed'] + len(receipts)
    failed = saved['failed'] + failed_delta
    if receipts:
        db.execute(dataset_delivery_receipts.insert(), receipts)
        for session_id, size in sessions.items():
            metrics.record_delivery(db, job_id, instance, session_id, size)
        if saved['source_type'] == 'links' and completed // 100 > saved['completed'] // 100:
            old_ids = db.execute(select(objects.c.seq).join(dataset_file_runs,
                dataset_file_runs.c.object_seq == objects.c.seq).where(objects.c.job_id == job_id,
                objects.c.state == 'complete').order_by(dataset_file_runs.c.finished_at.desc(),
                objects.c.seq.desc()).offset(500).limit(100 + LINK_BATCH)).scalars().all()
            if old_ids:
                db.execute(dataset_file_runs.delete().where(dataset_file_runs.c.object_seq.in_(old_ids)))
                db.execute(objects.delete().where(objects.c.seq.in_(old_ids), objects.c.job_id == job_id))
    parent = saved['state']
    cursor = saved['cursor']
    if parent == 'transferring' and completed + failed == saved['total']:
        if delivers_manifest(saved):
            parent, cursor = 'finalizing', manifest_slots(db, store, saved)
        else:
            parent = 'failed' if failed else 'complete'
    if blocked is not None:
        db.execute(assignments.update().where(assignments.c.job_id == job_id,
            assignments.c.dataset_state == 'running').values(dataset_state='paused'))
    db.execute(jobs.update().where(jobs.c.id == job_id).values(
        state=parent, cursor=cursor, busy=saved['busy'] - len(accepted),
        completed=completed, failed=failed, total_bytes=saved['total_bytes'] + size_delta,
        completed_bytes=saved['completed_bytes'] + sum(sessions.values()),
        paused=int(blocked is not None or saved['paused']),
        finished_at=stamp if parent in ('failed', 'complete') else None,
        error=blocked if blocked is not None else saved['error']))


def run_one(store, settings, claimed, received=None, cancellation=None, activity=None, *, clash=None, writer=None):
    job, item, owner = claimed
    if item is not None and activity is None:
        activity = FileActivity(item['started_at'])
    if item is not None:
        estimated = json.loads(item['source_meta']).get('size_estimated')
        size = ('未知' if not item['size'] else f'约 {item["size"]:,} 字节') if estimated else f'{item["size"]:,} 字节'
        activity.event(f'第 {item["attempts"]} 次尝试，文件清单大小 {size}。')
    error = None
    space = False
    destination_blocked = False
    source_url = None
    placeholder = None
    mode = job['storage_mode']
    count_result = store.workbench_log.count_result if job['source_type'] == 'nemo' else None

    def report(state):
        if activity is not None:
            activity.stage(state)

    with (heartbeat(store, job, item, owner) as check_lease,
          collect(activity, publish=store.workbench_log.write,
                  count_result=count_result) as trace, ExitStack() as stack):
        def guard():
            check_lease()
            if cancellation is not None and cancellation.is_set():
                raise TransferStopped()

        def on_received(size):
            guard()
            if received is not None:
                received(size)
            if activity is not None:
                activity.meter.received(size)

        try:
            guard()
            config, _ = settings()
            if clash is not None or 'proxy_mode' in config:
                uses_nemo_source = job['source_type'] == 'nemo' and job['state'] != 'finalizing'
                route = stack.enter_context(use_proxy(config, clash, nemo=uses_nemo_source))
                if activity is not None:
                    activity.set_connection(route)
            source = dataset_source(job['source_type'])
            secret = AccountSecrets().decrypt(job)
            if trace is not None:
                trace.secrets = tuple(sorted(set(secret_values(secret)), key=len, reverse=True))
            token = source.transfer_credentials(secret)
            storage = storage_settings(job, secret)
            if item is None:
                if job['state'] == 'finalizing':
                    def check_publication():
                        guard()
                        with transaction(store) as db:
                            saved = checked_job(db, store, job, None, owner)
                            assigned = db.execute(select(assignments.c.dataset_state).where(
                                assignments.c.job_id == job['id'],
                                assignments.c.instance_id == current_instance(db, store))).scalar()
                            if saved['paused'] or assigned not in ('running', 'paused'):
                                raise TransferStopped()
                    source.publish_manifest(store, settings, job, storage, guard, check_publication)
                    settle(store, job, None, owner)
                    return
                destination = DATASET_DESTINATIONS.get(mode)
                if destination and destination.probe and job['cursor'] is None:
                    destination.probe(job, secret)
                entries, cursor = source.page(job, secret, guard=guard)
                guard()
                save_page(store, job, owner, entries, cursor)
                return
            if source.obsolete_entry(item['source_meta']):
                destination_blocked = True
                raise TransferError(source.legacy_error, retry=False)
            if mode == 'test':
                report('testing')
                source_url, placeholder = verify_test(store, settings, job, item, storage, token, guard, on_received)
                guard()
            else:
                publish = source.publisher(mode)
                source_url = publish(store, settings, job, item, storage, token, guard, on_received, report)
        except TransferStopped:
            # 先退出传输和临时文件上下文，再释放租约，其他实例才可重新领取。
            report('stopping')
            settle(store, job, item, owner, stopped=True, activity=activity)
            return
        except LeaseLost:
            raise
        except TransferError as failure:
            error = failure
        except ClashError:
            error = TransferError('当前实例代理暂不可用，请检查「网络与代理」。', retry_after=45)
        except DiskPressure as failure:
            error = TransferError(str(failure))
            space = True
        except Exception as failure:
            from webapp.tasks.storage.ks3 import KS3UploadError
            status = getattr(failure, 'status_code', getattr(failure, 'status', None))
            if not isinstance(failure, KS3UploadError):
                record_failure('文件处理异常', failure, file_only=True)
            if is_disk_full(failure):
                error = TransferError('等待当前实例的磁盘空间。')
                space = True
            elif isinstance(failure, KS3UploadError):
                destination_blocked = status in (401, 403)
                error = TransferError(str(failure), retry=failure.retryable)
            elif isinstance(status, int):
                destination_blocked = mode in CLOUD_MODES and item is not None and status in (401, 403)
                message = ('请检查对象存储凭据、地域和桶权限。' if mode in CLOUD_MODES
                           else '源站下载失败，请检查访问权限和凭据。')
                error = TransferError(f'{message}（HTTP {status}）',
                                         retry=status >= 500 or status in (408, 429))
            else:
                # SDK 异常可能携带已签名地址，不写入接口、数据库或日志。
                error = TransferError(f'数据集传输失败（{type(failure).__name__}），请检查凭据、网络和运行环境。')
        if cancellation is not None and cancellation.is_set() and (error is not None or placeholder is not None):
            report('stopping')
            settle(store, job, item, owner, stopped=True, activity=activity)
        else:
            report('disk_wait' if space else 'settling')
            return settle(store, job, item, owner, error, space=space, destination_blocked=destination_blocked,
                          source_url=source_url, activity=activity, placeholder=placeholder, writer=writer)


def nemo_proxy_ready(pacing, config, clash, pending, report_event):
    if not pacing.rotation_pending.is_set():
        return True
    if clash is None or config.get('proxy_mode') != 'clash':
        pacing.rotation_pending.clear()
        return True
    if pending:
        return False
    # 同一出口的并发 429 合并为一次切换。在途租约都已退出，切换不会中断正在读的文件。
    pacing.rotation_pending.clear()
    try:
        switched = clash.rotate_nemo_after_limit()
        if switched:
            previous, current = (' '.join(safe_text(node).splitlines())[:200] for node in switched)
            report_event('nemo_proxy_rotation',
                         message=f'【代理轮换】组学节点从「{previous}」切换到「{current}」，按源站冷却时间重试。')
    except (ClashError, OSError) as error:
        reason = str(error) if isinstance(error, ClashError) else '暂时无法读取或保存代理配置。'
        report_event('nemo_proxy_rotation_failed', message=f'【代理轮换】组学节点切换失败，按源站冷却时间重试。{reason}')
    return True


def start_worker(store, settings, clash=None):
    from webapp.throughput import resource_limits

    def run():
        identity = store.fleet.id if store.fleet else 'local'
        with file_lock(store.directory / 'dataset-worker.lock') as owned:
            if not owned:
                return
            # 一个实例的清单和文件线程共享源站请求节奏。
            pacing = SourcePacing()
            source_pacing.set(pacing)
            meter = metrics.DownloadMeter()
            next_sample = 0
            had_activity = False
            with (link_connections() as connections,
                  LinkWriter(lambda job_id, results: settle_links(store, job_id, results)) as writer,
                  ThreadPoolExecutor(max_workers=MAX_FILE_CONCURRENCY, thread_name_prefix='dataset-transfer') as pool):
                pending = {}
                activities = {}
                pending_lock = threading.Lock()
                scan_future = None
                cleanup = None
                next_cleanup = 0
                cancellation = threading.Event()

                def busy_jobs():
                    with pending_lock:
                        return tuple(set(pending.values()))

                def submit(work):
                    job, item, owner = work
                    activity = FileActivity(item['started_at']) if item is not None else None
                    future = pool.submit(copy_context().run, run_one, store, settings, work,
                                         meter.received, cancellation, activity, clash=clash, writer=writer)
                    pending[future] = job['id']
                    if activity is not None:
                        activities[future] = (owner, activity)
                    return future

                while True:
                    try:
                        now = time.monotonic()
                        for future in tuple(pending):
                            if future.done():
                                with pending_lock:
                                    finished_job = pending.pop(future)
                                activities.pop(future, None)
                                try:
                                    result = future.result()
                                    if store.link_capacity is not None:
                                        store.link_capacity.record(finished_job, result)
                                except LeaseLost:
                                    pass
                                except Exception as error:
                                    LOGGER.warning('数据集文件执行暂不可用（%s）。', type(error).__name__)
                        if now >= next_sample:
                            connections.expire(all_idle=not pending and store.link_capacity is None)
                            # 每个实例批量上报所有在途文件，分片回调只更新内存计数。
                            store.progress_cache.publish_dataset_speed(identity, meter.speed())
                            if activities or had_activity:
                                store.progress_cache.publish_dataset_activity(identity, {
                                    owner: activity.snapshot() for owner, activity in activities.values()})
                            had_activity = bool(activities)
                            next_sample = now + 1.5
                        if now >= next_cleanup and (cleanup is None or cleanup.done()):
                            if cleanup is not None:
                                completed_cleanup, cleanup = cleanup, None
                                completed_cleanup.result()
                            # 已过期但仍在本进程执行的文件退出后，才能回收同任务的本地工作区。
                            cleanup = pool.submit(clean_next, store, settings, busy_jobs, clash=clash)
                            next_cleanup = now + 3
                        selected = selection(store, identity)
                        if not (selected and selected.source_type == 'links' and not selected.paused
                                and selected.selection_state == 'running' and selected.state == 'transferring'):
                            store.link_capacity = None
                        config = None
                        nemo_download_enabled = DEFAULTS['nemo_download_enabled']
                        if selected and selected.source_type == 'nemo':
                            config, _ = settings()
                            nemo_download_enabled = config.get('nemo_download_enabled', nemo_download_enabled)
                            pacing.configure(
                                config.get('nemo_request_interval_min_ms', DEFAULTS['nemo_request_interval_min_ms']),
                                config.get('nemo_request_interval_max_ms', DEFAULTS['nemo_request_interval_max_ms']),
                                config.get('nemo_request_interval_enabled', DEFAULTS['nemo_request_interval_enabled']),
                                retry_after_enabled=config.get('nemo_retry_after_enabled', DEFAULTS['nemo_retry_after_enabled']))
                        if selected and selected.selection_state == 'stopping':
                            cancellation.set()
                        elif not pending:
                            cancellation.clear()
                        if not pending and not cancellation.is_set():
                            job_id = local_manifest_job(store, identity)
                            work = claim(store, job_id, local_manifest=True,
                                         nemo_download_enabled=nemo_download_enabled) if job_id else None
                            if work:
                                with pending_lock:
                                    submit(work)
                        if (selected and (selected.selection_state == 'running' or
                                selected.selection_state == 'paused' and selected.state == 'finalizing') and not selected.paused
                                and selected.state in DATASET_ACTIVE_STATES and not cancellation.is_set()):
                            allow_transfer = selected.source_type != 'nemo' or nemo_download_enabled
                            if config is None:
                                config, _ = settings()
                            uses_nemo_source = selected.source_type == 'nemo' and selected.state != 'finalizing'
                            if ((allow_transfer or selected.state == 'scanning') and
                                    (not uses_nemo_source or nemo_proxy_ready(pacing, config, clash, pending, event))):
                                streaming_scan = selected.state == 'scanning' and dataset_source(selected.source_type).concurrent_scan
                                if streaming_scan and scan_future not in pending:
                                    with pending_lock:
                                        work = claim(store, selected.id, scan=True)
                                        if work:
                                            scan_future = submit(work)
                                # 仅扫描时保留游标和已发现的文件，停止领取正文；已有文件租约照常结算。
                                used = len(pending) - int(scan_future in pending)
                                if selected.source_type == 'links' and selected.state == 'transferring':
                                    if store.link_capacity is None or store.link_capacity.job != selected.id:
                                        store.link_capacity = LinkCapacity(selected.id)
                                    configured = config.get('links_file_concurrency', DEFAULTS['links_file_concurrency'])
                                    capacity = store.link_capacity.update(configured, used, now)
                                    if capacity == 0:
                                        # 句柄不足时先释放空闲连接，避免只能等连接到期才能再次领取。
                                        connections.expire(all_idle=True)
                                    # 小批之间重新检查领取状态，避免调大并发后长时间阻塞暂停操作。
                                    while used < capacity:
                                        size = min(capacity - used, LINK_BATCH)
                                        with pending_lock:
                                            batch = claim_links(store, selected.id, size)
                                            for work in batch:
                                                submit(work)
                                        used += len(batch)
                                        if len(batch) < size:
                                            break
                                else:
                                    capacity = 0
                                    if allow_transfer:
                                        capacity, _ = file_capacity_limits(resource_limits(), config, selected.source_type)
                                    for _ in range(capacity - used):
                                        # 目录站退避期间先留在队列，避免重复领取、申请空间和结算。
                                        if uses_nemo_source and (pacing.directory_waiting() or not nemo_proxy_ready(
                                                pacing, config, clash, pending, event)):
                                            break
                                        with pending_lock:
                                            work = claim(store, selected.id, scan=False if streaming_scan else None,
                                                         nemo_download_enabled=nemo_download_enabled)
                                            if work is None:
                                                break
                                            submit(work)
                                        if work[1] is None:
                                            break
                        if pending:
                            wait(tuple(pending), timeout=1.5, return_when=FIRST_COMPLETED)
                        else:
                            time.sleep(3)
                    except Exception as error:
                        LOGGER.warning('数据集调度暂不可用（%s）。', type(error).__name__)
                        time.sleep(4)

    threading.Thread(target=run, name='dataset-worker', daemon=True).start()
