import json
import logging
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager

from sqlalchemy import and_, or_, select

from webapp.datasets import io, metrics, stream, nemo
from webapp.account_secrets import AccountSecrets
from webapp.config.schema import DATASET_CONCURRENCY_KEYS, DEFAULTS
from webapp.database import dataset_delivery_receipts, settings as settings_table
from webapp.database import download_instance_tasks as assignments, dataset_jobs as jobs, dataset_objects as objects
from webapp.disk_budget import DiskBudget, DiskPressure, file_lock, is_disk_full
from webapp.fleet import database_time
from webapp.source_admission import DATASET_ACTIVE_STATES
from webapp.datasets.activity import FileActivity, save_file_run
from webapp.datasets.destination import DATASET_DESTINATIONS, storage_settings
from webapp.datasets.cleanup import clean_next, workspace_task
from webapp.task_storage import CLOUD_MODES


LEASE = 120
# 并发配置使用有符号 MySQL INT。线程池按需创建线程，实际领取受实例内存预算限制。
MAX_FILE_CONCURRENCY = 2**31 - 1
MAX_AUTOMATIC_WORKERS = 16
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
            .where(assignments.c.instance_id == instance, assignments.c.task_type.in_(['huggingface', 'nemo']))).first()


def current_instance(db, store):
    if not store.fleet:
        return 'local'
    row = store.fleet.row(db)
    if not row or row['boot_id'] != store.fleet.boot_id:
        raise LeaseLost()
    return store.fleet.id


def claim(store, job_id, *, local_manifest=False, scan=None):
    with transaction(store) as db:
        # 所有对象结算与认领都先锁任务行。分页、下载和上传均在事务外执行。
        job = db.execute(select(jobs).where(jobs.c.id == job_id).with_for_update()).mappings().first()
        instance = current_instance(db, store)
        assigned = db.execute(select(assignments.c.dataset_state).where(assignments.c.task_type.in_(['huggingface', 'nemo']),
            assignments.c.job_id == job_id, assignments.c.instance_id == instance)).scalar()
        if not job or job['paused']:
            return None
        stamp = clock(db, store)
        owner = uuid.uuid4().hex
        if job['state'] == 'finalizing':
            if scan is not None:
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
            db.execute(jobs.update().where(jobs.c.id == job_id)
                       .values(scan_owner=owner, scan_instance_id=instance, scan_until=stamp + LEASE))
            return dict(job), None, owner
        streaming_scan = job['state'] == 'scanning' and job['source_type'] == 'nemo'
        if scan is True or (job['state'] != 'transferring' and not streaming_scan):
            return None
        available = objects.c.job_id == job_id
        expired = select(objects).where(available, objects.c.state == 'running',
            objects.c.lease_until <= stamp).order_by(objects.c.lease_until, objects.c.seq).limit(1)
        item = db.execute(expired).mappings().first()
        if not item:
            queued = select(objects).where(available, objects.c.state == 'queued',
                objects.c.available_at <= stamp).order_by(objects.c.available_at, objects.c.seq).limit(1)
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
        if saved['source_type'] == 'nemo' and saved['total'] and is_legacy_layout(db, saved):
            raise nemo.NemoError(nemo.LEGACY_LAYOUT_ERROR, retry=False)
        # 对象和分页游标在同一个事务提交。重启后从上次成功提交的页继续。
        fresh = {}
        for start in range(0, len(entries), 1000):
            page = entries[start:start + 1000]
            keys = [entry['path_hash'] for entry in page]
            existing = {item['path_hash']: item for item in db.execute(select(
                objects.c.path_hash, objects.c.path, objects.c.size, objects.c.content_hash, objects.c.source_meta
            ).where(objects.c.job_id == job['id'], objects.c.path_hash.in_(keys))).mappings()}
            for entry in page:
                key = entry['path_hash']
                previous = fresh.get(key) or existing.get(key)
                if previous is None:
                    fresh[key] = entry
                elif job['source_type'] == 'nemo':
                    merged = nemo.merge_sources(previous, entry)
                    if key in fresh:
                        fresh[key] = {**previous, **merged}
                    else:
                        db.execute(objects.update().where(objects.c.job_id == job['id'],
                            objects.c.path_hash == key).values(**merged))
                        existing[key] = {**previous, **merged}
        if fresh:
            db.execute(objects.insert(), list(fresh.values()))
        total = saved['total'] + len(fresh)
        portal = json.loads(cursor) if cursor and saved['source_type'] == 'nemo' else {}
        scan_complete = not cursor or portal.get('done')
        state = 'scanning'
        stamp = clock(db, store)
        started = saved['transfer_started_at']
        finished = None
        if scan_complete:
            cursor = json.dumps({'unmapped': portal['unmapped']}) if portal.get('unmapped') else None
            if saved['completed'] + saved['failed'] < total:
                state, started = 'transferring', started or stamp
            elif delivers_manifest(saved):
                state, cursor = 'finalizing', manifest_slots(db, store, {**saved, 'cursor': cursor})
            else:
                state, finished = ('failed' if saved['failed'] else 'complete'), stamp
        db.execute(jobs.update().where(jobs.c.id == job['id']).values(
            total=total, total_bytes=saved['total_bytes'] + sum(entry['size'] for entry in fresh.values()),
            state=state, cursor=cursor, scan_owner=None, scan_instance_id=None, scan_until=0, error=None,
            transfer_started_at=started, finished_at=finished))


def delivers_manifest(job):
    return job['source_type'] == 'nemo' and job['storage_mode'] in ('local', 'ks3')


def is_legacy_layout(db, job):
    return job['source_type'] == 'nemo' and nemo.legacy_layout(db.execute(select(objects.c.source_meta)
        .where(objects.c.job_id == job['id']).order_by(objects.c.seq).limit(1)).scalar())


def manifest_slots(db, store, job):
    progress = json.loads(job['cursor'] or '{}')
    if job['storage_mode'] == 'ks3':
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
           source_url=None, activity=None):
    with transaction(store) as db:
        saved = checked_job(db, store, job, item, owner)
        target = jobs.update().where(jobs.c.id == job['id'])
        if item is None:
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
            db.execute(target.values(state='scanning' if retry else 'scan_failed', scan_owner=None, scan_instance_id=None,
                                     scan_until=clock(db, store) + 45 if retry else 0, error=str(error)))
            return
        stamp = clock(db, store)
        meta = None
        if saved['source_type'] == 'nemo' and not stopped:
            current = db.execute(select(objects.c.content_hash, objects.c.source_meta)
                .where(objects.c.seq == item['seq'])).one()
            meta = json.loads(current.source_meta)
            runtime_meta = json.loads(item['source_meta'])
            if not runtime_meta.get('portal_candidate'):
                meta['portal_candidate'] = False
                meta['last_modified'] = meta.get('last_modified') or runtime_meta.get('last_modified', '')
            actual = item.get('verified_md5')
            if error is None and not actual and current.content_hash and current.content_hash != item['content_hash']:
                error = io.TransferError('NeMO 扫描期间补充了 MD5，将重新核验已保存的文件。')
            if actual:
                if error is None and current.content_hash and actual != current.content_hash:
                    error = io.TransferError('NeMO 扫描期间发现同一路径的 MD5 与已下载文件不一致。', retry=False)
                meta['verified_md5'] = actual
        if stopped:
            state = 'queued'
        elif error is None:
            state = 'complete'
        elif space or destination_blocked or (error.retry and item['attempts'] < 5):
            state = 'queued'
        else:
            state = 'failed'
        instance = store.fleet.id if store.fleet else 'local'
        values = dict(
            state=state, owner=None, lease_until=0,
            instance_id=None if stopped else instance,
            available_at=stamp + min(300, 5 * 2 ** min(item['attempts'], 6)) if state == 'queued' and not stopped else 0,
            attempts=item['attempts'] - int(space or destination_blocked or stopped), error=str(error) if error else None)
        if meta is not None and state in ('complete', 'failed'):
            meta['downloaded_at'] = int(stamp)
            if source_url:
                meta['source_url'] = source_url
            values['source_meta'] = json.dumps(meta, ensure_ascii=False)
        db.execute(objects.update().where(objects.c.seq == item['seq']).values(**values))
        if state == 'complete':
            outcome = '文件核验完成。' if saved['storage_mode'] == 'test' else '文件交付完成。'
        elif state == 'failed':
            outcome = '文件处理失败。'
        elif stopped:
            outcome = '已停止，文件已返回待领取队列。'
        elif destination_blocked:
            outcome = '目标位置需要处理，文件已返回待领取队列。'
        else:
            outcome = '本次执行结束，文件已返回待领取队列。'
        save_file_run(db, store, item, activity, stamp, outcome)
        if state == 'complete':
            # 租约已在同一事务内校验。回执跟随成功结算提交，由实际完成的实例记账。
            db.execute(dataset_delivery_receipts.insert().values(object_seq=item['seq'],
                instance_id=instance, completed_at=stamp, size=item['size']))
            metrics.record_delivery(db, job['id'], instance, item['session_id'], item['size'])
        completed = saved['completed'] + int(state == 'complete')
        failed = saved['failed'] + int(state == 'failed')
        parent = saved['state']
        cursor = saved['cursor']
        if parent == 'transferring' and completed + failed == saved['total']:
            if delivers_manifest(saved):
                parent, cursor = 'finalizing', manifest_slots(db, store, saved)
            else:
                parent = 'failed' if failed else 'complete'
        if destination_blocked:
            db.execute(assignments.update().where(assignments.c.job_id == job['id'],
                assignments.c.task_type.in_(['huggingface', 'nemo']), assignments.c.dataset_state == 'running')
                .values(dataset_state='paused'))
        db.execute(target.values(state=parent, cursor=cursor, busy=saved['busy'] - 1,
            completed=completed, failed=failed,
            completed_bytes=saved['completed_bytes'] + (item['size'] if state == 'complete' else 0),
            paused=int(destination_blocked or saved['paused']),
            finished_at=stamp if parent in ('failed', 'complete') else None,
            error=str(error) if destination_blocked else saved['error']))


def verify_source(store, settings, job, item, token, guard, received=None):
    try:
        stream.verify_source(job, item, token, guard, received=received)
    except stream.RangeUnavailable:
        # 不支持范围读取的源仍须完整下载验证。工作区退出时回收测试临时文件。
        with DiskBudget(store.directory, settings()[0]).lease(
                'test', task=workspace_task(job['id']),
                reserve=max(io.MIB, item['size'])) as lease:
            guard()
            io.download(job, item, token, lease.path / 'payload', received=received)
            guard()


def run_one(store, settings, claimed, received=None, cancellation=None, activity=None):
    job, item, owner = claimed
    if item is not None and activity is None:
        activity = FileActivity(item['started_at'])
    error = None
    space = False
    destination_blocked = False
    source_url = None
    mode = job['storage_mode']

    def report(state):
        if activity is not None:
            activity.stage(state)

    with heartbeat(store, job, item, owner) as check_lease:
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
            secret = AccountSecrets().decrypt(job)
            token = secret.get('hf_token')
            storage = storage_settings(job, secret)
            if item is None:
                if job['state'] == 'finalizing':
                    from webapp.datasets.manifest import publish
                    def check_publication():
                        guard()
                        with transaction(store) as db:
                            saved = checked_job(db, store, job, None, owner)
                            assigned = db.execute(select(assignments.c.dataset_state).where(
                                assignments.c.job_id == job['id'],
                                assignments.c.instance_id == current_instance(db, store))).scalar()
                            if saved['paused'] or assigned not in ('running', 'paused'):
                                raise TransferStopped()
                    publish(store, settings, job, storage, guard, check_publication)
                    settle(store, job, None, owner)
                    return
                if mode == 'tos' and job['cursor'] is None:
                    with closing(io.tos_client(job, secret)) as client:
                        client.head_bucket(job['bucket'])
                entries, cursor = (nemo.page(job) if job['source_type'] == 'nemo' else io.source_page(job, token))
                guard()
                save_page(store, job, owner, entries, cursor)
                return
            if job['source_type'] == 'nemo' and nemo.legacy_layout(item['source_meta']):
                destination_blocked = True
                raise io.TransferError(nemo.LEGACY_LAYOUT_ERROR, retry=False)
            if job['source_type'] == 'nemo':
                nemo.confirm_portal_path(item, guard)
            if mode == 'test':
                report('testing')
                if job['source_type'] == 'nemo':
                    with DiskBudget(store.directory, settings()[0]).lease(
                            'test', task=workspace_task(job['id']), reserve=max(io.MIB, item['size'])) as lease:
                        nemo.download(item, lease.path / 'payload', guard, on_received)
                else:
                    verify_source(store, settings, job, item, token, guard, on_received)
            elif job['source_type'] == 'nemo' and mode == 'ks3':
                from webapp.datasets.destination import publish_nemo_to_ks3
                source_url = publish_nemo_to_ks3(store, settings, job, item, storage, guard, on_received, report)
            else:
                publish = DATASET_DESTINATIONS[mode]
                result = publish(store, settings, job, item, storage, token, guard, on_received, report)
                if job['source_type'] == 'nemo':
                    source_url = result
        except TransferStopped:
            # 先退出传输和临时文件上下文，再释放租约，其他实例才可重新领取。
            report('stopping')
            settle(store, job, item, owner, stopped=True, activity=activity)
            return
        except LeaseLost:
            raise
        except io.TransferError as failure:
            error = failure
        except nemo.NemoError as failure:
            error = io.TransferError(str(failure), retry=failure.retry)
        except DiskPressure as failure:
            error = io.TransferError(str(failure))
            space = True
        except Exception as failure:
            from webapp.ks3_storage import KS3UploadError
            status = getattr(failure, 'status_code', getattr(failure, 'status', None))
            if is_disk_full(failure):
                error = io.TransferError('等待当前实例的磁盘空间。')
                space = True
            elif isinstance(failure, KS3UploadError):
                destination_blocked = status in (401, 403)
                error = io.TransferError(str(failure), retry=failure.retryable)
            elif isinstance(status, int):
                destination_blocked = mode in CLOUD_MODES and item is not None and status in (401, 403)
                message = ('请检查对象存储凭据、地域和桶权限。' if mode in CLOUD_MODES
                           else 'Hugging Face 下载失败，请检查源桶和 Token。')
                error = io.TransferError(f'{message}（HTTP {status}）',
                                         retry=status >= 500 or status in (408, 429))
            else:
                # SDK 异常可能携带已签名地址，不写入接口、数据库或日志。
                error = io.TransferError(f'数据集传输失败（{type(failure).__name__}），请检查凭据、网络和运行环境。')
        if error is not None and cancellation is not None and cancellation.is_set():
            report('stopping')
            settle(store, job, item, owner, stopped=True, activity=activity)
        else:
            report('disk_wait' if space else 'settling')
            settle(store, job, item, owner, error, space=space, destination_blocked=destination_blocked,
                   source_url=source_url, activity=activity)


def worker_capacity(resources):
    # 使分片缓冲占用随实例可用内存收缩。单对象最多两路，每路含分段与 SDK 缓冲。
    budget = min(resources['memory_available'] // 3, resources['memory_total'] // 4)
    limit = max(1, min(MAX_FILE_CONCURRENCY, int(budget // (80 * io.MIB))))
    automatic = min(MAX_AUTOMATIC_WORKERS, max(4, int(resources['cpu_cores'] * 2)))
    return limit, automatic


def file_capacity_limits(resources, config, source_type):
    maximum, automatic = worker_capacity(resources)
    key = DATASET_CONCURRENCY_KEYS[source_type]
    requested = config.get(key, DEFAULTS[key]) or automatic
    return min(maximum, requested), requested


def start_worker(store, settings):
    from webapp.throughput import resource_limits

    def run():
        identity = store.fleet.id if store.fleet else 'local'
        with file_lock(store.directory / 'dataset-worker.lock') as owned:
            if not owned:
                return
            meter = metrics.DownloadMeter()
            next_sample = 0
            had_activity = False
            with ThreadPoolExecutor(max_workers=MAX_FILE_CONCURRENCY, thread_name_prefix='dataset-transfer') as pool:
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
                    future = pool.submit(run_one, store, settings, work, meter.received, cancellation, activity)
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
                                    del pending[future]
                                activities.pop(future, None)
                                try:
                                    future.result()
                                except LeaseLost:
                                    pass
                                except Exception as error:
                                    LOGGER.warning('数据集文件执行暂不可用（%s）。', type(error).__name__)
                        if now >= next_sample:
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
                            cleanup = pool.submit(clean_next, store, settings, busy_jobs)
                            next_cleanup = now + 3
                        selected = selection(store, identity)
                        if selected and selected.selection_state == 'stopping':
                            cancellation.set()
                        elif not pending:
                            cancellation.clear()
                        if not pending and not cancellation.is_set():
                            job_id = local_manifest_job(store, identity)
                            work = claim(store, job_id, local_manifest=True) if job_id else None
                            if work:
                                with pending_lock:
                                    submit(work)
                        if (selected and (selected.selection_state == 'running' or
                                selected.selection_state == 'paused' and selected.state == 'finalizing') and not selected.paused
                                and selected.state in DATASET_ACTIVE_STATES and not cancellation.is_set()):
                            capacity, _ = file_capacity_limits(resource_limits(), settings()[0], selected.source_type)
                            streaming_scan = selected.source_type == 'nemo' and selected.state == 'scanning'
                            if streaming_scan and scan_future not in pending:
                                with pending_lock:
                                    work = claim(store, selected.id, scan=True)
                                    if work:
                                        scan_future = submit(work)
                            used = len(pending) - int(scan_future in pending)
                            for _ in range(capacity - used):
                                with pending_lock:
                                    work = claim(store, selected.id, scan=False if streaming_scan else None)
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
