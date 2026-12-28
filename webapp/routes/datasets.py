import json
import hashlib
import re
import uuid
from urllib.parse import urlencode

from flask import Response, abort, g, jsonify, request
from sqlalchemy import select
from werkzeug.exceptions import Conflict, Forbidden

from webapp.tasks.datasets import link_imports
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.activity import failure_rows, file_history, file_page, file_records
from webapp.tasks.datasets.sources import DATASET_SOURCES, dataset_source as source_adapter
from webapp.tasks.storage import configuration as task_storage
from webapp.account_secrets import AccountSecrets
from webapp.database import (dataset_job_profiles as profiles, dataset_jobs as jobs,
                             dataset_objects as objects, instances, link_failures)
from webapp.tasks.datasets.transfer import clock, transaction
from webapp.tasks.datasets.destinations import storage_settings
from webapp.tasks.datasets.destinations.local import relative_parts
from webapp.tasks.datasets.destinations.placeholders import checked_path
from webapp.tasks.datasets.saved_files import entry_action, file_kind, list_directory, saved_root
from webapp.tasks.datasets.sources.nemo_http import METADATA_FILE
from webapp.fleet import DOWNLOAD_ROLES, ONLINE_SECONDS
from webapp.network_proxy import use_proxy


def form():
    value = request.get_json(silent=True)
    if not isinstance(value, dict):
        raise ValueError('请填写数据集交付参数。')
    return value


def field(data, name, limit, *, required=False):
    value = data.get(name, '')
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError('输入内容过长或包含无效字符。')
    value = value.strip()
    if required and not value:
        raise ValueError('请填写必填项。')
    return value


def destination(storage):
    mode = storage['storage_mode']
    return dict(storage_mode=mode, region=storage.get(mode + '_region', ''),
                bucket=storage.get(mode + '_bucket', ''), prefix=storage.get(mode + '_prefix', ''))


def validate_task_settings(data):
    concurrency_keys = {source.concurrency_key for source in DATASET_SOURCES.values()}
    if {'instance_id', 'instances', 'parallel', *concurrency_keys} & data.keys():
        raise ValueError('请在下载工作台或下载实例选择任务，并在实例设置中配置文件并发。')


def register_datasets(app, store, configuration):
    def choices(db):
        if not store.fleet:
            return [dict(id='local', name='本机', online=True)]
        stamp = clock(db, store)
        return [dict(id=r.id, name=r.name, online=r.heartbeat > stamp - ONLINE_SECONDS)
                for r in db.execute(select(instances.c.id, instances.c.name, instances.c.heartbeat)
                                    .where(instances.c.role.in_(DOWNLOAD_ROLES)).order_by(instances.c.name))]

    def administrator(message='数据集目的地和凭据需要管理员配置。'):
        if (g.get('console_user') or {}).get('role', 'admin') != 'admin':
            raise Forbidden(message)

    @app.get('/api/jobs/datasets/instances')
    def dataset_instances():
        with store.connect() as db:
            return jsonify(items=choices(db))

    def uploader():
        return (g.get('console_user') or {}).get('username', '')

    @app.get('/api/jobs/datasets/link-imports')
    def list_links():
        administrator()
        return jsonify(items=link_imports.progress(store, uploader()))

    @app.post('/api/jobs/datasets/link-imports/<token>/retry')
    def retry_links(token):
        administrator()
        link_imports.control(store, uploader(), token, retry=True)
        return jsonify(ok=True)

    @app.route('/api/jobs/datasets/link-imports/<token>', methods=['POST', 'DELETE'])
    def import_links(token):
        administrator()
        if not re.fullmatch('[a-f0-9]{32}', token):
            abort(404)
        if request.method == 'DELETE':
            link_imports.control(store, uploader(), token)
            return jsonify(ok=True)
        request.max_content_length = link_imports.MAX_COMPRESSED_BYTES
        return jsonify(link_imports.append(store, uploader(), token, request.args.get('offset', type=int),
                                           request.get_data(cache=False), request.mimetype == 'application/gzip'))

    @app.post('/api/jobs/datasets/source')
    def dataset_source():
        administrator()
        data = form()
        if data.get('source_type') == 'links':
            raise ValueError('请通过 TXT 分块上传导入清单。')
        try:
            adapter = source_adapter(data.get('source_type', 'huggingface'))
            with use_proxy(configuration()[0], app.extensions['clash']):
                return jsonify(adapter.preview(lambda *args, **kwargs: field(data, *args, **kwargs)))
        except TransferError as error:
            return jsonify(error=str(error)), 502 if error.retry else 400

    @app.post('/api/jobs/datasets')
    @app.post('/api/jobs/datasets/link-imports')
    def dataset_create():
        administrator()
        request.max_content_length = 256 * 1024
        data = form()
        validate_task_settings(data)
        source_kind = data.get('source_type', 'huggingface')
        identity = uuid.uuid4().hex
        adapter = source_adapter(source_kind)

        def read(*args, **kwargs):
            return field(data, *args, **kwargs)

        source = adapter.source_id(read)
        storage = adapter.normalize_storage(data.get('storage'))
        secret = {**adapter.credentials(read, {}), 'storage': storage}
        secrets = AccountSecrets()
        customer = field(data, 'customer', 200, required=True)
        name = field(data, 'name', 100, required=True)
        if (source_kind == 'links') != request.path.endswith('/link-imports'):
            raise ValueError('请通过链接下载表单上传 TXT 文件。')
        settings = dict(job=dict(**destination(storage), source=source, source_type=source_kind,
            name=name, key_id=secrets.key_id, secrets_ciphertext=secrets.encrypt(identity, secret)),
            profile=dict(customer=customer, storage=json.dumps(task_storage.public(storage), ensure_ascii=False)))
        with transaction(store) as db:
            if source_kind == 'links':
                return jsonify(link_imports.begin(db, store, uploader(), identity, data.get('size'), settings)), 202
            link_imports.create_job(db, store, identity, settings)
        return jsonify(id=identity), 201

    @app.get('/api/jobs/datasets/<identity>/scan')
    def dataset_scan(identity):
        from webapp.tasks.datasets.nemo_scan import report
        with store.db.engine.connect() as db:
            if store.db.mysql:
                db.execution_options(isolation_level='REPEATABLE READ')
            return jsonify(report(db, identity, request.args))

    @app.get('/api/jobs/datasets/<identity>/objects')
    def dataset_items(identity):
        mode = request.args.get('state', 'failed')
        if mode not in ('running', 'failed', 'complete', 'queued'):
            raise ValueError('无效的对象状态。')
        page = max(1, request.args.get('page', default=1, type=int))
        with store.db.engine.connect() as db:
            # 运行中的文件会跨状态移动，计数和本页内容需使用同一个数据库快照。
            if store.db.mysql:
                db.execution_options(isolation_level='REPEATABLE READ')
            else:
                db.exec_driver_sql('BEGIN')
            if not db.execute(select(jobs.c.id).where(jobs.c.id == identity, jobs.c.state != 'deleted')).scalar():
                abort(404, description='数据集任务不存在。')
            now = clock(db, store) if mode == 'running' else 0
            before = request.args.get('before', type=int)
            if before is not None and not 0 < before <= 2**63 - 1:
                raise ValueError('无效的文件编号。')
            result = file_page(db, store, identity, mode, page, now, before=before)
        return jsonify(result)

    @app.get('/api/jobs/datasets/<identity>/objects/export')
    def export_link_failures(identity):
        administrator('失败链接导出仅管理员可用。')
        with store.connect() as db:
            job = db.execute(select(jobs.c.cursor).where(jobs.c.id == identity,
                jobs.c.state != 'deleted', jobs.c.source_type == 'links')).first()
        if not job:
            abort(404)
        generation = link_imports.failure_generation(job.cursor)

        def lines():
            after = 0
            f = link_failures.c
            while True:
                # 每批释放快照再向浏览器发送，慢客户端下载不会占满连接池。
                with store.db.engine.connect() as db:
                    if store.db.mysql:
                        db.execution_options(isolation_level='REPEATABLE READ')
                    else:
                        db.exec_driver_sql('BEGIN')
                    visible = select(jobs.c.id).where(jobs.c.id == identity, jobs.c.state != 'deleted').exists()
                    seqs = db.execute(select(f.object_seq).where(visible, f.job_id == identity,
                        f.generation == generation, f.object_seq > after)
                        .order_by(f.object_seq).limit(2000)).scalars().all()
                    if not seqs:
                        return
                    items = link_imports.manifest_records(db, identity, seqs, max_chunks=3)
                for after, item in items.items():
                    yield item['url'] + '\n'

        return Response(lines(), content_type='text/plain; charset=utf-8', headers={
            'Content-Disposition': f'attachment; filename="{identity}-failed-links.txt"',
            'Cache-Control': 'no-store'})

    @app.get('/api/jobs/datasets/<identity>/objects/<int:seq>/log')
    def dataset_file_log(identity, seq):
        if not 0 < seq <= 2**63 - 1:
            abort(404, description='文件不存在。')
        with store.db.engine.connect() as db:
            if store.db.mysql:
                db.execution_options(isolation_level='REPEATABLE READ')
            else:
                db.exec_driver_sql('BEGIN')
            job = db.execute(select(jobs.c.source_type, jobs.c.cursor).where(
                jobs.c.id == identity, jobs.c.state != 'deleted')).first()
            if not job:
                abort(404, description='文件不存在。')
            row = db.execute(file_records(include_logs=True).where(
                objects.c.job_id == identity, objects.c.seq == seq)).mappings().first()
            if not row and job.source_type == 'links':
                failures = db.execute(select(link_failures).where(link_failures.c.job_id == identity,
                    link_failures.c.generation == link_imports.failure_generation(job.cursor),
                    link_failures.c.object_seq == seq)).all()
                row = next(failure_rows(db, identity, failures), None)
            if not row:
                abort(404, description='文件不存在。')
            now = clock(db, store) if row['state'] == 'running' else 0
        return jsonify(next(file_history(store, [row], now, include_logs=True)))

    @app.get('/api/jobs/datasets/<identity>/objects/<int:seq>/url')
    def dataset_file_url(identity, seq):
        if not 0 < seq <= 2**63 - 1:
            abort(404, description='文件不存在。')
        with store.db.engine.connect() as db:
            job = db.execute(select(jobs.c.cursor, jobs.c.source_type).where(
                jobs.c.id == identity, jobs.c.state != 'deleted',
                jobs.c.source_type.in_(('links', 'nemo')))).first()
            if not job:
                abort(404, description='文件不存在。')
            if job.source_type == 'nemo':
                metadata = db.execute(select(objects.c.source_meta).where(
                    objects.c.job_id == identity, objects.c.seq == seq)).scalar()
                url = json.loads(metadata).get('source_url') if metadata is not None else None
                if not isinstance(url, str) or not url:
                    abort(404, description='文件 URL 不存在。')
            else:
                url = db.execute(select(objects.c.url).where(
                    objects.c.job_id == identity, objects.c.seq == seq)).scalar()
            if job.source_type == 'links' and url is None:
                failure = db.execute(select(link_failures.c.object_seq).where(
                    link_failures.c.job_id == identity,
                    link_failures.c.generation == link_imports.failure_generation(job.cursor),
                    link_failures.c.object_seq == seq)).scalar()
                if failure is None:
                    abort(404, description='文件不存在。')
                url = link_imports.manifest_records(db, identity, [seq], max_chunks=1)[seq]['url']
        response = jsonify(url=url)
        # 完整直链可能带短期签名，仅在用户点击复制时读取，且禁止浏览器和代理缓存。
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.route('/api/jobs/datasets/<identity>/saved-files', methods=['GET', 'DELETE'])
    def dataset_saved_files(identity):
        if not re.fullmatch(r'[a-f0-9]{32}', identity):
            abort(404)
        deleting = request.method == 'DELETE'
        if deleting:
            administrator('仅管理员可以删除任务文件。')
        directory = request.args.get('directory', '')
        after = request.args.get('after', '')
        search = field(request.args, 'search', 255)
        if len(after) > 4096 or after and not after.startswith(('0:', '1:')):
            raise ValueError('目录分页参数无效。')
        if directory:
            relative_parts(directory)
        body = form() if deleting else None
        if deleting:
            relative_parts(body.get('path'))

        # 目录在执行实例的磁盘中，代理前先检查用户权限。实例凭据只可访问本地资源。
        if store.fleet and not g.fleet_rpc:
            from webapp.fleet_routes import rpc, selected_id

            instance = selected_id()
            if instance != store.fleet.id:
                query = urlencode(dict(directory=directory, after=after, search=search))
                return jsonify(rpc(store.fleet, instance, request.path + '?' + query,
                                   method='DELETE' if deleting else 'GET', data=body))

        with (transaction(store) if deleting else store.connect()) as db:
            candidates = select(jobs.c.id, jobs.c.source_type, jobs.c.storage_mode, jobs.c.scan_until,
                                profiles.c.storage).join(profiles, profiles.c.job_id == jobs.c.id).where(
                jobs.c.state != 'deleted')
            statement = candidates.where(jobs.c.id == identity)
            job = db.execute(statement.with_for_update() if deleting else statement).mappings().first()
            if not job:
                abort(404, description='任务不存在。')
            if job['storage_mode'] not in ('local', 'test'):
                raise Conflict('此任务的文件保存在云端，请在对象存储中管理。')
            base = configuration()[1]
            root = saved_root(job, json.loads(job['storage']), base)
            shared = False
            if job['source_type'] == 'nemo' and job['storage_mode'] == 'local':
                # 方案二目录可以由多个任务共用，共用时只浏览，保护其他任务的交付件。
                others = candidates.where(jobs.c.id != identity, jobs.c.source_type == 'nemo',
                                          jobs.c.storage_mode == 'local')
                shared = any(saved_root(other, json.loads(other['storage']), base) == root
                             for other in db.execute(others).mappings())
            try:
                if not deleting:
                    return jsonify(root=str(root), shared=shared, **list_directory(root, directory, after, search))
                if shared:
                    raise Conflict('多个任务使用此目录，当前只能浏览。')
                path = body['path']
                target = checked_path(root, path)
                kind = file_kind(target.lstat())
                if kind != 'file' or not entry_action(target.name, kind):
                    raise Conflict('此路径不是可删除的普通文件。')
                # 文件领取和结算也先锁任务行，避免删除尚在写入或待结算的文件。
                now = clock(db, store)
                if job['source_type'] == 'nemo' and path == METADATA_FILE and job['scan_until'] > now:
                    raise Conflict('交付清单正在生成，请稍后删除。')
                busy = db.execute(select(objects.c.seq).where(objects.c.job_id == identity,
                    objects.c.path_hash == hashlib.sha256(path.encode()).hexdigest(), objects.c.state == 'running',
                    objects.c.lease_until > now)).scalar()
                if busy is not None:
                    raise Conflict('文件仍在处理，请等处理完成后删除。')
                target.unlink()
            except (FileNotFoundError, NotADirectoryError):
                abort(404, description='文件或目录已不存在，请刷新。')
        return jsonify(ok=True)

    @app.post('/api/jobs/datasets/<identity>/control')
    def dataset_control(identity):
        data = form()
        action = data.get('action')
        with transaction(store) as db:
            from webapp.tasks.admission import lock_selection
            lock_selection(db, store)
            row = db.execute(select(jobs).where(jobs.c.id == identity).with_for_update()).mappings().first()
            if not row or row['state'] == 'deleted':
                abort(404)
            if action == 'delete':
                from webapp.tasks.datasets.control import delete_job
                administrator('仅管理员可以删除数据集任务。')
                finished = delete_job(db, store, row, data.get('confirmation'))
                return jsonify(ok=True, cleanup_pending=not finished), 200 if finished else 202
            elif action == 'review':
                from webapp.tasks.datasets.nemo_scan import review
                administrator('仅管理员可以发起组学数据全量复核。')
                review(db, row, clock(db, store))
            elif action == 'retry_file':
                from webapp.tasks.datasets.control import retry_file
                retry_file(db, row, data.get('seq'))
            elif action == 'configure':
                administrator()
                validate_task_settings(data)
                if 'import_token' in data or 'links_text' in data:
                    raise ValueError('已导入的链接清单不能替换，请新建任务。')
                change = dict(name=field({**row, **data}, 'name', 100, required=True))
                previous_customer = db.execute(select(profiles.c.customer).where(profiles.c.job_id == identity)).scalar()
                customer = field({'customer': previous_customer or '', **data}, 'customer', 200, required=True)
                secrets = AccountSecrets()
                secret = secrets.decrypt(row)
                previous = storage_settings(row, secret)
                adapter = source_adapter(row['source_type'])
                storage = adapter.normalize_storage(data.get('storage'), previous)
                # 一个清单的核验结果绑定保存位置，开工后只能更新任务信息和凭据。
                locked = {'storage_mode', 'path', 'dir'}
                locked.update(key for key in task_storage.FIELDS
                              if key.endswith(('_endpoint', '_region', '_bucket', '_prefix')))
                if adapter.fixed_cloud_directory:
                    locked.difference_update(mode + '_prefix' for mode in adapter.cloud_modes)
                if row['state'] != 'draft' and any(storage[key] != previous.get(key, '') for key in locked):
                    raise Conflict('任务已经启动。请新建任务以更换保存方式或目标位置。')
                if row['state'] == 'draft':
                    source = adapter.source_id(lambda *args, **kwargs: field({**row, **data}, *args, **kwargs))
                    change.update(destination(storage), source=source)
                secret = {**adapter.credentials(lambda *args, **kwargs: field(data, *args, **kwargs), secret),
                          'storage': storage}
                change.update(key_id=secrets.key_id, secrets_ciphertext=secrets.encrypt(identity, secret))
                db.execute(store.db.upsert(profiles, dict(job_id=identity, customer=customer,
                    storage=json.dumps(task_storage.public(storage), ensure_ascii=False)), ['job_id']))
                db.execute(jobs.update().where(jobs.c.id == identity).values(**change))
            else:
                raise ValueError('不支持的数据集任务操作。')
        return jsonify(ok=True)

