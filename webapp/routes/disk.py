"""Disk and diagnostics routes."""
from flask import Blueprint, current_app, jsonify, request

bp = Blueprint('disk', __name__, url_prefix='/api/disk')


def local_context():
    store = current_app.extensions['task_store']
    config = current_app.extensions['settings_func']()[0]
    return store, config


@bp.get('/failed-tests')
def failed_tests():
    from webapp.tasks.video.delivery.retention import list_failed
    store, config = local_context()
    return jsonify(list_failed(store, config, request.args.get('cursor')))


@bp.post('/failed-tests/resolve')
def resolve_failed_test():
    from webapp.tasks.video.delivery.retention import resolve
    data = request.get_json() or {}
    if data.get('confirmed') is not True:
        raise ValueError('请先确认对该测试任务的处理方式。')
    store, config = local_context()
    result = resolve(store, config, data.get('task_id'), data.get('action'), data.get('version'))
    runner = current_app.extensions.get('task_runner')
    if runner and data.get('action') != 'discard':
        runner.wake()
    return jsonify(result)


@bp.get('')
def disk_status():
    """Get disk budget status."""
    from webapp.disk_budget import DiskBudget

    store = current_app.extensions['task_store']
    settings = current_app.extensions.get('settings_func')

    if settings:
        config, _ = settings()
    else:
        from webapp.config.settings import DEFAULTS
        config = DEFAULTS

    return jsonify(DiskBudget(store.directory, config).snapshot())


@bp.get('/logs')
def instance_logs():
    """Get instance runtime logs."""
    from webapp.diagnostics import read_runtime_logs

    if request.args.get('view') == 'workbench':
        from webapp.workbench_log import LOG_LINES
        store, config = local_context()
        minimum, maximum = LOG_LINES.limits
        limit = min(maximum, max(minimum, config['workbench_log_lines']))
        result = store.workbench_log.snapshot(limit, request.args.get('revision'))
        routes = {}
        activities = store.progress_cache.read_dataset_activity(store.fleet.id if store.fleet else 'local')
        for sample in activities.values():
            route = sample.get('connection') if isinstance(sample, dict) else None
            if isinstance(route, dict) and route.get('mode'):
                key = (route['mode'], route.get('node') or '')
                routes[key] = routes.get(key, 0) + 1
        result['connection'] = {
            'mode': config.get('proxy_mode', 'manual'),
            'active_files': sum(routes.values()),
            'routes': [{'mode': mode, 'node': node or None, 'files': count}
                       for (mode, node), count in sorted(routes.items())],
        }
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response

    store = current_app.extensions['task_store']
    import psutil
    since = psutil.Process().create_time() if request.args.get('scope') == 'current' else None
    return jsonify(text=read_runtime_logs(store.directory, since=since), since=since)


@bp.get('/runtime-summary')
def runtime_summary():
    import json
    from webapp.runtime_summary import read
    try:
        days = int(request.args.get('days', 1))
    except (TypeError, ValueError):
        return jsonify(error='days 必须是 1～30 的整数。'), 400
    if not 1 <= days <= 30:
        return jsonify(error='days 必须是 1～30 的整数。'), 400
    store = current_app.extensions['task_store']
    result = read(store, days)
    try:
        with (store.directory / 'log-retention.json').open(encoding='utf-8') as source:
            result['log_retention'] = json.loads(source.read(4096))
    except (OSError, ValueError):
        result['log_retention'] = None
    return jsonify(result)


@bp.post('/cleanup')
def disk_cleanup():
    """Clean up temporary files and logs."""
    from webapp.disk_budget import DiskBudget

    store = current_app.extensions['task_store']
    settings = current_app.extensions.get('settings_func')

    if settings:
        config, _ = settings()
    else:
        from webapp.config.settings import DEFAULTS
        config = DEFAULTS

    result = DiskBudget(store.directory, config).cleanup(store)
    return jsonify(
        message='已检查并清理可安全删除的临时文件和过期日志，统计与素材保留。',
        disk=result
    )
