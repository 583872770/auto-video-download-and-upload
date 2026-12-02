from sqlalchemy import select
from werkzeug.exceptions import Conflict

from webapp.database import dataset_instances as assignments, dataset_jobs as jobs, dataset_objects as objects
from webapp.database import instances, settings
from webapp.datasets.metrics import start_session
from webapp.fleet import DOWNLOAD_ROLES, ONLINE_SECONDS, database_time
from webapp.source_admission import DATASET_ACTIVE_STATES, dataset_in_flight, require_dataset_idle, require_video_idle


def selected_dataset(db, instance, *, lock=False):
    identity = db.execute(select(assignments.c.job_id)
        .where(assignments.c.instance_id == instance)).scalar_one_or_none()
    statement = select(jobs).where(jobs.c.id == identity)
    if not identity:
        return None
    return db.execute(statement.with_for_update() if lock else statement).mappings().first()


def control(db, store, job, instance, action):
    # 调用方先取得来源切换锁，再锁任务行。领取和结算都先锁任务行，切换时不会漏过在途租约。
    identity = job['id']
    selected = db.execute(select(assignments).where(assignments.c.instance_id == instance)).mappings().first()
    same = selected and selected['job_id'] == identity
    state = job['state']
    now = database_time(db, store.db.mysql)
    if action in ('pause', 'stop'):
        if not same or state not in DATASET_ACTIVE_STATES:
            raise Conflict('当前实例没有在执行此 Hugging Face 任务。')
        if selected['state'] != 'stopping' or action == 'stop':
            db.execute(assignments.update().where(assignments.c.instance_id == instance)
                       .values(state='stopping' if action == 'stop' else 'paused'))
        if store.fleet:
            db.execute(instances.update().where(instances.c.id == instance)
                       .values(paused=1, stop_requested=int(action == 'stop' or selected['state'] == 'stopping')))
        return

    retry = action == 'retry' and state in ('failed', 'transferring') and job['failed']
    if not retry and (action != 'start' or state not in (*DATASET_ACTIVE_STATES, 'draft', 'scan_failed')):
        raise Conflict('当前任务状态无法执行该操作。')
    node = None
    if store.fleet:
        node = db.execute(select(instances).where(instances.c.id == instance,
            instances.c.role.in_(DOWNLOAD_ROLES))).mappings().first()
        if not node or node['heartbeat'] <= now - ONLINE_SECONDS:
            raise Conflict('当前下载实例离线，请恢复连接后启动。')
    if store.pending_stop_cleanup(db, instance):
        raise Conflict('正在清理临时文件，请稍后启动。')
    require_video_idle(db, store, [instance])
    require_dataset_idle(db, store, [instance], except_job=identity)
    if same and selected['state'] == 'stopping' and db.execute(select(jobs.c.id).where(
            jobs.c.id == identity, dataset_in_flight(now, [instance]))).first():
        raise Conflict('正在清理当前实例的 Hugging Face 临时文件，请稍后启动。')

    changes = dict(paused=0, error=None)
    if retry:
        db.execute(objects.update().where(objects.c.job_id == identity, objects.c.state == 'failed')
                   .values(state='queued', attempts=0, instance_id=None, available_at=0, error=None))
        changes.update(state='transferring', failed=0, finished_at=None)
    elif state in ('draft', 'scan_failed'):
        changes.update(state='scanning', scan_until=0)
    db.execute(jobs.update().where(jobs.c.id == identity).values(**changes))
    db.execute(store.db.upsert(assignments, dict(instance_id=instance, job_id=identity, state='running'), ['instance_id']))
    if not same or selected['state'] != 'running' or job['paused'] or state not in DATASET_ACTIVE_STATES:
        start_session(db, store, identity, instance, now)
    if node:
        db.execute(settings.delete().where(settings.c.key == 'workbench_job:' + instance))
        db.execute(instances.update().where(instances.c.id == instance).values(paused=1, stop_requested=0, error=''))
    else:
        db.execute(settings.update().where(settings.c.key == 'downloads_paused').values(value='true'))
