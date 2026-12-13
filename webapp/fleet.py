"""MySQL-backed instance registry, execution policy and transactional admission."""
import json
import os
from pathlib import Path
import re
import secrets
import socket
import time
import uuid

from sqlalchemy import and_, func, select, text

from webapp.database import instances, settings, tasks, counters, download_lists, cookie_profiles, job_profiles
from webapp.database import download_instance_tasks as assignments
from webapp.config.schema import POLICY_FIELDS, LOCAL_FIELDS, RESOURCE_LIMITS, DEFAULTS
from webapp.service_role import normalize_role

ONLINE_SECONDS = 45
DOWNLOAD_ROLES = ('hybrid',)
DB_HEARTBEAT_SECONDS = 15


class InstanceIdentityConflict(ValueError):
    def __init__(self, identity, host, retry_after):
        self.identity, self.host = identity, host
        self.retry_after = max(0, min(ONLINE_SECONDS, retry_after))
        super().__init__(f'实例 ID 已在线：{identity}，登记主机：{host}。'
                         '请为每个同时运行的实例使用独立状态目录及 VIDEO_INSTANCE_ID。')


def database_time(db, mysql):
    return float(db.execute(text('SELECT UNIX_TIMESTAMP(NOW(6))')).scalar_one()) if mysql else time.time()


class Fleet:
    def __init__(self, store, role, *, identity=None, url='', name=None):
        self.store, self.role = store, normalize_role(role)
        path = store.directory / 'instance.json'
        try:
            with path.open('x', encoding='utf-8') as output:
                json.dump({'id': uuid.uuid4().hex, 'token': secrets.token_urlsafe(40)}, output)
        except FileExistsError:
            pass
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.id = (identity or os.environ.get('VIDEO_INSTANCE_ID')
                   or (store.fleet.id if store.fleet else None) or saved['id'])
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', self.id):
            raise ValueError('VIDEO_INSTANCE_ID 只能包含 1 到 64 位字母、数字、下划线或短横线。')
        self.token, self.boot_id = saved['token'], uuid.uuid4().hex
        self.url = (url or os.environ.get('VIDEO_INSTANCE_URL', '')).rstrip('/')
        if self.url:
            from urllib.parse import urlsplit
            parsed = urlsplit(self.url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
                raise ValueError('VIDEO_INSTANCE_URL 请填写管理端可访问的实例 HTTP(S) 地址，不带路径或账号。')
        self.name = name or os.environ.get('VIDEO_INSTANCE_NAME') or socket.gethostname()
        self.local = None
        self._last_db_beat = 0.0
        store.fleet = self

    @property
    def can_manage(self):
        return True

    @property
    def can_download(self):
        return True

    def untargeted_actions(self):
        return ('download', 'import')

    def clock(self, db):
        return database_time(db, self.store.db.mysql)

    def initialize(self, config, base, clash_directory):
        with self.store.connect() as db:
            if self.store.db.sqlite:
                db.exec_driver_sql('BEGIN IMMEDIATE')
            self.store.db.ensure(db, settings, {'key': 'fleet_budget', 'value': '0'})
            db.execute(select(settings.c.value).where(settings.c.key == 'fleet_budget').with_for_update()).scalar_one()
            previous = db.execute(select(instances).where(instances.c.id == self.id)).mappings().first()
            stamp = self.clock(db)
            if previous and previous['heartbeat'] > stamp - ONLINE_SECONDS:
                import psutil
                if previous['host'] != socket.gethostname() or psutil.pid_exists(previous['pid']):
                    raise InstanceIdentityConflict(self.id, previous['host'], previous['heartbeat'] + ONLINE_SECONDS - stamp)
            self.store.db.ensure(db, settings, {'key': 'fleet_enabled', 'value': 'true'})
            values = {'id': self.id, 'name': self.name[:100], 'role': self.role, 'host': socket.gethostname(),
                      'pid': os.getpid(), 'boot_id': self.boot_id, 'heartbeat': self.clock(db),
                      'url': self.url, 'token': self.token, 'config': previous['config'] if previous else '{}', 'limits': '{}',
                      'paused': int(self.can_download), 'stop_requested': 0, 'error': ''}
            updates = {key: values[key] for key in values if key not in ('id', 'limits', 'paused', 'stop_requested', 'name')}
            db.execute(self.store.db.upsert(instances, values, ['id'], updates))
        self.save_local(config, base, clash_directory)
        runtime = self.store.directory / 'fleet-runtime.json'
        temporary = runtime.with_suffix('.tmp')
        temporary.write_text(json.dumps({'role': self.role, 'id': self.id, 'boot_id': self.boot_id}), encoding='utf-8')
        temporary.replace(runtime)

    def row(self, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.row(connection)
        return db.execute(select(instances).where(instances.c.id == self.id)).mappings().one()

    def save_local(self, config, base, clash_directory):
        from Utils.config import video_directory
        self.local = {'config': dict(config), 'base': str(base), 'clash_directory': str(clash_directory),
                      'directory': str(video_directory(config, Path(base)).resolve())}
        with self.store.connect() as db:
            previous = json.loads(self.row(db)['config'])
            changed = any(previous.get('config', {}).get(k) != config.get(k) for k in POLICY_FIELDS)
            self.local['policy_version'] = max(1, previous.get('policy_version', 0) + int(changed))
            db.execute(instances.update().where(instances.c.id == self.id, instances.c.boot_id == self.boot_id)
                       .values(config=json.dumps(self.local, ensure_ascii=False)))

    def resource_limits(self, row=None):
        """Only resource controls may override the node's saved configuration."""
        values = json.loads((self.row() if row is None else row)['limits'])
        if not isinstance(values, dict) or set(values) - set(RESOURCE_LIMITS):
            raise ValueError('实例资源配置包含无效字段，请使用当前结构重新初始化测试数据。')
        return values

    def local_settings(self, db=None):
        row = self.row(db)
        local = json.loads(row['config'])
        local['config'].update(self.resource_limits(row))
        return local

    def policy(self, *, active=False, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.policy(active=active, db=connection)
        if active:
            value = db.execute(select(settings.c.value).where(settings.c.key == 'fleet_active_policy')).scalar_one_or_none()
            return json.loads(value) if value else None
        local = self.local_settings(db)
        return {'version': local.get('policy_version', 1),
                'config': {k: local['config'][k] for k in POLICY_FIELDS if k in local['config']}}

    def save_policy(self, config):
        """Update this instance only; HTTP saves also persist YAML."""
        local = self.local_settings()
        self.save_local({**local['config'], **config}, local['base'], local['clash_directory'])
        return self.policy()

    def execution_policy(self, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.execution_policy(connection)
        return self.policy(db=db) if self.store.workbench_job(db) or self.policy(active=True, db=db) else None

    def activate(self, db, expected_version=None):
        # This shared record grants execution permission, never supplies strategy.
        value = {'version': 1, 'config': {}}
        db.execute(self.store.db.upsert(settings, {'key': 'fleet_active_policy', 'value': json.dumps(value)}, ['key']))

    def execution(self, payload, db):
        local = self.local_settings(db)
        policy = self.execution_policy(db)
        if not policy:
            raise ValueError('尚未从管理后台开始下载。')
        result = {**payload, 'base': local['base'], 'config': dict(local['config']),
                  'policy_version': policy['version']}
        result.pop('clash', None)
        if result['config'].get('proxy_mode') == 'clash':
            result['clash'] = {'directory': local['clash_directory']}
        return result

    def admission(self, db, *, lock=True):
        from webapp.disk_budget import resource_blocked
        if resource_blocked(self.store, db):
            return False
        statement = select(settings.c.value).where(settings.c.key == 'fleet_budget')
        budget = db.execute(statement.with_for_update() if lock else statement).scalar_one()
        # One short database lock serializes slot allocation across all instances.
        row = self.row(db)
        stamp = self.clock(db)
        if (not self.can_download or row['paused'] or row['boot_id'] != self.boot_id
                or row['heartbeat'] < stamp - ONLINE_SECONDS
                or not (self.store.workbench_job(db) or self.policy(active=True, db=db))):
            return False
        from webapp.database import delivery_work
        active = and_(tasks.c.status == 'running', ~select(delivery_work.c.task_id).where(delivery_work.c.task_id == tasks.c.id).exists())
        valid = tasks.c.lease_until > stamp
        global_count = db.execute(select(func.count()).select_from(tasks).where(active, valid, tasks.c.action == 'download')).scalar_one()
        local_count = db.execute(select(func.count()).select_from(tasks).where(active, valid, tasks.c.action == 'download', tasks.c.instance_id == self.id)).scalar_one()
        from webapp.throughput import runtime_limits
        config = self.local_settings(db)['config']
        limit = runtime_limits(config, self.store.directory)['workers']
        return (int(budget) == 0 or global_count < int(budget)) and local_count < limit

    def beat(self, error=None, throughput=None):
        live = self.store.progress_cache.publish_instance(self.id, time.time(), throughput, error or '')
        if live and error is None and time.monotonic() - self._last_db_beat < DB_HEARTBEAT_SECONDS:
            return True
        with self.store.connect() as db:
            values = {'heartbeat': self.clock(db)}
            if error is not None:
                values['error'] = str(error)[:500]
            if throughput is not None and not live:
                local = json.loads(db.execute(select(instances.c.config).where(
                    instances.c.id == self.id).with_for_update()).scalar_one())
                local['throughput'] = throughput
                values['config'] = json.dumps(local, ensure_ascii=False)
            updated = db.execute(instances.update().where(instances.c.id == self.id, instances.c.boot_id == self.boot_id)
                                 .values(**values)).rowcount > 0
            if updated:
                self._last_db_beat = time.monotonic()
            return updated

    def should_stop(self):
        row = self.row()
        return row['boot_id'] != self.boot_id or bool(row['stop_requested'])

    def quarantine(self, identity, reason, *, boot_id=None):
        with self.store.connect() as db:
            db.execute(select(settings.c.value).where(settings.c.key == 'fleet_budget').with_for_update()).first()
            statement = instances.update().where(instances.c.id == identity)
            if boot_id:
                statement = statement.where(instances.c.boot_id == boot_id)
            if db.execute(statement.values(paused=1, error=str(reason)[:500])).rowcount:
                from webapp.download_policy import execution_decision
                execution_decision(self.store, db, identity, error=reason, stamp=self.clock(db))
                # Automatic isolation ends the same lifecycle as a manual pause.
                # In-flight tasks drain before the session is closed; an old
                # boot's health result must not touch the current session.
                self.store.statistics.stop_session(db, identity)

    def list(self, *, compact=False, detail_id=None):
        with self.store.connect() as db:
            stamp = self.clock(db)
            from webapp.database import delivery_work
            network_task = ~select(delivery_work.c.task_id).where(delivery_work.c.task_id == tasks.c.id).exists()
            rows = db.execute(select(instances).order_by(instances.c.name, instances.c.id)).mappings().all()
            live_instances = self.store.progress_cache.read_instances([row['id'] for row in rows]) or {}
            running = db.execute(select(tasks.c.instance_id, func.count()).where(tasks.c.status == 'running',
                tasks.c.action == 'download', network_task).group_by(tasks.c.instance_id)).all()
            counts = dict(running)
            by_instance = {}
            current_tasks = {}
            active = list(db.execute(select(tasks.c.id, tasks.c.instance_id, tasks.c.batch_id,
                    tasks.c.video_id, tasks.c.title, tasks.c.progress, tasks.c.status,
                    tasks.c.worker_id, tasks.c.started_at, tasks.c.attempts, tasks.c.lease_until).where(
                    tasks.c.action == 'download', tasks.c.status == 'running', network_task).order_by(tasks.c.seq)).mappings())
            local_counts = {}
            for identity, status, count in db.execute(select(delivery_work.c.instance_id, tasks.c.status, func.count())
                    .select_from(tasks.join(delivery_work, tasks.c.id == delivery_work.c.task_id))
                    .where(tasks.c.status.in_(('queued', 'running'))).group_by(delivery_work.c.instance_id, tasks.c.status)):
                local_counts.setdefault(identity, {})[status] = count
            live = self.store.progress_cache.read_many(active)
            for task in active:
                progress = live[task['id']]['progress'] if task['id'] in live else json.loads(task['progress'] or '{}')
                by_instance.setdefault(task['instance_id'], []).append(progress)
                current_tasks.setdefault(task['instance_id'], []).append({
                    key: task[key] for key in ('id', 'batch_id', 'video_id', 'title', 'lease_until')} | {'progress': progress})
            totals = {}
            for scope, status, value in db.execute(select(counters).where(counters.c.scope.startswith('instance:'))):
                totals.setdefault(scope.removeprefix('instance:'), {})[status] = int(value)
            result = []
            selections = dict(db.execute(select(assignments.c.instance_id, assignments.c.job_id).where(
                assignments.c.task_type == 'youtube')).all())
            cleaning = set(db.execute(select(settings.c.key).where(
                settings.c.key.in_([self.store.stop_cleanup_key(row['id']) for row in rows]))).scalars())
            jobs = {job['id']: {**job, 'task_type': 'youtube'} for job in db.execute(select(
                download_lists.c.id, download_lists.c.name, download_lists.c.customer).where(
                    download_lists.c.id.in_(list(selections.values())),
                    ~select(job_profiles.c.id).where(job_profiles.c.id == download_lists.c.id,
                        job_profiles.c.deleted == 1).exists())).mappings()}
            pending = dict(db.execute(select(counters.c.scope, counters.c.value).where(
                counters.c.status == 'queued', counters.c.scope.in_(['batch:' + key for key in jobs]))).all())
            for row in rows:
                local = json.loads(row['config'])
                config = {**local.get('config', {}), **self.resource_limits(row)}
                telemetry = live_instances.get(row['id'], {})
                heartbeat = telemetry.get('heartbeat', row['heartbeat'])
                throughput = telemetry.get('throughput') or local.get('throughput')
                error = telemetry.get('error') or row['error']
                progress = by_instance.get(row['id'], [])
                result.append({k: row[k] for k in ('id', 'name', 'role', 'host', 'url', 'heartbeat', 'paused', 'stop_requested', 'error', 'boot_id')} | {
                    'delivery_schema_version': local.get('delivery_schema_version', 0),
                    'cleaning_temporary': self.store.stop_cleanup_key(row['id']) in cleaning,
                    'postprocessing': bool(local_counts.get(row['id'])),
                    'online': heartbeat > stamp - ONLINE_SECONDS, 'running': counts.get(row['id'], 0),
                    'transferring': sum(p.get('stage') == 'downloading' for p in progress),
                    'speed': sum(p.get('speed') or 0 for p in progress if p.get('stage') == 'downloading' and
                        (not p.get('_reported_at') or stamp-p['_reported_at'] <= 10) and
                        (not p.get('last_bytes_at') or stamp-p['last_bytes_at'] <= 10)),
                    'throughput': throughput,
                    'directory': local.get('directory', ''),
                    'policy': {k: config[k] for k in POLICY_FIELDS if k in config},
                    'policy_version': local.get('policy_version', 1),
                    'min_free_gb': config.get('min_free_gb', 2), 'statistics': totals.get(row['id'], {})})
                result[-1]['heartbeat'] = heartbeat
                result[-1]['error'] = error
                result[-1]['resources'] = {key: config.get(key, DEFAULTS[key]) for key in
                    ('download_task_limit', 'youtube_cookie_session_limit', 'youtube_cookie_pool_start_interval')}
                result[-1]['cookie_count'] = len(config.get('youtube_cookie_pool', []))
                result[-1]['current_tasks'] = current_tasks.get(row['id'], [])
                result[-1]['selected_job'] = jobs.get(selections.get(row['id']))
            budget = int(db.execute(select(settings.c.value).where(settings.c.key == 'fleet_budget')).scalar_one())
            from webapp.concurrency_diagnostics import diagnose, read_context
            configurations = [(row['id'], {**json.loads(row['config']).get('config', {}), **self.resource_limits(row)})
                              for row in rows if row['role'] in DOWNLOAD_ROLES
                              and (not compact or row['id'] == detail_id)]
            context = read_context(db, configurations, stamp)
            configs = dict(configurations)
            profile_ids = {profile for config in configs.values() for profile in config.get('youtube_cookie_pool', [])}
            profile_names = {}
            if profile_ids:
                from webapp.database import youtube_accounts, youtube_account_cookies
                source = cookie_profiles.outerjoin(youtube_account_cookies,
                    (youtube_account_cookies.c.instance_id == cookie_profiles.c.scope) & (youtube_account_cookies.c.profile_id == cookie_profiles.c.id))
                source = source.outerjoin(youtube_accounts, youtube_accounts.c.id == youtube_account_cookies.c.account_id)
                for profile in db.execute(select(cookie_profiles.c.scope, cookie_profiles.c.id, cookie_profiles.c.name,
                        youtube_accounts.c.id.label('account_id'), youtube_accounts.c.email).select_from(source)
                        .where(cookie_profiles.c.scope.in_(configs), cookie_profiles.c.id.in_(profile_ids),
                               cookie_profiles.c.deleted == 0)).mappings():
                    profile_names.setdefault(profile['scope'], []).append(dict(profile))
            from webapp.risk_diagnostics import observed, read_auth
            auths = read_auth(db, configs)
            for item in result:
                if item['id'] in configs:
                    item['concurrency'] = diagnose(configs[item['id']], item['id'], by_instance.get(item['id'], []),
                        item['throughput'], context, stamp, global_limit=budget, global_running=sum(counts.values()),
                        paused=item['paused'], online=item['online'], current_tasks=item['current_tasks'],
                        cookie_profiles=profile_names.get(item['id'], []),
                        pending_count=pending.get('batch:' + (selections.get(item['id']) or ''), 0))
                    item['concurrency']['risks'] = observed(configs[item['id']], item['concurrency'],
                        auths.get(item['id']), stamp, error=item['error'])
                    item['concurrency']['auth_checked_at'] = auths.get(item['id'], {}).get('checked_at')
                    local = local_counts.get(item['id'], {})
                    item['concurrency']['local_processing'] = dict(queued=local.get('queued', 0),
                        running=local.get('running', 0),
                        limit=int(configs[item['id']].get('postprocess_limit', DEFAULTS['postprocess_limit'])))
            if compact:
                for item in result:
                    item['mode'] = ('cookie_pool' if item['cookie_count'] else
                                    (item.get('throughput') or {}).get('mode', 'manual'))
                    for key in ('throughput', 'current_tasks', 'policy'):
                        item.pop(key, None)
            else:
                from webapp.tasks.datasets.catalog import instance_rows
                datasets = instance_rows(db, stamp)
                for item in result:
                    dataset = datasets.get(item['id'])
                    if dataset:
                        speed = (self.store.progress_cache.read_dataset_speed(item['id'])
                                 if dataset['transferring'] and item['online'] else None)
                        item.update(dataset, speed=speed)
        return {'items': result, 'global_limit': budget, 'role': self.role, 'instance_id': self.id}

    def control(self, identity, data):
        from webapp.tasks.datasets.transfer import transaction
        from webapp.tasks.admission import lock_selection
        with transaction(self.store) as db:
            lock_selection(db, self.store)
            row = db.execute(select(instances).where(instances.c.id == identity).with_for_update()).mappings().first()
            if not row or row['role'] not in DOWNLOAD_ROLES:
                raise ValueError('下载实例不存在。')
            values = {}
            if 'name' in data:
                if not isinstance(data['name'], str) or not data['name'].strip() or len(data['name']) > 100:
                    raise ValueError('实例名称需要 1 到 100 个字符。')
                values['name'] = data['name'].strip()
            limits = self.resource_limits(row)
            for key, bounds in RESOURCE_LIMITS.items():
                if key in data:
                    value = data[key]
                    if type(value) is not int or not bounds[0] <= value <= bounds[1]:
                        raise ValueError(f'{key} 必须在 {bounds[0]} 到 {bounds[1]} 之间。')
                    limits[key] = value
            if set(data) - ({'name', 'action'} | RESOURCE_LIMITS.keys()):
                raise ValueError('实例配置包含不支持的字段。')
            if 'action' in data:
                action = data['action']
                if action not in ('resume', 'drain', 'stop'):
                    raise ValueError('不支持的实例操作。')
                from webapp.tasks.datasets.control import control, selected_dataset
                dataset = selected_dataset(db, identity, lock=True)
                if dataset:
                    control(db, self.store, dataset, identity, {'resume': 'start', 'drain': 'pause', 'stop': 'stop'}[action])
                    if 'name' in values or limits != self.resource_limits(row):
                        db.execute(instances.update().where(instances.c.id == identity).values(**values, limits=json.dumps(limits)))
                    return
                values.update(paused=int(action != 'resume'), stop_requested=int(action == 'stop'))
                if action == 'resume':
                    from webapp.tasks.admission import require_dataset_idle
                    require_dataset_idle(db, self.store, [identity])
                    if self.store.pending_stop_cleanup(db, identity):
                        from werkzeug.exceptions import Conflict
                        raise Conflict('正在清理停止任务的临时文件，请稍后启动实例。')
                    values['error'] = ''
                elif action == 'stop':
                    self.store.request_stop_cleanup(db, identity)
            db.execute(instances.update().where(instances.c.id == identity).values(**values, limits=json.dumps(limits)))
            if data.get('action') == 'resume':
                from webapp.download_policy import execution_decision
                execution_decision(self.store, db, identity, stamp=self.clock(db))
                self.store.statistics.start_session(db, identity)
            elif data.get('action') in ('drain', 'stop'):
                self.store.statistics.stop_session(db, identity)
            self.store.statistics.settle(db, instance_id=identity)

    def resolve_target(self, identity):
        with self.store.connect() as db:
            if not identity:
                rows = db.execute(select(instances.c.id).where(instances.c.role.in_(DOWNLOAD_ROLES),
                    instances.c.heartbeat > self.clock(db) - ONLINE_SECONDS)).scalars().all()
                if len(rows) != 1:
                    raise ValueError('请先选择一个下载实例。')
                identity = rows[0]
            row = db.execute(select(instances).where(instances.c.id == identity, instances.c.role.in_(DOWNLOAD_ROLES))).mappings().first()
            if not row or row['heartbeat'] < self.clock(db) - ONLINE_SECONDS or (row['id'] != self.id and not row['url']):
                raise ValueError('实例离线或未配置管理端可访问的 VIDEO_INSTANCE_URL。')
            if row['id'] != self.id and row['host'] != socket.gethostname():
                import ipaddress
                from urllib.parse import urlsplit
                hostname = (urlsplit(row['url']).hostname or '').lower()
                try:
                    address = ipaddress.ip_address(hostname)
                    local_only = address.is_loopback or address.is_unspecified
                except ValueError:
                    local_only = hostname == 'localhost' or hostname.endswith('.localhost')
                if local_only:
                    raise ValueError(f'下载实例“{row["name"]}”登记了本机回环地址 {row["url"]}，管理端无法用它访问另一台机器。'
                                     '请在该实例的 /setup 中改为管理端可访问的 IP 或域名，再重启该实例。')
            return dict(row)
