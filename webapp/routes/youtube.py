"""Youtube HTTP endpoints."""
from io import BytesIO
from flask import g, jsonify, request, send_file
from webapp.helpers import get_body, json_result


def register_youtube_routes(context, cookies):
    app = context.app
    settings = context.settings
    settings_lock = context.settings_lock
    start_browser_login = cookies.start_browser_login
    store = context.store
    youtube_login = context.app.extensions['youtube_login']
    body = get_body

    @app.get('/api/youtube/account-login')
    def youtube_login_status():
        return jsonify(youtube_login.status())

    @app.post('/api/youtube/account-login')
    def start_youtube_login():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError('请提交 JSON 对象。')
        identity = data.get('account_id')
        if not identity:
            raise ValueError('请选择需要登录的账号。')
        actor = None
        if identity:
            from werkzeug.exceptions import Forbidden
            user = getattr(g, 'console_user', None)
            if not getattr(g, 'fleet_rpc', False) and (not user or user['role'] != 'admin'):
                raise Forbidden('仅管理员可以使用已保存账号登录。')
            actor = (data.get('actor') or 'instance_rpc') if getattr(g, 'fleet_rpc', False) else user['username']
            if not isinstance(actor, str) or len(actor) > 64:
                raise ValueError('登录操作人无效。')
        return jsonify(start_browser_login(identity, data, actor)), 202

    @app.post('/api/youtube/account-login/cancel')
    def cancel_youtube_login():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError('请提交 JSON 对象。')
        if not data.get('account_id'):
            raise ValueError('请选择需要取消的账号登录。')
        from werkzeug.exceptions import Forbidden
        user = getattr(g, 'console_user', None)
        if not getattr(g, 'fleet_rpc', False) and (not user or user['role'] != 'admin'):
            raise Forbidden('仅管理员可以取消账号登录。')
        with youtube_login.lock:
            if data.get('account_id'):
                from werkzeug.exceptions import Conflict
                status = youtube_login.status()
                if (status.get('account') or {}).get('account_id') != data['account_id'] or status.get('id') != data.get('session_id'):
                    raise Conflict('登录窗口已变化，请刷新状态；未取消其他登录。')
            return jsonify(youtube_login.cancel())

    @app.post('/api/youtube/cookies/export')
    def export_youtube_cookie():
        from webapp.cookie_profiles import CookieProfiles
        identity = body().get('id')
        with settings_lock:
            _, base = settings()
            filename, data = CookieProfiles(base, store).export(identity)
        return send_file(BytesIO(data), mimetype='text/plain', as_attachment=True,
                         download_name=filename, conditional=False, etag=False)

    @app.post('/api/youtube/cookies/check')
    def check_youtube_cookie_profile():
        return json_result(cookies.check_youtube_cookie_profile(body().get('id')))

    @app.post('/api/youtube/cookies/delete')
    def delete_youtube_cookie():
        return json_result(cookies.delete_youtube_cookie(body().get('id')))
