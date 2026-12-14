"""The download workbench controls one executor, with a durable job selection."""
import math
import time
import hashlib
import json

from flask import jsonify, request
from sqlalchemy import func, select
from werkzeug.exceptions import Conflict

from webapp.config.schema import DEFAULTS
from webapp.database import download_instance_tasks as assignments
from webapp.database import dataset_jobs, delivery_work, download_resources, instances, settings, tasks
from webapp.fleet import DOWNLOAD_ROLES, ONLINE_SECONDS, database_time
from webapp.tasks.video.jobs import Jobs
from webapp.tasks.instance_selection import assign, selection, video_selection
from webapp.tasks.admission import (DATASET_ACTIVE_STATES, dataset_in_flight, lock_selection,
                                     require_dataset_idle, require_video_idle, video_postprocessing)


def transfer_summary(tasks, stamp=None):
    """Calculate one server-side transfer snapshot for every workbench view."""
    stamp = time.time() if stamp is None else stamp
    transferring, measured, speed = 0, 0, 0
    for task in tasks:
        progress = task.get('progress') or {}
        if task.get('status') != 'running' or progress.get('stage') != 'downloading':
            continue
        transferring += 1
        reported = task.get('progress_updated_at') or progress.get('_reported_at')
        changed = progress.get('last_bytes_at')
        rate = progress.get('speed')
        if (not reported or stamp - reported > 10 or reported - stamp > 5 or (changed and stamp - changed > 10)
                or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate < 0):
            continue
        measured += 1
        speed += rate
    return dict(time=stamp, transferring=transferring, measured=measured, speed=speed)


def compact_status(value, cache=None, identity='local'):
    """Keep task details in the inspector; the header needs one speed sum."""
    value = dict(value)
    value['transfer_summary'] = transfer_summary(value.get('active_tasks', []))
    from webapp.workbench_live import disk_wait_counts, live_workers
    value['disk_waiting'] = disk_wait_counts(live_workers(cache, identity, time.time())) if cache else None
    value.pop('active_tasks', None)
    if value.get('job'):
        value['job'] = {key: item for key, item in value['job'].items()
                        if key not in ('running_videos', 'imports', 'transfer_speed')}
    return value


def account_summary(db, config, rate, identity, active, *, online, paused):
    """Reuse the account inspector's classification inputs, without probes or credentials."""
    from webapp.concurrency_diagnostics import cookie_allocation
    from webapp.throughput import policy_key
    stamp = time.time()
    if not config.get('youtube_cookie_pool'):
        return dict(sample_time=stamp, accounts=[])
    fresh = bool(rate and rate.get('policy') == policy_key(config)
                 and 0 <= stamp - rate.get('time', 0) < 20)
    pool = (rate or {}).get('cookie_pool') if fresh else None
    scope = 'youtube-cookie-pool:' + identity
    raw = db.execute(select(download_resources.c.state).where(
        download_resources.c.key == hashlib.sha256(scope.encode()).hexdigest())).scalar_one_or_none()
    allocation = cookie_allocation(config, identity, pool, {'occupied': [], 'effective': 10000},
        ({scope: json.loads(raw) if raw else {}},), stamp, active, [], online=online, paused=paused)
    return dict(sample_time=(pool or {}).get('sampled_at'), accounts=allocation['accounts'])


class Workbench:
    def __init__(self, store):
        self.store = store
        self.jobs = Jobs(store)

    def visible_job(self, identity, *, compact=False):
        job = self.jobs.detail(identity, details=not compact) if identity else None
        return job if job and not job['deleted'] else None

    def node(self, identity, db, *, lock=False):
        statement = select(instances).where(instances.c.id == identity, instances.c.role.in_(DOWNLOAD_ROLES))
        row = db.execute(statement.with_for_update() if lock else statement).mappings().first()
        if not row:
            raise ValueError('请先选择一个下载实例。')
        return row

    @staticmethod
    def decorate_cookie_names(tasks, base, store, *, scope=None):
        """Attach the current Cookie label without exposing Cookie contents."""
        if not tasks or not (base or scope):
            return tasks
        ids = {(task.get('progress') or {}).get('cookie_profile_id') for task in tasks
               if not (task.get('progress') or {}).get('cookie_profile_name')}
        ids.discard(None)
        if not ids:
            return tasks
        try:
            from webapp.cookie_profiles import CookieProfiles
            from webapp.database import cookie_profiles
            scope = scope or CookieProfiles.scope_for(base, store)
            # Display reads need metadata only, without data conversion or
            # credential materialization on every workbench poll.
            with store.connect() as db:
                names = dict(db.execute(select(cookie_profiles.c.id, cookie_profiles.c.name).where(
                    cookie_profiles.c.scope == scope, cookie_profiles.c.id.in_(ids),
                    cookie_profiles.c.deleted == 0)).all())
        except Exception:
            names = {}
        result = []
        for task in tasks:
            progress = task.get('progress') or {}
            identity = progress.get('cookie_profile_id')
            if identity and not progress.get('cookie_profile_name'):
                task = {**task, 'progress': {**progress,
                    'cookie_profile_name': names.get(identity, identity)}}
            result.append(task)
        return result

    def status(self, identity, preview=None, *, compact=False, summary_only=False):
        with self.store.connect() as db:
            row = self.node(identity, db)
            from webapp.disk_diagnostics import summary
            disk_summary = summary(db, identity)
            selected = db.execute(video_selection(identity)).scalar_one_or_none()
            from webapp.repositories.task_codec import LIST_FIELDS
            active_query = select(*LIST_FIELDS).where(
                tasks.c.instance_id == identity, tasks.c.action == 'download',
                tasks.c.status == 'running').order_by(tasks.c.seq)
            active = [] if summary_only else self.store.decode_many(db.execute(
                active_query if compact else active_query.limit(100)).mappings())
            running_counts = dict(db.execute(select(tasks.c.batch_id, func.count()).where(
                tasks.c.instance_id == identity, tasks.c.action == 'download',
                tasks.c.status == 'running').group_by(tasks.c.batch_id)).all())
            running = sum(running_counts.values())
            telemetry = (self.store.progress_cache.read_instances([identity]) or {}).get(identity, {})
            heartbeat = telemetry.get('heartbeat', row['heartbeat'])
            online = heartbeat > self.store.fleet.clock(db) - ONLINE_SECONDS
            cleaning = bool(self.store.pending_stop_cleanup(db, identity))
            paused = bool(row['paused']) or cleaning
            enabled = not paused and not row['stop_requested']
            from webapp.disk_budget import resource_blocked
            blocked = resource_blocked(self.store, db, identity)
            error = row['error']
            session = self.store.statistics.current_session(db, identity)
            local = json.loads(row['config'])
            rate = telemetry.get('throughput') or local.get('throughput') or {}
            config = {**local.get('config', {}), **self.store.fleet.resource_limits(row)}
            accounts = None
            if not summary_only:
                local_ids = set(db.execute(select(delivery_work.c.task_id).where(delivery_work.c.instance_id == identity)).scalars())
                accounts = account_summary(db, config, rate, identity,
                                           [task for task in active if task['id'] not in local_ids],
                                           online=online, paused=paused)
            elif online:
                # 状态栏只需仍在执行的账号任务，排除本地后处理并优先使用 Redis 的任务进度。
                account_tasks = []
                if running and config.get('youtube_cookie_pool'):
                    fields = (tasks.c.id, tasks.c.status, tasks.c.progress, tasks.c.worker_id,
                              tasks.c.started_at, tasks.c.attempts, tasks.c.lease_until)
                    local_work = select(delivery_work.c.task_id).where(delivery_work.c.task_id == tasks.c.id)
                    account_tasks = self.store.decode_many(db.execute(active_query.with_only_columns(
                        *fields).where(~local_work.exists())).mappings())
                accounts = account_summary(db, config, rate, identity, account_tasks, online=online, paused=paused)
            pending = summary_only and bool(selected) and not running and video_postprocessing(db, [identity])
        if not compact and not summary_only:
            active = self.decorate_cookie_names(active, None, self.store, scope=identity)
            from webapp.notifications import attach_tasks
            with self.store.connect() as db:
                active = attach_tasks(db, active)
        lock, job = self.resolve_video(selected, preview, compact=compact, summary_only=summary_only,
                                       enabled=enabled, draining=running or pending, cleaning=cleaning)
        if job:
            desired = selected == job['id'] and enabled
            job = {**job, 'running': running_counts.get(job['id'], 0) if summary_only else sum(task['batch_id'] == job['id'] for task in active),
                   'released': desired, 'desired_running': desired,
                   'waiting_reason': (error or ('当前实例离线。' if not online else
                       '等待下载实例释放磁盘空间' if blocked else '')) if desired and job['queued'] else '',
                   'running_videos': [task for task in active if task['batch_id'] == job['id']]}
            job['state'] = self.jobs.execution_state(job)
        return dict(instance_id=identity, selected_job_id=selected, job=job, paused=paused,
                    stop_requested=bool(row['stop_requested']), cleaning_temporary=cleaning, online=online, running=running,
                    queued=job['queued'] if job else 0, active_tasks=active, error=error, session=session,
                    disk=disk_summary, hls_buffer=rate.get('hls_buffer') if online else None, account_summary=accounts,
                    selection_lock=lock)

    def resolve_video(self, selected, preview, *, compact, summary_only, enabled, draining, cleaning=False):
        # 预览参数只在可以切换时生效，刷新或直接打开另一任务的链接也会显示在途任务。
        if summary_only and selected and (enabled or draining or cleaning):
            current = self.visible_job(selected, compact=True)
            if current:
                # YouTube 开关仍打开时，追加视频后会继续领取，因此即使队列清空也保持锁定。
                active = enabled if self.store.fleet else enabled and current['released']
                reason = 'cleaning' if cleaning else 'active' if active else 'draining' if draining else None
                if reason:
                    return dict(job_id=selected, reason=reason), current
                if not preview or preview == selected:
                    return None, current
        return None, self.visible_job(preview or selected, compact=compact or summary_only)

    def choose(self, instance, job_id, expected_job):
        from webapp.tasks.datasets.transfer import transaction
        if job_id is not None and (not isinstance(job_id, str) or not 0 < len(job_id) <= 32):
            raise ValueError('请选择一个有效的下载任务。')
        with transaction(self.store) as db:
            lock_selection(db, self.store)
            if self.store.fleet:
                self.node(instance, db, lock=True)
            current = selection(db, instance)
            current_job = current['job_id'] if current else None
            if current_job == job_id:
                return
            if current_job != expected_job:
                raise Conflict('实例任务已变更，请刷新后重新选择。')
            if self.store.pending_stop_cleanup(db, instance):
                raise Conflict('正在清理临时文件，清理完成后可以切换任务。')
            require_dataset_idle(db, self.store, [instance])
            require_video_idle(db, self.store, [instance])
            if job_id is None:
                db.execute(assignments.delete().where(assignments.c.instance_id == instance))
            elif db.execute(select(dataset_jobs.c.id).where(dataset_jobs.c.id == job_id,
                    dataset_jobs.c.state != 'deleted')).scalar_one_or_none():
                task_type = db.execute(select(dataset_jobs.c.source_type).where(dataset_jobs.c.id == job_id)).scalar_one()
                assign(db, self.store, instance, job_id,
                      task_type, dataset_state='paused')
            else:
                self.jobs.require(db, job_id)
                assign(db, self.store, instance, job_id, 'youtube')
            if self.store.fleet:
                db.execute(instances.update().where(instances.c.id == instance).values(paused=1, stop_requested=0, error=''))
            else:
                db.execute(settings.update().where(settings.c.key == 'downloads_paused').values(value='true'))

    def control_dataset(self, instance, action, job_id):
        from webapp.tasks.datasets.control import control
        from webapp.tasks.datasets.transfer import transaction

        with transaction(self.store) as db:
            # 在来源切换锁内再确认任务，防止旧页面的操作作用到刚切换的实例任务。
            lock_selection(db, self.store)
            current = selection(db, instance)
            if current and current['task_type'] != 'youtube':
                if current['job_id'] != job_id:
                    raise Conflict('实例任务已变更，请刷新后重新操作。')
                job = db.execute(select(dataset_jobs).where(dataset_jobs.c.id == job_id)
                                 .with_for_update()).mappings().first()
                if not job or job['state'] == 'deleted':
                    raise Conflict('所选任务已删除，请重新选择任务。')
                control(db, self.store, job, instance, action)
                return True
            if isinstance(job_id, str) and db.execute(select(dataset_jobs.c.id).where(
                    dataset_jobs.c.id == job_id)).scalar():
                raise Conflict('请先为当前实例选择此任务。')
            return False

    def control(self, identity, action, job_id=None, expected=None):
        if action not in ('start', 'pause', 'stop'):
            raise ValueError('不支持的工作台操作。')
        if action == 'start' and not isinstance(job_id, str):
            raise ValueError('请选择一个有效的下载任务。')
        with self.store.connect() as db:
            if self.store.db.sqlite:
                db.exec_driver_sql('BEGIN IMMEDIATE')
            # Share admission's lock order so no claim can slip past a stop or job switch.
            lock_selection(db, self.store)
            row = self.node(identity, db, lock=True)
            current = selection(db, identity)
            selected = current['job_id'] if current else None
            if action == 'start':
                require_dataset_idle(db, self.store, [identity])
                if self.store.pending_stop_cleanup(db, identity):
                    raise Conflict('正在清理停止任务的临时文件，请稍后开始下载。')
                if expected and any(row[k] != expected[k] for k in
                        ('boot_id', 'config', 'limits', 'paused', 'stop_requested')):
                    raise Conflict('检查期间实例设置或开关发生变化，请重新开始。')
                if expected and selected != expected['selected_job_id']:
                    raise Conflict('检查期间实例任务发生变化，请重新开始。')
                if row['heartbeat'] <= self.store.fleet.clock(db) - ONLINE_SECONDS:
                    raise ValueError('当前实例离线，请恢复连接后开始。')
                self.jobs.require(db, job_id)
                self.jobs.ensure(db, job_id, {})
                counts = self.store._counts(db, ['batch:' + job_id])
                from webapp.database import imports, job_imports
                importing = db.execute(select(imports.c.id).join(job_imports, imports.c.id == job_imports.c.id).where(
                    job_imports.c.job_id == job_id, imports.c.finished == 0).limit(1)).first()
                if not (counts.get('queued') or counts.get('running') or importing):
                    raise ValueError('任务没有待处理视频，请先追加视频或重试失败条目。')
                self.jobs.stop_running(db, (tasks.c.instance_id == identity) &
                    ((tasks.c.batch_id != job_id) | tasks.c.batch_id.is_(None)))
                assign(db, self.store, identity, job_id, 'youtube')
                db.execute(instances.update().where(instances.c.id == identity).values(
                    paused=0, stop_requested=0, error=''))
                self.store.statistics.start_session(db, identity)
            else:
                if current and (current['task_type'] != 'youtube' or (job_id and selected != job_id)):
                    raise Conflict('实例任务已变更，请刷新后重新操作。')
                db.execute(instances.update().where(instances.c.id == identity).values(
                    paused=1, stop_requested=int(action == 'stop')))
                if action == 'stop':
                    # 保留运行中的租约，直到下载实例终止了对应的写入进程。
                    self.store.request_stop_cleanup(db, identity)
                self.store.statistics.stop_session(db, identity)
            self.store.statistics.settle(db, instance_id=identity)


def register_workbench(app, store, configuration, preflight):
    workbench = Workbench(store)
    from webapp.display_cache import display_cache
    views = display_cache(app)

    @app.put('/api/jobs/workbench/selection')
    def choose_download_task():
        from webapp.fleet_routes import selected_id
        if store.fleet and not store.fleet.can_manage:
            return jsonify(error='此接口仅供管理端使用。'), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not {'job_id', 'expected_job_id'} <= data.keys():
            raise ValueError('请提交任务选择和当前实例任务。')
        workbench.choose(selected_id() if store.fleet else 'local', data['job_id'], data['expected_job_id'])
        return jsonify(selected_job_id=data['job_id'])

    @app.route('/api/jobs/workbench', methods=['GET', 'POST'])
    def download_workbench():
        compact = request.args.get('compact') == '1'
        summary_only = request.method == 'GET' and request.args.get('summary') == '1'
        fleet = store.fleet
        if not fleet:
            # A standalone service has exactly one executor.
            config, base = configuration()
            if request.method == 'POST':
                data = request.get_json(silent=True)
                if not isinstance(data, dict):
                    raise ValueError('请提交 JSON 对象。')
                action = data.get('action')
                if workbench.control_dataset('local', action, data.get('job_id')):
                    return jsonify(ok=True)
                if action == 'start':
                    preflight(config, base)
                    from webapp.fleet import POLICY_FIELDS
                    latest, _ = configuration()
                    if any(config.get(key) != latest.get(key) for key in POLICY_FIELDS):
                        raise Conflict('检查期间下载策略发生变化，请重新开始。')
                workbench.jobs.control(data.get('job_id') or store.selected_download_job(), action,
                    config, {'resume_system': action == 'start'})
            preview = request.args.get('job_id')
            queue = store.download_queue()
            active = [] if summary_only else store.page(actions=['download'], status='active', limit=100, order='asc')['items']
            active = Workbench.decorate_cookie_names(active, base, store)
            if not compact and not summary_only:
                from webapp.notifications import attach_tasks
                with store.connect() as db:
                    active = attach_tasks(db, active)
            with store.connect() as db:
                identity = store.selected_download_job(db)
                pending = summary_only and bool(identity) and not queue['running'] and video_postprocessing(db)
                session = store.statistics.current_session(db)
                from webapp.disk_diagnostics import summary
                disk_summary = summary(db, 'local')
                try:
                    rate = json.loads((store.directory / 'throughput.json').read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    rate = None
                accounts = account_summary(db, config, rate, 'local', active, online=True, paused=queue['paused'])
            lock, job = workbench.resolve_video(identity, preview, compact=compact, summary_only=summary_only,
                enabled=not queue['paused'], draining=queue['running'] or pending)
            value = dict(instance_id=None, selected_job_id=identity, job=job, selection_lock=lock,
                paused=queue['paused'] or not job or not job['released'], running=queue['running'],
                queued=job['queued'] if job else 0, online=True, active_tasks=active, error='', session=session,
                disk=disk_summary, hls_buffer=(rate or {}).get('hls_buffer'), account_summary=accounts)
            if compact:
                value = compact_status(value, store.progress_cache, 'local')
            else:
                value = {**value, 'transfer_summary': transfer_summary(value.get('active_tasks', []))}
                attach_dataset(store, value, preview, 'local', config=config, summary_only=summary_only)
            return jsonify(value)
        if not fleet.can_manage:
            return jsonify(error='此接口仅供管理端使用。'), 403
        from webapp.fleet_routes import selected_id, rpc
        identity = selected_id()
        if request.method == 'POST':
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                raise ValueError('请提交 JSON 对象。')
            if workbench.control_dataset(identity, data.get('action'), data.get('job_id')):
                return jsonify(ok=True)
            expected = None
            if data.get('action') == 'start':
                with store.connect() as db:
                    expected = dict(workbench.node(identity, db))
                    current = selection(db, identity)
                    expected['selected_job_id'] = current['job_id'] if current else None
                rpc(fleet, identity, '/api/fleet/preflight', method='POST', data={})
            workbench.control(identity, data.get('action'), data.get('job_id'), expected)
        preview = request.args.get('job_id')
        def read():
            value = workbench.status(identity, preview, compact=compact, summary_only=summary_only)
            if not compact:
                value['transfer_summary'] = transfer_summary(value['active_tasks'])
                attach_dataset(store, value, preview, identity, summary_only=summary_only)
            return value

        value = views.read(('workbench', identity, preview, compact, summary_only), read)
        if compact:
            value = compact_status(value, store.progress_cache, identity)
        return jsonify(value)


def attach_dataset(store, value, preview, instance, *, config=None, summary_only=False):
    if value['selection_lock']:
        return
    from webapp.tasks.datasets.catalog import catalog_rows
    with store.connect() as db:
        now = database_time(db, store.db.mysql)
        selected = db.execute(select(dataset_jobs.c.id, dataset_jobs.c.state, dataset_jobs.c.paused,
            assignments.c.dataset_state.label('selection_state'), dataset_in_flight(now, [instance]).label('in_flight'))
            .join(assignments, assignments.c.job_id == dataset_jobs.c.id)
            .where(assignments.c.instance_id == instance,
                   assignments.c.dataset_state.is_not(None))).first()
        if selected:
            value['selected_job_id'] = selected.id
        if not summary_only and preview and value['job']:
            return
        active = bool(selected and selected.state in DATASET_ACTIVE_STATES and not selected.paused
                      and selected.selection_state == 'running')
        draining = bool(selected and selected.in_flight)
        identity = selected.id if selected and (active or draining or not preview) else preview
        if not identity or (value['job'] and value['job']['id'] == identity):
            return
        rows = catalog_rows(db, [identity])
        if not rows:
            return
        dataset = rows[0]
        selected_here = bool(selected and selected.id == identity)
        if dataset['task_type'] == 'nemo':
            if config is None:
                saved_config = db.execute(select(instances.c.config).where(instances.c.id == instance)).scalar_one()
                config = json.loads(saved_config).get('config', {})
            dataset['scan_only'] = not config.get('nemo_download_enabled', DEFAULTS['nemo_download_enabled'])
        dataset.update(selected_here=selected_here, paused=int(not (selected_here and active)),
                       in_flight=bool(selected_here and draining),
                       stopping=bool(selected_here and draining and selected.selection_state == 'stopping'))
        value['dataset'] = dataset
        if not summary_only:
            return
        value['job'] = None
        from webapp.tasks.datasets.metrics import session_status
        session = session_status(db, dataset, instance, now)
        value['dataset_metrics'] = dict(download_bps=(store.progress_cache.read_dataset_speed(instance)
                                                     if selected_here and (active or draining) else None),
                                        output_mbps=session['output_mbps'] if session else None,
                                        session_bytes_exact=session['file_bytes_exact'] if session else None)
        if dataset['state'] not in DATASET_ACTIVE_STATES:
            return
        if not dataset['paused']:
            value['selection_lock'] = dict(job_id=identity, reason='active')
        elif selected_here and draining:
            value['selection_lock'] = dict(job_id=identity, reason='cleaning' if dataset['stopping'] else 'draining')
