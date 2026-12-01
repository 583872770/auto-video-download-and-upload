import json
import uuid

from flask import abort, g, jsonify, request
from sqlalchemy import select
from werkzeug.exceptions import Conflict, Forbidden

from webapp.datasets import io
from webapp import task_storage
from webapp.account_secrets import AccountSecrets
from webapp.database import (batches, dataset_instances as assignments, dataset_job_profiles as profiles, dataset_jobs as jobs,
                             dataset_objects as objects, instances)
from webapp.statistics import stamp
from webapp.datasets.transfer import MAX_FILE_CONCURRENCY, clock, transaction
from webapp.datasets.destination import storage_settings
from webapp.fleet import DOWNLOAD_ROLES, ONLINE_SECONDS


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
    return dict(storage_mode=mode, region=storage['tos_region'] if mode == 'tos' else '',
                bucket=storage[mode + '_bucket'] if mode in task_storage.CLOUD_MODES else '',
                prefix=storage[mode + '_prefix'] if mode in task_storage.CLOUD_MODES else '')


def file_concurrency(data, default=0):
    value = data.get('parallel', default)
    if type(value) is not int or not 0 <= value <= MAX_FILE_CONCURRENCY:
        raise ValueError(f'单实例文件并发必须是 0 至 {MAX_FILE_CONCURRENCY} 的整数。')
    return value


def register_datasets(app, store):
    def choices(db):
        if not store.fleet:
            return [dict(id='local', name='本机', online=True)]
        stamp = clock(db, store)
        return [dict(id=r.id, name=r.name, online=r.heartbeat > stamp - ONLINE_SECONDS)
                for r in db.execute(select(instances.c.id, instances.c.name, instances.c.heartbeat)
                                    .where(instances.c.role.in_(DOWNLOAD_ROLES)).order_by(instances.c.name))]

    def assign(db, identity, data):
        chosen = data.get('instances')
        allowed = {item['id'] for item in choices(db)}
        if (not isinstance(chosen, list) or not chosen or any(
                not isinstance(item, str) or item not in allowed for item in chosen)):
            raise ValueError('请选择至少一个已注册实例。')
        db.execute(assignments.delete().where(assignments.c.job_id == identity))
        db.execute(assignments.insert(), [dict(job_id=identity, instance_id=item) for item in dict.fromkeys(chosen)])

    def administrator():
        if (g.get('console_user') or {}).get('role', 'admin') != 'admin':
            raise Forbidden('数据集目的地、凭据和执行实例需要管理员配置。')

    @app.get('/api/jobs/datasets/instances')
    def dataset_instances():
        with store.connect() as db:
            return jsonify(items=choices(db))

    @app.post('/api/jobs/datasets/source')
    def dataset_source():
        administrator()
        data = form()
        try:
            return jsonify(io.bucket_info(io.source_id(field(data, 'source', 400, required=True)),
                                          field(data, 'hf_token', 2048)))
        except io.TransferError as error:
            return jsonify(error=str(error)), 502 if error.retry else 400

    @app.post('/api/jobs/datasets')
    def dataset_create():
        administrator()
        data = form()
        identity = uuid.uuid4().hex
        source = io.source_id(field(data, 'source', 400, required=True))
        storage = task_storage.normalize(data.get('storage'))
        secret = dict(hf_token=field(data, 'hf_token', 2048), storage=storage)
        secrets = AccountSecrets()
        customer = field(data, 'customer', 200, required=True)
        name = field(data, 'name', 100, required=True)
        with transaction(store) as db:
            # 两种来源使用同一批次序号，使任务列表按创建顺序稳定分页。
            db.execute(batches.insert().values(id=identity, seq=store.db.sequence(db, 'batch'),
                                               created_at=stamp(), name=name))
            db.execute(jobs.insert().values(**destination(storage), id=identity, source=source,
                name=name, state='draft', created_at=clock(db, store),
                parallel=file_concurrency(data),
                key_id=secrets.key_id, secrets_ciphertext=secrets.encrypt(identity, secret)))
            db.execute(profiles.insert().values(job_id=identity, customer=customer,
                storage=json.dumps(task_storage.public(storage), ensure_ascii=False)))
            assign(db, identity, data)
        return jsonify(id=identity), 201

    @app.get('/api/jobs/datasets/<identity>/objects')
    def dataset_items(identity):
        mode = request.args.get('state', 'failed')
        if mode not in ('running', 'failed', 'complete', 'queued'):
            raise ValueError('无效的对象状态。')
        after = request.args.get('after', default=0, type=int)
        fields = ('seq', 'path', 'size', 'state', 'instance_id', 'attempts', 'error')
        with store.connect() as db:
            if not db.execute(select(jobs.c.id).where(jobs.c.id == identity)).scalar():
                abort(404, description='Hugging Face 任务不存在。')
            rows = db.execute(select(*(objects.c[k] for k in fields)).where(
                objects.c.job_id == identity, objects.c.state == mode, objects.c.seq > after)
                .order_by(objects.c.seq).limit(51)).mappings().all()
        return jsonify(items=[dict(row) for row in rows[:50]], next_cursor=rows[49]['seq'] if len(rows) > 50 else None)

    @app.post('/api/jobs/datasets/<identity>/control')
    def dataset_control(identity):
        data = form()
        action = data.get('action')
        with transaction(store) as db:
            from webapp.source_admission import lock_selection, require_dataset_idle, require_video_idle
            lock_selection(db, store)
            row = db.execute(select(jobs).where(jobs.c.id == identity).with_for_update()).mappings().first()
            if not row:
                abort(404)
            if action in ('start', 'resume', 'retry') or action == 'configure' and row['state'] in ('scanning', 'transferring') and not row['paused']:
                ids = data.get('instances') if action == 'configure' else list(db.execute(select(assignments.c.instance_id)
                    .where(assignments.c.job_id == identity)).scalars())
                if not isinstance(ids, list) or not ids or any(not isinstance(node, str) for node in ids):
                    raise ValueError('请选择至少一个执行实例。')
                require_video_idle(db, store, ids)
                require_dataset_idle(db, store, ids, except_job=identity)
                if action in ('start', 'resume') and not any(
                        item['id'] in ids and item['online'] for item in choices(db)):
                    raise Conflict('任务设置中的执行实例均离线。实例上线后可启动。')
            change = {}
            if action == 'start' and row['state'] in ('draft', 'scan_failed'):
                change = dict(state='scanning', paused=0, error=None)
            elif action in ('pause', 'resume') and row['state'] in ('scanning', 'transferring'):
                change = dict(paused=int(action == 'pause'), error=None)
            elif action == 'retry' and row['state'] in ('failed', 'transferring') and row['failed']:
                # 保留所有已成功对象，恢复失败对象时与领取及结算使用同一任务锁。
                db.execute(objects.update().where(objects.c.job_id == identity, objects.c.state == 'failed')
                           .values(state='queued', attempts=0, available_at=0, error=None))
                change = dict(state='transferring', failed=0, finished_at=None)
            elif action == 'configure':
                administrator()
                assign(db, identity, data)
                change['parallel'] = file_concurrency(data, row['parallel'])
                change['name'] = field({**row, **data}, 'name', 100, required=True)
                previous_customer = db.execute(select(profiles.c.customer).where(profiles.c.job_id == identity)).scalar()
                customer = field({'customer': previous_customer or '', **data}, 'customer', 200, required=True)
                secrets = AccountSecrets()
                secret = secrets.decrypt(row)
                previous = storage_settings(row, secret)
                storage = task_storage.normalize(data.get('storage'), previous)
                # 一个清单的核验结果绑定保存方式，开工后只更新实例、并发和凭据。
                locked = {'storage_mode', 'path', 'dir', 'oss_endpoint', 'oss_bucket', 'oss_prefix',
                          'tos_region', 'tos_bucket', 'tos_prefix'}
                if row['state'] != 'draft' and any(storage[key] != previous[key] for key in locked):
                    raise Conflict('任务已经启动。请新建任务以更换保存方式或目标位置。')
                if row['state'] == 'draft':
                    source = io.source_id(field({**row, **data}, 'source', 400, required=True))
                    change.update(destination(storage), source=source)
                secret = dict(hf_token=field(data, 'hf_token', 2048) or secret.get('hf_token', ''), storage=storage)
                change.update(key_id=secrets.key_id, secrets_ciphertext=secrets.encrypt(identity, secret))
                # 客户资料、实例分配和加密配置一并提交。
                db.execute(store.db.upsert(profiles, dict(job_id=identity, customer=customer,
                    storage=json.dumps(task_storage.public(storage), ensure_ascii=False)), ['job_id']))
            else:
                raise Conflict('当前任务状态无法执行该操作。')
            if change:
                db.execute(jobs.update().where(jobs.c.id == identity).values(**change))
                if action == 'start' or (action == 'resume' and row['paused']) or (
                        action == 'retry' and row['state'] == 'failed' and not row['paused']):
                    from webapp.datasets.metrics import start_session
                    stamp = clock(db, store)
                    for instance in ids:
                        start_session(db, store, identity, instance, stamp)
        return jsonify(ok=True)

