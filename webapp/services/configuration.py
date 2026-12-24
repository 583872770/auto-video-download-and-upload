"""ConfigurationService operations independent of route registration."""
from flask import g, has_request_context
from webapp.config.settings import DEFAULTS, validate_settings
from webapp.tasks.datasets.sources import dataset_source


class ConfigurationService:
    def __init__(self, context, cookies):
        self.context = context
        self.cookies = cookies

    def read_config(self):
        if self.context.fleet and self.context.fleet.can_manage and not (has_request_context() and g.fleet_rpc):
            selected_id, rpc = self.context.dependencies.selected_id, self.context.dependencies.rpc
            if selected_id() != self.context.fleet.id:
                # Paths and the complete configuration belong to the selected
                # node. Resolving a peer's relative paths against this entry
                # node's base silently describes a different directory.
                return dict(rpc(self.context.fleet, selected_id(), '/api/config'))
        config, _ = self.context.settings()
        from webapp.tasks.storage.configuration import FIELDS
        editable = {key: config.get(key, default) for key, default in DEFAULTS.items() if key not in FIELDS}
        from webapp.db_pool_calculator import connection_budget
        return dict(config=editable, database_budget=connection_budget(config),
                       config_path=str(self.context.config_path), media_directory='由任务中心的文件保存配置决定',
                       instance_id=self.context.fleet.id if self.context.fleet else None)

    def dataset_capacity(self, source_type):
        source = dataset_source(source_type)
        fleet = self.context.fleet
        if fleet and fleet.can_manage and not (has_request_context() and g.fleet_rpc):
            target = self.context.dependencies.selected_id()
            if target != fleet.id:
                return self.context.dependencies.rpc(fleet, target, f'/api/config/dataset-capacity?source_type={source_type}')
        from sqlalchemy import func, select
        from webapp.database import dataset_jobs as jobs, dataset_objects as objects
        from webapp.tasks.datasets.transfer import clock
        from webapp.tasks.datasets.capacity import automatic_workers, file_capacity_limits, initial_capacity
        from webapp.tasks.admission import DATASET_ACTIVE_STATES
        from webapp.throughput import resource_limits
        store = self.context.store
        with store.connect() as db:
            inflight = db.execute(select(func.count()).select_from(objects.join(jobs, objects.c.job_id == jobs.c.id)).where(
                jobs.c.source_type == source_type, jobs.c.state.in_(DATASET_ACTIVE_STATES),
                objects.c.instance_id == (fleet.id if fleet else 'local'), objects.c.state == 'running',
                objects.c.lease_until > clock(db, store))).scalar_one()
        config, _ = self.context.settings()
        if source_type == 'links':
            configured = config[source.concurrency_key]
            controller = store.link_capacity
            current = controller.current(configured) if controller else None
            if current is None:
                resources = resource_limits()
                value = initial_capacity(resources, configured or automatic_workers(resources))
            else:
                value = current
            return dict(configured_limit=configured, effective_limit=value.limit, inflight=inflight,
                        live=current is not None, limit_reason=value.reason, memory_limited=value.reason == 'memory')
        effective, requested = file_capacity_limits(resource_limits(), config, source_type)
        downloads_enabled = source_type != 'nemo' or config['nemo_download_enabled']
        return dict(configured_limit=config[source.concurrency_key],
                    effective_limit=effective if downloads_enabled else 0, inflight=inflight,
                    memory_limited=downloads_enabled and effective < requested)

    def update_config(self, data):
        if self.context.fleet and self.context.fleet.can_manage and not (has_request_context() and g.fleet_rpc):
            from webapp.services.instances import update_configuration
            selected_id = self.context.dependencies.selected_id
            if selected_id() != self.context.fleet.id:
                return update_configuration(self.context.fleet, data, target=selected_id(),
                                            rpc=self.context.dependencies.rpc)
        from webapp.tasks.storage.configuration import FIELDS
        if set(data) & FIELDS:
            raise ValueError('文件保存配置归属客户任务，请在任务中心修改。')
        if any(key not in DEFAULTS for key in data):
            raise ValueError('包含不支持在页面修改的配置项。')
        with self.context.media_lock, self.context.settings_lock:
            config, _ = self.context.settings()
            config = {key: value for key, value in config.items() if key not in FIELDS}
            if any(key in data for key in ('proxy', 'proxy_mode', 'youtube_source_address')):
                self.cookies.require_login_idle()
            if any(key in data and data[key] != config.get(key, DEFAULTS[key]) for key in ('proxy', 'proxy_mode', 'youtube_source_address')):
                if self.context.store.download_connection_busy():
                    return dict(error='请先暂停当前实例领取并等待在途任务结束，再修改连接。'), 409
            config.update(data)
            validate_settings(config)
            from webapp.db_pool_calculator import connection_budget
            connection_budget(config)  # Reject impossible reservations before any persistence.
            if 'youtube_cookie_pool' in data:
                from webapp.cookie_profiles import CookieProfiles
                profiles = CookieProfiles(self.context.config_path.parent, self.context.store)
                for identity in config.get('youtube_cookie_pool', []):
                    profiles.require(identity)
            if self.context.fleet and self.context.fleet.can_download:
                from webapp.fleet import RESOURCE_LIMITS
                limits = {key: config[key] for key in RESOURCE_LIMITS if key in data}
                if limits:
                    self.context.fleet.control(self.context.fleet.id, limits)
            self.context.dependencies.save_settings(self.context.config_path, config)
            self.context.sync_runtime(config, self.context.config_path.parent)
            if any(key in data for key in ('proxy', 'proxy_mode', 'youtube_source_address')):
                self.context.youtube_auth.invalidate()
        message = ('配置已保存；下载与资源策略从后续领取的视频生效，无需暂停或重启。'
                   '配置仅作用于当前实例，正在执行的视频保持本次配置。')
        if any(key in data for key in ('proxy', 'proxy_mode', 'youtube_source_address')):
            message = '实例连接已保存，后续领取的任务自动使用当前配置。'
        if 'download_auto_reduce' in data:
            message += '自动降低下载进程上限将在下一次资源采样生效，通常不超过 5 秒。'
        if 'nemo_download_enabled' in data:
            message = ('已保存，组学数据将在扫描目录的同时领取文件。' if config['nemo_download_enabled'] else
                       '已保存，组学数据仅扫描目录，在途文件继续处理。')
        return dict(message=message)
