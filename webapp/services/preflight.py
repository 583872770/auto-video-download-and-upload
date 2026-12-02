"""DownloadPreflight operations independent of route registration."""
from flask import g, has_request_context
from webapp.youtube_auth import YouTubeAuthRequired
from webapp.environment import DownloadEnvironmentRequired


class DownloadPreflight:
    def __init__(self, context):
        self.context = context

    def job_preflight(self, config, base):
        if self.context.fleet and self.context.fleet.can_manage and not (has_request_context() and g.fleet_rpc):
            rpc = self.context.dependencies.rpc
            nodes = [node for node in self.context.fleet.list()['items'] if node['role'] == 'hybrid' and node['online'] and not node['paused']]
            warnings = []
            if not nodes:
                return ['任务已开始，等待在线且启用的下载实例。']
            for node in nodes:
                try:
                    rpc(self.context.fleet, node['id'], '/api/fleet/preflight', method='POST', data={})
                except (ValueError, YouTubeAuthRequired, DownloadEnvironmentRequired) as error:
                    self.context.fleet.quarantine(node['id'], str(error), boot_id=node['boot_id'])
                    warnings.append(f'{node["name"]} 已暂停领取：{error}')
            return warnings
        from webapp.environment import require_native_environment
        require_native_environment(config)
        if not config.get('youtube_cookie_pool'):
            raise ValueError('当前实例没有账号，请在账号管理中分配并登录账号。')
