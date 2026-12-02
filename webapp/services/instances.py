"""Cross-instance readiness and configuration operations."""
from webapp.config.settings import DEFAULTS


def update_configuration(fleet, data, *, target, rpc):
    if set(data) - set(DEFAULTS):
        raise ValueError('包含不支持在页面修改的配置项。')
    # Validation and persistence belong to the selected node, using its own config.
    rpc(fleet, target, '/api/config', method='PUT', data=data)
    return dict(message='所选实例配置已保存；后续领取的视频使用新策略，正在执行的视频保持本次配置。')


