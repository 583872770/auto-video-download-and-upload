"""下载工作台的来源切换共用视频领取锁，确保同一实例只执行一项下载任务。"""
from sqlalchemy import or_, select
from werkzeug.exceptions import Conflict

from webapp.database import download_instance_tasks as assignments
from webapp.database import dataset_jobs, dataset_objects, delivery_work, download_lists, instances, settings, tasks
from webapp.instance_tasks import video_selection
from webapp.fleet import database_time


def lock_selection(db, store):
    # 先锁视频领取使用的公共行，再检查所选任务。持锁期间只执行数据库操作。
    keys = ('fleet_budget', 'downloads_paused') if store.fleet else ('downloads_paused',)
    for key in keys:
        db.execute(select(settings.c.key).where(settings.c.key == key).with_for_update()).first()


DATASET_ACTIVE_STATES = ('scanning', 'transferring', 'finalizing')


def dataset_files_in_flight(now, instance_ids=None, *, job_id=None):
    leased = select(dataset_objects.c.seq).where(dataset_objects.c.job_id == dataset_jobs.c.id,
        dataset_objects.c.state == 'running', dataset_objects.c.lease_until > now)
    if job_id is not None:
        leased = leased.where(dataset_jobs.c.id == job_id)
    if instance_ids is not None:
        leased = leased.where(dataset_objects.c.instance_id.in_(instance_ids))
    return leased.exists()


def dataset_in_flight(now, instance_ids):
    return or_(dataset_jobs.c.scan_instance_id.in_(instance_ids) & (dataset_jobs.c.scan_until > now),
               dataset_files_in_flight(now, instance_ids))


def active_datasets(now, instance_ids):
    return select(dataset_jobs.c.id, dataset_jobs.c.name, dataset_jobs.c.paused).join(
        assignments, assignments.c.job_id == dataset_jobs.c.id).where(
        assignments.c.task_type.in_(['huggingface', 'nemo']), assignments.c.instance_id.in_(instance_ids),
        dataset_jobs.c.state.in_(DATASET_ACTIVE_STATES),
        or_((dataset_jobs.c.paused == 0) & (assignments.c.dataset_state == 'running'),
            dataset_in_flight(now, instance_ids)))


def require_dataset_idle(db, store, instance_ids, *, except_job=None):
    if not instance_ids:
        return
    now = database_time(db, store.db.mysql)
    active = active_datasets(now, instance_ids)
    if except_job:
        active = active.where(dataset_jobs.c.id != except_job)
    job = db.execute(active.limit(1)).first()
    if job:
        raise Conflict(f'执行实例上的数据集任务「{job.name}」仍在运行。请先暂停领取，等在途文件处理完毕后再启动。')


def video_postprocessing(db, instance_ids=None):
    pending = select(delivery_work.c.task_id).join(tasks, tasks.c.id == delivery_work.c.task_id
        ).where(tasks.c.status == 'queued').limit(1)
    if instance_ids is not None:
        pending = pending.where(delivery_work.c.instance_id.in_(instance_ids))
    return db.execute(pending).first() is not None


def require_video_idle(db, store, instance_ids):
    if store.fleet:
        enabled = db.execute(select(instances.c.id).join(assignments,
            assignments.c.instance_id == instances.c.id).where(instances.c.id.in_(instance_ids),
            instances.c.paused == 0, instances.c.stop_requested == 0,
            assignments.c.task_type == 'youtube').limit(1)).first()
        running = tasks.c.instance_id.in_(instance_ids)
    else:
        enabled = not store.downloads_paused(db) and (db.execute(select(download_lists.c.id).where(
            download_lists.c.id == video_selection('local').scalar_subquery(), download_lists.c.released == 1)
            ).first() or store._released_queued_count(db))
        running = True
    if (enabled or db.execute(select(tasks.c.id).where(running, tasks.c.action == 'download',
            tasks.c.status == 'running').limit(1)).first()
            or video_postprocessing(db, instance_ids if store.fleet else None)):
        raise Conflict('执行实例仍在处理 YouTube 任务。请先暂停领取，等在途视频处理完毕后再启动。')
