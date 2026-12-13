"""回收已删除数据集的工作区和已登记的未完成上传。"""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import uuid
from contextlib import closing, contextmanager

from sqlalchemy import select

from webapp.database import batches, dataset_cleanup as queue, dataset_job_profiles as profiles
from webapp.database import dataset_file_runs, dataset_jobs as jobs, dataset_objects as objects, settings
from webapp.datasets.metrics import session_prefix


LOGGER = logging.getLogger(__name__)
RETRY_SECONDS = 30
PURGE_BATCH_SIZE = 5000


def enqueue(db, job_id, instance_id, **values):
    identity = uuid.uuid4().hex
    db.execute(queue.insert().values(id=identity, job_id=job_id, instance_id=instance_id, **values))
    return identity


def session_rows(job_id):
    return settings.c.key.startswith(session_prefix(job_id), autoescape=True)


def finish(db, job_id):
    from webapp.datasets.manifest import local_manifest_prefix

    if db.execute(select(queue.c.id).where(queue.c.job_id == job_id).limit(1).with_for_update()).first():
        return False
    # 任务行已被调用方锁定，且已标记删除。每次只清理一批，提交后再继续，避免长事务阻塞其他任务。
    file_ids = db.execute(select(objects.c.seq).where(objects.c.job_id == job_id)
                          .order_by(objects.c.state, objects.c.seq).limit(PURGE_BATCH_SIZE)).scalars().all()
    if file_ids:
        db.execute(dataset_file_runs.delete().where(dataset_file_runs.c.object_seq.in_(file_ids)))
        db.execute(objects.delete().where(objects.c.seq.in_(file_ids)))
        if len(file_ids) == PURGE_BATCH_SIZE:
            return False
    db.execute(profiles.delete().where(profiles.c.job_id == job_id))
    db.execute(settings.delete().where(session_rows(job_id) |
        settings.c.key.startswith(local_manifest_prefix(job_id), autoescape=True)))
    db.execute(jobs.delete().where(jobs.c.id == job_id))
    db.execute(batches.delete().where(batches.c.id == job_id))
    return True


def track_upload(store, job, key, upload_id):
    from webapp.datasets.transfer import LeaseLost, current_instance, transaction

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


def clear_local_partials(store, job, storage, base):
    from webapp.datasets.destination import local_root

    job_id = job['id']
    if not re.fullmatch(r'[a-f0-9]{32}', job_id):
        raise ValueError('任务编号无效，无法安全清理。')
    root = local_root(job, storage, base)
    if not root.exists():
        return
    if root.resolve() != root:
        raise ValueError('任务目录包含链接，无法安全清理。')

    def walk_error(error):
        raise error

    prefix = f'.frameflow-{job_id}-' if job['source_type'] == 'nemo' else '.frameflow-'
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


def abort_upload(job, storage, item):
    if job['storage_mode'] == 'ks3':
        from webapp import ks3_storage
        with closing(ks3_storage.open_ks3(storage)) as client:
            ks3_storage.abort_upload(client, storage['ks3_bucket'], item['object_key'], item['upload_id'])
        return

    from oss2.exceptions import NoSuchUpload
    from tos.exceptions import TosServerError
    from Utils.oss_storage import OSSStorage
    from webapp.datasets.io import tos_client

    try:
        if job['storage_mode'] == 'oss':
            target = OSSStorage({**storage, '_task_storage': True})
            target.bucket.abort_multipart_upload(item['object_key'], item['upload_id'])
        else:
            with closing(tos_client(job, {'storage': storage})) as client:
                client.abort_multipart_upload(job['bucket'], item['object_key'], item['upload_id'])
    except NoSuchUpload:
        pass
    except TosServerError as error:
        if error.code != 'NoSuchUpload':
            raise


def clean_next(store, configuration, busy_jobs=lambda: ()):
    from webapp.account_secrets import AccountSecrets
    from webapp.datasets.destination import storage_settings
    from webapp.datasets.transfer import clock, current_instance, transaction
    from webapp.disk_budget import DiskBudget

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
        return
    if not job:
        return
    if job['id'] in busy_jobs():
        return
    try:
        if item['upload_id']:
            abort_upload(job, storage_settings(job, AccountSecrets().decrypt(job)), item)
        else:
            config, base = configuration()
            if not DiskBudget(store.directory, config).cleanup_dataset(workspace_task(job['id'])):
                raise OSError('数据集工作区暂不可清理。')
            if job['storage_mode'] == 'local':
                with store.connect() as db:
                    storage = db.execute(select(profiles.c.storage).where(profiles.c.job_id == job['id'])).scalar_one()
                clear_local_partials(store, job, json.loads(storage), base)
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
