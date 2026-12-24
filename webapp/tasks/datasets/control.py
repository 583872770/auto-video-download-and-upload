from sqlalchemy import select
from werkzeug.exceptions import Conflict

from webapp.database import download_instance_tasks as assignments, dataset_jobs as jobs, dataset_objects as objects
from webapp.database import instances, settings
from webapp.tasks.datasets.cleanup import deletion_cursor, enqueue, finish, session_rows
from webapp.tasks.datasets.metrics import session_prefix, start_session
from webapp.tasks.datasets.sources import dataset_source
from webapp.fleet import DOWNLOAD_ROLES, ONLINE_SECONDS, database_time
from webapp.tasks.instance_selection import assign, selection
from webapp.tasks.admission import DATASET_ACTIVE_STATES, dataset_in_flight, require_dataset_idle, require_video_idle


def selected_dataset(db, instance, *, lock=False):
    identity = db.execute(select(assignments.c.job_id)
        .where(assignments.c.instance_id == instance, assignments.c.dataset_state.is_not(None))).scalar_one_or_none()
    statement = select(jobs).where(jobs.c.id == identity)
    if not identity:
        return None
    return db.execute(statement.with_for_update() if lock else statement).mappings().first()


def delete_job(db, store, job, confirmation):
    if confirmation != job['name']:
        raise ValueError('请输入完整任务名称确认删除。')
    identity = job['id']
    selected = (assignments.c.job_id == identity) & assignments.c.dataset_state.is_not(None)
    accepting = job['state'] in DATASET_ACTIVE_STATES and not job['paused'] and db.execute(
        select(assignments.c.instance_id).where(selected, assignments.c.dataset_state == 'running').limit(1)
    ).first()
    if accepting:
        raise Conflict('请先在下载工作台或下载实例暂停此任务，等在途文件处理完毕后再删除。')
    running = (objects.c.job_id == identity) & (objects.c.state == 'running')
    # 先锁执行中的文件租约，再判断是否过期，避免待删除任务的租约被迟到续租。
    leases = db.execute(select(objects.c.lease_until).where(running).with_for_update()).scalars().all()
    now = database_time(db, store.db.mysql)
    scanning = job['scan_owner'] and job['scan_until'] > now
    transferring = any(lease > now for lease in leases)
    if scanning or transferring:
        raise Conflict('请先在下载工作台或下载实例暂停此任务，等在途文件处理完毕后再删除。')
    # 启动和首次领取会登记实例会话。会话保留到任务清理结束，可直接定位参与实例。
    participants = {key.removeprefix(session_prefix(identity)) for key in
                    db.execute(select(settings.c.key).where(session_rows(identity))).scalars()}
    if job['scan_instance_id']:
        participants.add(job['scan_instance_id'])
    for instance in participants:
        enqueue(db, identity, instance)
    # 文件清单用于识别同名正式文件。仅在各实例完成回收后移除清单与任务凭据。
    if leases:
        db.execute(objects.update().where(running).values(state='queued', owner=None, lease_until=0, instance_id=None))
    db.execute(jobs.update().where(jobs.c.id == identity).values(state='deleted', paused=1, busy=0,
        scan_owner=None, scan_instance_id=None, scan_until=0, cursor=deletion_cursor(db, job)))
    if store.fleet:
        stopped = select(assignments.c.instance_id).where(selected, assignments.c.dataset_state == 'stopping')
        db.execute(instances.update().where(instances.c.id.in_(stopped)).values(stop_requested=0))
    db.execute(assignments.delete().where(selected))
    return not job['total'] and finish(db, identity)


def requeue_failed(db, job, file_seq=None):
    from webapp.tasks.datasets.link_imports import retry_link_failures
    job_id = job['id']
    if job['source_type'] == 'links':
        return retry_link_failures(db, job, file_seq)
    # 新一轮领取重新计数和分配实例。按任务和失败状态过滤，保护在途文件和已交付记录。
    failed = objects.update().where(objects.c.job_id == job_id, objects.c.state == 'failed')
    if file_seq is not None:
        failed = failed.where(objects.c.seq == file_seq)
    return db.execute(failed.values(state='queued', attempts=0, instance_id=None, available_at=0,
                                    owner=None, lease_until=0, error=None)).rowcount


def require_current_layout(db, job):
    # 启动和重试共用目录校验，防止旧组学清单再次按过时的路径交付。
    if job['total']:
        from webapp.tasks.datasets.transfer import is_legacy_layout
        if is_legacy_layout(db, job):
            raise Conflict(dataset_source(job['source_type']).legacy_error)


def retry_files(db, job, file_seq=None):
    # 生成交付清单时需要固定的文件结果，等生成完成后才能重新排队。
    if job['state'] not in ('scanning', 'transferring', 'failed'):
        raise Conflict('当前任务状态无法重试文件。')
    require_current_layout(db, job)
    # 调用方持有任务行锁，和文件结算采用相同的锁序，避免重复重试时重复扣减失败数。
    count = requeue_failed(db, job, file_seq) if job['failed'] else 0
    if not count:
        raise Conflict('该文件不在当前任务的失败队列中，请刷新文件清单。')
    # 已结束的失败任务恢复到传输阶段。正在扫描的任务继续使用原游标和租约。
    # 领取权限沿用下载实例的当前分配和暂停状态，由工作台和实例页面控制。
    state = 'transferring' if job['state'] == 'failed' else job['state']
    db.execute(jobs.update().where(jobs.c.id == job['id']).values(
        state=state, failed=job['failed'] - count, finished_at=None))


def retry_file(db, job, file_seq):
    if type(file_seq) is not int or not 0 < file_seq <= 2**63 - 1:
        raise ValueError('无效的文件编号。')
    retry_files(db, job, file_seq)


def control(db, store, job, instance, action):
    # 调用方先取得来源切换锁，再锁任务行。领取和结算都先锁任务行，切换时不会漏过在途租约。
    identity = job['id']
    selected = selection(db, instance)
    same = selected and selected['job_id'] == identity
    state = job['state']
    now = database_time(db, store.db.mysql)
    if action in ('pause', 'stop'):
        if not same or state not in DATASET_ACTIVE_STATES:
            raise Conflict('当前实例没有在执行此任务。')
        if selected['dataset_state'] != 'stopping' or action == 'stop':
            db.execute(assignments.update().where(assignments.c.instance_id == instance)
                       .values(dataset_state='stopping' if action == 'stop' else 'paused'))
        if store.fleet:
            db.execute(instances.update().where(instances.c.id == instance)
                       .values(paused=1, stop_requested=int(action == 'stop' or selected['dataset_state'] == 'stopping')))
        return

    if action == 'retry':
        retry_files(db, job)
        return
    if action != 'start' or state not in (*DATASET_ACTIVE_STATES, 'draft', 'scan_failed'):
        raise Conflict('当前任务状态无法执行该操作。')
    require_current_layout(db, job)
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
    if same and selected['dataset_state'] == 'stopping' and db.execute(select(jobs.c.id).where(
            jobs.c.id == identity, dataset_in_flight(now, [instance]))).first():
        raise Conflict('正在清理当前实例的数据集临时文件，请稍后启动。')

    changes = dict(paused=0, error=None)
    if state in ('draft', 'scan_failed'):
        # 已在创建时导入的清单可以直接领取，扫描失败的远程来源仍需按游标续扫。
        changes.update(state='transferring' if state == 'draft' and job['total'] else 'scanning', scan_until=0)
    db.execute(jobs.update().where(jobs.c.id == identity).values(**changes))
    assign(db, store, instance, identity, job['source_type'], dataset_state='running')
    if not same or selected['dataset_state'] != 'running' or job['paused'] or state not in DATASET_ACTIVE_STATES:
        start_session(db, store, identity, instance, now)
    if node:
        db.execute(instances.update().where(instances.c.id == instance).values(paused=1, stop_requested=0, error=''))
    else:
        db.execute(settings.update().where(settings.c.key == 'downloads_paused').values(value='true'))
