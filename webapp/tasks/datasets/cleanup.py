"""回收已删除数据集的本地交付、工作区和已登记的未完成上传。"""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import uuid
from contextlib import contextmanager

from sqlalchemy import select

from webapp.database import batches, dataset_cleanup as queue, dataset_job_profiles as profiles
from webapp.database import dataset_file_runs, dataset_jobs as jobs, dataset_objects as objects, instances, settings
from webapp.database import link_failures, link_manifest_chunks as manifests
from webapp.fleet import ONLINE_SECONDS, database_time
from webapp.tasks.datasets.metrics import session_prefix
from webapp.tasks.datasets.sources import dataset_source


LOGGER = logging.getLogger(__name__)
RETRY_SECONDS = 30
PURGE_BATCH_SIZE = 5000


def enqueue(db, job_id, instance_id, **values):
    identity = uuid.uuid4().hex
    db.execute(queue.insert().values(id=identity, job_id=job_id, instance_id=instance_id, **values))
    return identity


def session_rows(job_id):
    return settings.c.key.startswith(session_prefix(job_id), autoescape=True)


def deletion_cursor(db, job):
    from webapp.tasks.datasets import nemo_scan

    # 进入删除态前已排除有效租约。此后不再执行扫描或交付，游标只保存分批清理进度。
    scans = nemo_scan.cleanup_size(db, job['id']) if job['source_type'] == 'nemo' else 0
    return json.dumps(dict(files_removed=0, scans_removed=0, scans_total=scans))


def cleanup_progress(db, store):
    # 单次查询只读任务和待回收实例，不能在列表轮询时反复统计整张文件清单。
    statement = select(jobs.c.id, jobs.c.name, jobs.c.source_type, jobs.c.total, jobs.c.cursor,
        queue.c.instance_id, queue.c.retry_at, instances.c.name.label('instance_name'), instances.c.heartbeat
    ).select_from(jobs.outerjoin(queue, queue.c.job_id == jobs.c.id)
                  .outerjoin(instances, instances.c.id == queue.c.instance_id)
    ).where(jobs.c.state == 'deleted').order_by(jobs.c.created_at, jobs.c.id, queue.c.instance_id)
    result = {}
    now = database_time(db, store.db.mysql)
    for row in db.execute(statement).mappings():
        if row['id'] not in result:
            cursor = json.loads(row['cursor'] or '{}')
            result[row['id']] = dict(id=row['id'], name=row['name'], task_type=row['source_type'],
                total=row['total'], files_removed=cursor.get('files_removed', 0),
                scans_removed=cursor.get('scans_removed', 0), scans_total=cursor.get('scans_total', 0),
                pending=0, offline=[], retry_at=None)
        item = result[row['id']]
        if row['instance_id'] is None:
            continue
        item['pending'] += 1
        if store.fleet and (row['heartbeat'] or 0) <= now - ONLINE_SECONDS:
            name = row['instance_name'] or row['instance_id']
            if name not in item['offline']:
                item['offline'].append(name)
        elif row['retry_at'] > now:
            item['retry_at'] = min(item['retry_at'] or row['retry_at'], row['retry_at'])
    return list(result.values())


def finish(db, job_id):
    from webapp.tasks.datasets import nemo_scan
    from webapp.tasks.datasets.sources.nemo_manifest import local_manifest_prefix

    if db.execute(select(queue.c.id).where(queue.c.job_id == job_id).limit(1).with_for_update()).first():
        return False
    # 任务行已被调用方锁定，且已标记删除。每次只清理一批，提交后再继续，避免长事务阻塞其他任务。
    file_ids = db.execute(select(objects.c.seq).where(objects.c.job_id == job_id)
                          .order_by(objects.c.state, objects.c.seq).limit(PURGE_BATCH_SIZE)).scalars().all()
    done, scans_removed, removed = False, 0, 0
    is_link = db.execute(select(jobs.c.source_type).where(jobs.c.id == job_id)).scalar() == 'links'
    if file_ids:
        db.execute(dataset_file_runs.delete().where(dataset_file_runs.c.object_seq.in_(file_ids)))
        db.execute(objects.delete().where(objects.c.seq.in_(file_ids)))
    if len(file_ids) < PURGE_BATCH_SIZE:
        failure_ids = db.execute(select(link_failures.c.object_seq).where(link_failures.c.job_id == job_id)
                                 .order_by(link_failures.c.object_seq).limit(PURGE_BATCH_SIZE)).scalars().all()
        if failure_ids:
            db.execute(dataset_file_runs.delete().where(dataset_file_runs.c.object_seq.in_(failure_ids)))
            db.execute(link_failures.delete().where(link_failures.c.job_id == job_id,
                                                    link_failures.c.object_seq.in_(failure_ids)))
        else:
            chunks = db.execute(select(manifests.c.chunk_no, manifests.c.row_count).where(
                manifests.c.job_id == job_id).order_by(manifests.c.chunk_no).limit(2)).all()
            if chunks:
                removed = sum(chunk.row_count for chunk in chunks)
                db.execute(manifests.delete().where(manifests.c.job_id == job_id,
                    manifests.c.chunk_no.in_([chunk.chunk_no for chunk in chunks])))
            else:
                done, scans_removed = nemo_scan.purge(db, job_id, PURGE_BATCH_SIZE)
    if not done:
        # 与本批删除一起提交。失败回滚或切换实例后，页面仍只显示已提交的数量。
        cursor = json.loads(db.execute(select(jobs.c.cursor).where(jobs.c.id == job_id)).scalar_one() or '{}')
        cursor['files_removed'] = cursor.get('files_removed', 0) + (removed if is_link else len(file_ids))
        cursor['scans_removed'] = cursor.get('scans_removed', 0) + scans_removed
        db.execute(jobs.update().where(jobs.c.id == job_id).values(cursor=json.dumps(cursor)))
        return False
    db.execute(profiles.delete().where(profiles.c.job_id == job_id))
    db.execute(settings.delete().where(session_rows(job_id) |
        settings.c.key.startswith(local_manifest_prefix(job_id), autoescape=True)))
    db.execute(jobs.delete().where(jobs.c.id == job_id))
    db.execute(batches.delete().where(batches.c.id == job_id))
    return True


def track_upload(store, job, key, upload_id):
    from webapp.tasks.datasets.transfer import LeaseLost, current_instance, transaction

    with transaction(store) as db:
        state = db.execute(select(jobs.c.state).where(jobs.c.id == job['id']).with_for_update()).scalar()
        if not state or state == 'deleted':
            raise LeaseLost()
        identity = enqueue(db, job['id'], current_instance(db, store), object_key=key, upload_id=upload_id)
    # 只有确认完成或成功终止的分片才从队列移除。断电时可按精确的对象键和上传 ID 重试。
    def forget():
        with store.connect() as db:
            db.execute(queue.delete().where(queue.c.id == identity))

    return forget


@contextmanager
def multipart(key, upload_id, abort, track=None):
    forget = None
    try:
        if track:
            forget = track(key, upload_id)
        yield
    except BaseException:
        try:
            abort()
            if forget:
                forget()
        except Exception:
            pass
        raise
    else:
        if forget:
            forget()


def workspace_task(job_id):
    return 'dataset:' + job_id


def clear_local_delivery(store, job, storage, base, instance):
    from webapp.tasks.datasets.destinations.local import local_root

    job_id = job['id']
    if not re.fullmatch(r'[a-f0-9]{32}', job_id):
        raise ValueError('任务编号无效，无法安全清理。')
    root = local_root(job, storage, base)
    if root.resolve() != root or root.is_symlink():
        raise ValueError('任务目录包含链接，无法安全清理。')
    if not root.exists():
        return
    if job['source_type'] == 'nemo':
        clear_nemo_delivery(store, job, root, base, instance)
        clear_local_partials(store, job, root)
    else:
        # Hugging Face 和链接下载按任务编号隔离。清除整个任务目录也能回收发布后未及结算的文件。
        shutil.rmtree(root)


def clear_nemo_delivery(store, job, root, base, instance):
    from webapp.tasks.datasets.destinations.local import local_root, shared_delivery_lock
    from webapp.tasks.datasets.destinations.placeholders import checked_path
    from webapp.tasks.datasets.sources.nemo_http import METADATA_FILE
    from webapp.tasks.datasets.sources.nemo_manifest import local_manifest_prefix

    def shared_jobs(db):
        candidates = db.execute(select(jobs.c.id, jobs.c.source_type, profiles.c.storage).join(
            profiles, profiles.c.job_id == jobs.c.id).where(jobs.c.id != job['id'], jobs.c.state != 'deleted',
            jobs.c.source_type == 'nemo', jobs.c.storage_mode == 'local')).mappings()
        return [other['id'] for other in candidates if local_root(other, json.loads(other['storage']), base) == root]

    def regular_file(relative):
        try:
            target = checked_path(root, relative)
            info = target.lstat()
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return None
        if stat.S_ISREG(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return target
        return None

    # 站点目录允许共用。只处理此实例已经结算的文件，并和发布端串行核对同路径归属。
    after = 0
    while True:
        with store.connect() as db:
            files = db.execute(select(objects.c.seq, objects.c.path, objects.c.path_hash).where(
                objects.c.job_id == job['id'], objects.c.instance_id == instance, objects.c.state == 'complete',
                objects.c.seq > after).order_by(objects.c.seq).limit(500)).all()
        if not files:
            break
        with shared_delivery_lock(root):
            with store.connect() as db:
                protected = set(db.execute(select(objects.c.path).where(objects.c.job_id.in_(shared_jobs(db)),
                    objects.c.instance_id == instance, objects.c.state.in_(('running', 'complete')),
                    objects.c.path_hash.in_([file.path_hash for file in files]))).scalars())
            for file in files:
                if file.path != METADATA_FILE and file.path not in protected:
                    target = regular_file(file.path)
                    if target is not None:
                        target.unlink(missing_ok=True)
        after = files[-1].seq

    with shared_delivery_lock(root):
        target = regular_file(METADATA_FILE)
        if target is None:
            return
        identity = local_manifest_prefix(job['id']) + instance
        with store.connect() as db:
            known = db.execute(select(settings.c.value).where(settings.c.key == identity)).scalar()
            if not known:
                return
            other_keys = [local_manifest_prefix(other) + instance for other in shared_jobs(db)]
            other_values = db.execute(select(settings.c.value).where(settings.c.key.in_(other_keys))).scalars().all()
        with target.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        # 清单发布前先记录新旧摘要。文件仍符合本任务的摘要才可删除，共用同一份清单时保留。
        if digest in json.loads(known) and all(digest not in json.loads(value) for value in other_values):
            target.unlink(missing_ok=True)


def clear_local_partials(store, job, root):
    job_id = job['id']

    def walk_error(error):
        raise error

    prefix = dataset_source(job['source_type']).partial_prefix(job_id)
    partial = re.compile(re.escape(prefix) + r'[a-z0-9_]{8}\.partial')
    for directory, children, files in os.walk(root, onerror=walk_error):
        parent = Path(directory)
        children[:] = [name for name in children if (parent / name).resolve() == parent / name]
        for name in files:
            if not partial.fullmatch(name):
                continue
            path = parent / name
            if path.resolve() != path or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            # 来源站的真实文件也可能与暂存文件同名。
            match = objects.c.path_hash == hashlib.sha256(relative.encode()).hexdigest()
            with store.connect() as db:
                listed = db.execute(select(objects.c.path).where(objects.c.job_id == job_id, match).limit(1)).scalar()
            if listed != relative:
                path.unlink(missing_ok=True)


def clean_next(store, configuration, busy_jobs=lambda: (), *, clash=None):
    from webapp.account_secrets import AccountSecrets
    from webapp.tasks.datasets.destinations import DATASET_DESTINATIONS, storage_settings
    from webapp.tasks.datasets.external_log import collect, secret_values
    from webapp.tasks.datasets.transfer import clock, current_instance, transaction
    from webapp.disk_budget import DiskBudget
    from webapp.network_proxy import use_proxy

    busy = busy_jobs()
    with store.connect() as db:
        instance = current_instance(db, store)
        item = db.execute(select(queue).join(jobs, jobs.c.id == queue.c.job_id).where(
            queue.c.instance_id == instance, queue.c.retry_at <= clock(db, store),
            jobs.c.state == 'deleted', queue.c.job_id.not_in(busy))
            .order_by(queue.c.retry_at, queue.c.id).limit(1)).mappings().first()
        if item:
            job = db.execute(select(jobs).where(jobs.c.id == item['job_id'])).mappings().one_or_none()
        else:
            pending = select(queue.c.id).where(queue.c.job_id == jobs.c.id).exists()
            purge_id = db.execute(select(jobs.c.id).where(jobs.c.state == 'deleted', ~pending)
                                  .order_by(jobs.c.created_at, jobs.c.id).limit(1)).scalar()
    if not item:
        if purge_id:
            with transaction(store) as db:
                if db.execute(select(jobs.c.id).where(jobs.c.id == purge_id,
                        jobs.c.state == 'deleted').with_for_update()).scalar():
                    finish(db, purge_id)
        else:
            from webapp.tasks.datasets.link_imports import clean_expired
            clean_expired(store)
        return
    if not job:
        return
    if job['id'] in busy_jobs():
        return
    try:
        if item['upload_id']:
            abort = DATASET_DESTINATIONS[job['storage_mode']].abort
            if abort is None:
                raise ValueError('此保存方式没有分片清理方法。')
            secrets = AccountSecrets().decrypt(job)
            count_result = store.workbench_log.count_result if job['source_type'] == 'nemo' else None
            with (use_proxy(configuration()[0], clash),
                  collect(None, publish=store.workbench_log.write,
                          count_result=count_result) as trace):
                trace.secrets = tuple(sorted(set(secret_values(secrets)), key=len, reverse=True))
                abort(job, storage_settings(job, secrets), item)
        else:
            config, base = configuration()
            if not DiskBudget(store.directory, config).cleanup_dataset(workspace_task(job['id'])):
                raise OSError('数据集工作区暂不可清理。')
            if job['storage_mode'] == 'local':
                with store.connect() as db:
                    storage = db.execute(select(profiles.c.storage).where(profiles.c.job_id == job['id'])).scalar()
                if storage is not None:
                    clear_local_delivery(store, job, json.loads(storage), base, instance)
    except Exception as error:
        # 外部系统异常时保留清理记录和必要凭据。日志只记录错误类型。
        LOGGER.warning('数据集 %s 在实例 %s 的清理将在稍后重试（%s）。', job['id'], instance, type(error).__name__)
        with store.connect() as db:
            db.execute(queue.update().where(queue.c.id == item['id']).values(retry_at=clock(db, store) + RETRY_SECONDS))
        return
    with transaction(store) as db:
        # 先锁任务再锁清理记录，多个实例最后完成时只会有一个实例移除任务数据。
        if db.execute(select(jobs.c.id).where(jobs.c.id == job['id']).with_for_update()).scalar():
            db.execute(queue.delete().where(queue.c.id == item['id']))
            finish(db, job['id'])
