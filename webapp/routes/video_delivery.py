"""Authenticated output listing, preview, missing-item acceptance and repair."""
import csv
import json
from io import StringIO
from pathlib import Path
from flask import Response, abort, g, jsonify, request, send_file, stream_with_context
from sqlalchemy import select
from werkzeug.exceptions import Conflict
from webapp.database import delivery_artifacts as artifacts, delivery_requirements as requirements, delivery_runs as runs, tasks
from webapp.tasks.video.delivery import artifacts as ledger
from webapp.tasks.video.delivery.contracts import packed
from webapp.tasks.video.delivery.listing import page as artifact_page
from webapp.statistics import stamp
from webapp.tasks.storage.configuration import CLOUD_MODES


def register_delivery(app, store):
    from webapp.routes.video_samples import register_samples
    register_samples(app, store)
    from webapp.tasks.video.jobs import Jobs, event
    jobs = Jobs(store)

    def body():
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise ValueError('请提交 JSON 对象。')
        return value

    def listing(job=None):
        return jsonify(**artifact_page(store, job=job, kind=request.args.get('kind', ''),
                                       language=request.args.get('language', ''),
                                       instance_id=request.args.get('instance_id', ''),
                                       query=request.args.get('q', ''), cursor=request.args.get('cursor'),
                                       limit=int(request.args.get('limit', 50))))

    @app.get('/api/delivery/artifacts')
    def delivery_files():
        if getattr(g, 'fleet_rpc', False):
            abort(403)
        return listing()

    @app.get('/api/jobs/<identity>/artifacts')
    def job_files(identity):
        with store.connect() as db:
            jobs.require(db, identity, editable=False)
        return listing(identity)

    @app.get('/api/delivery/files/<identity>')
    def delivery_content(identity):
        with store.connect() as db:
            row = db.execute(select(artifacts).where(artifacts.c.id == identity, artifacts.c.test_mode == 0)).mappings().first()
        if not row or not row['available']:
            abort(404, description='交付文件不存在或已清理。')
        local_id = store.fleet.id if store.fleet else 'local'
        if row['instance_id'] != local_id:
            if getattr(g, 'fleet_rpc', False):
                abort(403)
            from webapp.tasks.video.delivery.storage import remote_content
            return remote_content(store.fleet, row['instance_id'])
        if row['storage'] in CLOUD_MODES:
            from contextlib import ExitStack
            from webapp.network_proxy import use_proxy
            from webapp.tasks.video.delivery.storage import cloud_client
            with store.connect() as db:
                config = ledger.storage_config(db, row)
            size = row['size']
            start, stop = 0, size
            status = 200
            headers = {'Accept-Ranges': 'bytes'}
            if request.headers.get('Range'):
                from werkzeug.http import parse_range_header
                requested = parse_range_header(request.headers['Range'])
                selected = requested.range_for_length(size) if requested and requested.units == 'bytes' else None
                if not selected:
                    return Response(status=416, headers={'Content-Range': f'bytes */{size}'})
                start, stop = selected
                status = 206
                headers['Content-Range'] = f'bytes {start}-{stop - 1}/{size}'
            headers['Content-Length'] = str(stop - start)
            headers['Content-Disposition'] = ('attachment' if request.args.get('download') == '1' else 'inline') + '; filename="' + row['id'] + Path(row['path']).suffix + '"'
            from webapp.tasks.video.delivery.storage import content_type
            mime = content_type(row['path'])
            opened = ExitStack()
            try:
                if request.method == 'HEAD' or size == 0:
                    opened.close()
                    return Response(status=status, mimetype=mime, headers=headers)
                with use_proxy(app.extensions['settings_func']()[0], app.extensions['clash']):
                    client = opened.enter_context(cloud_client(config))
                if row['storage'] == 'oss':
                    obj = client.get_object(row['object_key'], byte_range=(start, stop - 1))
                elif row['storage'] == 'ks3':
                    obj = client.get_object(Bucket=config['ks3_bucket'], Key=row['object_key'],
                                            Range=f'bytes={start}-{stop - 1}')['Body']
                else:
                    obj = client.get_object(config['tos_bucket'], row['object_key'], range_start=start, range_end=stop - 1)
                    opened.callback(obj.resp.resp.close)
                if callable(getattr(obj, 'close', None)):
                    opened.callback(obj.close)
            except Exception:
                opened.close()
                abort(404, description='云端交付文件不可用。')
            def stream():
                try:
                    while True:
                        chunk = obj.read(1024 * 1024)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    opened.close()
            result = Response(stream_with_context(stream()), status=status, mimetype=mime, headers=headers)
            result.call_on_close(opened.close)
            return result
        path = Path(row['path'])
        if path.resolve() != path.absolute() or path.is_symlink() or not path.is_file():
            abort(404, description='本地交付文件已清理，请补交。')
        from webapp.tasks.video.delivery.storage import content_type
        return send_file(path, mimetype=content_type(path), as_attachment=request.args.get('download') == '1', conditional=True)

    @app.post('/api/jobs/<identity>/redeliver')
    def redeliver(identity):
        data = body();ids = data.get('ids')
        if type(data.get('use_latest', False)) is not bool:
            raise ValueError('使用最新交付要求的标记必须是布尔值。')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or any(not isinstance(i, str) for i in ids):
            raise ValueError('每次请选择 1 到 1000 条来源进行补交。')
        with store.connect() as db:
            if store.db.sqlite:
                db.exec_driver_sql('BEGIN IMMEDIATE')
            jobs.require(db, identity)
            contract = ledger.current(db, identity)
            if not contract:
                raise ValueError('任务缺少交付要求，不能补交。')
            rows = list(db.execute(select(tasks).where(tasks.c.batch_id == identity, tasks.c.id.in_(ids), tasks.c.action == 'download').with_for_update()).mappings())
            if len(rows) != len(set(ids)) or any(r['status'] in ('running', 'removed') for r in rows):
                raise Conflict('部分来源正在执行、已移除或不属于该客户任务。')
            for row in rows:
                from webapp.database import delivery_work
                work = db.execute(select(delivery_work).where(delivery_work.c.task_id == row['id'])).mappings().first()
                if work:
                    plan = json.loads(work['plan'])
                    # An explicit retry starts a fresh source budget, while
                    # keeping acquired files available for local delivery.
                    plan.pop('source_failure', None)
                    db.execute(delivery_work.update().where(delivery_work.c.task_id == row['id']).values(
                        attempts=0, source_attempts=0, plan=packed(plan)))
                if data.get('use_latest') is True:
                    if db.execute(select(delivery_work.c.task_id).where(delivery_work.c.task_id == row['id'])).first():
                        raise Conflict('该来源已有下载文件等待本地处理，请先完成处理，或移除该来源后按新要求重新添加。')
                    run = db.execute(select(runs).where(runs.c.task_id == row['id']).with_for_update()).mappings().first()
                    if run:
                        test = contract['spec']['storage']['storage_mode'] == 'test'
                        ledger.count(store, db, identity, '@' + run['status'], run['test_mode'], -1)
                        ledger.count(store, db, identity, '@pending', test, 1)
                        db.execute(runs.update().where(runs.c.task_id == row['id']).values(version=contract['version'], spec=packed(contract['spec']), status='pending', test_mode=int(test)))
                        db.execute(requirements.delete().where(requirements.c.task_id == row['id']))
                    else:
                        ledger.pin(store, db, row['id'], identity)
                if row['status'] != 'queued':
                    store._transition(db, row, 'queued')
                db.execute(tasks.update().where(tasks.c.id == row['id']).values(status='queued', worker_id=None,
                    lease_until=None, attempts=0, available_at=0, error=None, result=None, finished_at=None))
                from webapp.notifications import retry_task
                retry_task(store, db, row)
            event(store, db, identity, f'补交 {len(rows)} 条来源，仅获取缺失产物；要求版本' + ('使用最新。' if data.get('use_latest') is True else '沿用原要求。'))
        return jsonify(queued=len(rows)), 202

    @app.post('/api/jobs/<identity>/requirements/<task_id>/<key>/waive')
    def waive(identity, task_id, key):
        reason = body().get('reason', '')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            raise ValueError('请填写 1 到 1000 字的确认原因。')
        with store.connect() as db:
            if store.db.sqlite:
                db.exec_driver_sql('BEGIN IMMEDIATE')
            jobs.require(db, identity)
            task = db.execute(select(tasks).where(tasks.c.id == task_id, tasks.c.batch_id == identity).with_for_update()).mappings().first()
            if not task or task['status'] == 'running':
                raise Conflict('来源不存在或正在执行，请停止后再确认。')
            row = db.execute(select(requirements).where(requirements.c.task_id == task_id, requirements.c.key == key).with_for_update()).mappings().first()
            if not row or row['status'] != 'missing':
                raise Conflict('该产物当前不是已确认的来源缺失项。')
            db.execute(requirements.update().where(requirements.c.task_id == task_id, requirements.c.key == key).values(
                status='waived', waived_by=(g.console_user or {}).get('username', 'local'), waived_reason=reason.strip(), updated_at=stamp()))
            status = ledger.refresh(store, db, task_id)
            event(store, db, identity, f'接受来源 {task["video_id"]} 缺少 {row["kind"]} {row["language"]}；原因：{reason.strip()}')
        return jsonify(status=status)

    @app.get('/api/jobs/<identity>/artifacts/export')
    def export_artifacts(identity):
        with store.connect() as db:
            jobs.require(db, identity, editable=False)
        from webapp.routes.video_exports import csv_cell
        @stream_with_context
        def generate():
            yield '\ufeff'
            buffer = StringIO();writer = csv.writer(buffer)
            def line(values):
                buffer.seek(0);buffer.truncate();writer.writerow([csv_cell(v) for v in values]);return buffer.getvalue()
            yield line(['来源ID', '标题', '类型', '语言', '字节', '位置', '完成时间'])
            cursor = 0
            while True:
                with store.connect() as db:
                    rows = list(db.execute(select(artifacts).where(artifacts.c.job_id == identity,
                        artifacts.c.test_mode == 0, artifacts.c.available == 1, artifacts.c.seq > cursor).order_by(artifacts.c.seq).limit(500)).mappings())
                for row in rows:
                    yield line([row['video_id'], row['title'], row['kind'], row['language'], row['size'], row['storage'], row['created_at']])
                    cursor = row['seq']
                if len(rows) < 500:
                    break
        return Response(generate(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="delivery-' + identity + '.csv"'})
