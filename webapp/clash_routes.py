"""Same-origin APIs; subscription credentials never go back to the browser."""
from flask import abort, jsonify, request

from webapp.clash import ClashError
from webapp.config.settings import save_settings


def register_clash(app, manager, store, media_lock, settings_lock, settings, config_path, sync_runtime):
    @app.errorhandler(ClashError)
    def clash_error(error):
        return jsonify(error=str(error)), 502

    def rotation_locked():
        return store.download_connection_busy()

    def idle(*, rotation=False, subscription=False):
        login = app.extensions.get('youtube_login')
        if login and login.status()['active']:
            abort(409, description='请先完成或取消 YouTube 登录，再修改代理或节点。')
        locked = rotation_locked()
        if locked:
            if subscription:
                abort(409, description='请先停止全部下载并等待当前任务结束，再更新订阅。')
            if rotation:
                abort(409, description='请先停止全部下载并等待当前任务结束，再修改轮换配置。')
            abort(409, description='请先停止全部下载并等待当前任务结束，再切换节点或停止代理。')

    def change_locks():
        login = app.extensions.get('youtube_login')
        login_active = bool(login and login.status()['active'])
        paused_changes_locked = rotation_locked() or login_active
        connection_reason = ('请先完成或取消 YouTube 登录，再修改实例连接。' if login_active else
                             '请先暂停当前实例领取并等待在途任务结束，再修改实例连接。' if paused_changes_locked else '')
        return {'locked': paused_changes_locked,
                'connection_edit_locked': paused_changes_locked,
                'connection_lock_reason': connection_reason,
                'subscription_locked': paused_changes_locked,
                'subscription_lock_reason': '请先完成或取消 YouTube 登录，再更新订阅。' if login_active else
                                            '请先停止全部下载并等待当前任务结束，再更新订阅。' if paused_changes_locked else '',
                'rotation_locked': paused_changes_locked,
                'rotation_lock_reason': '请先完成或取消 YouTube 登录，再修改轮换配置。' if login_active else
                                        '请先暂停当前实例领取并等待在途任务结束，再修改轮换配置。' if paused_changes_locked else ''}

    def status():
        config, _ = settings()
        return {**manager.status(), **change_locks(), 'mode': config.get('proxy_mode', 'manual')}

    @app.get('/api/clash')
    def get_clash():
        return jsonify(status())

    @app.post('/api/clash/subscription')
    def subscription():
        request.max_content_length = 16384
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('请提交订阅配置。')
        action = data.get('action', 'import')
        if action not in ('import', 'save', 'switch', 'delete'):
            raise ValueError('不支持的订阅操作。')
        with media_lock:
            idle(subscription=True)
            if action == 'delete':
                manager.delete_subscription(data.get('id'))
                return jsonify(message='订阅已删除。', **status())
            if action == 'switch':
                count = manager.switch_subscription(data.get('id'))
                identity = data['id']
            else:
                count = manager.import_subscription(data.get('url', ''), identity=data.get('id'),
                                                    name=data.get('name'), activate=action == 'import')
                identity = data.get('id')
                if not identity:
                    url = data.get('url', '').strip()
                    identity = (next(item['id'] for item in manager.config['subscriptions'] if item['url'] == url)
                                if url else manager.config['active_subscription_id'])
            active = identity == manager.config.get('active_subscription_id')
            if active:
                with settings_lock:
                    config, base = settings()
                    config['proxy_mode'] = 'clash'
                    save_settings(config_path, config)
                    sync_runtime(config, base)
        message = (f'订阅已切换，共 {count} 个节点，下载已启用 Clash 代理。' if action == 'switch' else
                   f'订阅已保存，共 {count} 个节点。' + ('当前正在使用此订阅。' if active else '当前订阅保持不变，可手动切换。'))
        return jsonify(message=message, saved_subscription_id=identity, **status())

    @app.post('/api/clash/start')
    def start():
        with media_lock:
            idle()
            manager.start()
        return jsonify(status())

    @app.post('/api/clash/stop')
    def stop():
        with media_lock:
            idle()
            manager.stop()
        return jsonify(status())

    @app.post('/api/clash/select')
    def select():
        data = request.get_json(silent=True) or {}
        name = data.get('name') if isinstance(data, dict) else None
        if not isinstance(name, str):
            raise ValueError('请选择节点。')
        with media_lock:
            idle()
            manager.select(name)
        return jsonify(status())

    @app.get('/api/clash/rotation')
    def get_rotation():
        config, _ = settings()
        mode = config.get('proxy_mode', 'manual')
        with manager.guard():
            manager.reload()
            rotation = manager.rotation()
        locks = change_locks()
        workers = []
        # 仅在展开进度时查询各下载进程的计数。读取规则无需探测内核或加载订阅节点。
        if request.args.get('progress') == '1' and mode == 'clash' and rotation['enabled'] and rotation['nodes']:
            from webapp.throughput import runtime_limits
            worker_count = runtime_limits(config, store.directory)['workers']
            for slot in range(worker_count):
                count = store.rotation_completed(rotation['id'] + (f':{slot}' if slot else ''),
                                                 rotation['count_failures'])
                index = (rotation['start_index'] + count // rotation['every']) % len(rotation['nodes'])
                workers.append({'slot': slot, 'completed': count, 'next_node': rotation['nodes'][index]})
        return jsonify(mode=mode, enabled=rotation['enabled'], every=rotation['every'],
                       count_failures=rotation['count_failures'], workers=workers,
                       locked=locks['rotation_locked'], lock_reason=locks['rotation_lock_reason'])

    @app.post('/api/clash/rotation')
    def rotation():
        request.max_content_length = 512 * 1024
        data = request.get_json(silent=True)
        with media_lock:
            idle(rotation=True)
            manager.configure_rotation(data)
        return jsonify(message='自动轮换配置已保存。', **status())

    @app.post('/api/clash/delay')
    def delay():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or (data.get('name') is not None and not isinstance(data['name'], str)):
            raise ValueError('测速参数不正确。')
        manager.test_delays(data.get('name'))
        return jsonify(status()), 202
