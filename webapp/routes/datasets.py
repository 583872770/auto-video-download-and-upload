import json
import uuid

from flask import abort, g, jsonify, request
from sqlalchemy import select
from werkzeug.exceptions import Conflict, Forbidden

from webapp.datasets import io
from webapp.datasets import nemo
from webapp import task_storage
from webapp.account_secrets import AccountSecrets
from webapp.database import (batches, dataset_job_profiles as profiles, dataset_jobs as jobs,
                             dataset_objects as objects, instances)
from webapp.statistics import stamp
from webapp.datasets.transfer import clock, transaction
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
    return dict(storage_mode=mode, region=storage[mode + '_region'] if mode in ('tos', 'ks3') else '',
                bucket=storage[mode + '_bucket'] if mode in task_storage.CLOUD_MODES else '',
                prefix=storage[mode + '_prefix'] if mode in task_storage.CLOUD_MODES else '')


def validate_task_settings(data):
    if {'instance_id', 'instances', 'parallel', 'dataset_file_concurrency'} & data.keys():
        raise ValueError('请在下载工作台或下载实例选择任务，并在实例设置中配置文件并发。')


def validate_nemo_storage(source_kind, storage):
    if source_kind == 'nemo' and storage['storage_mode'] != 'ks3':
        raise ValueError('组学数据（NeMO）任务必须交付到金山云 KS3。')


def register_datasets(app, store):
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

    @app.post('/api/jobs/datasets/source')
    def dataset_source():
        administrator()
        data = form()
        try:
            if data.get('source_type', 'huggingface') == 'nemo':
                nemo.source_type(field(data, 'nemo_source_type', 32, required=True))
                return jsonify(files=None, bytes=None)
            return jsonify(io.bucket_info(io.source_id(field(data, 'source', 400, required=True)),
                                          field(data, 'hf_token', 2048)))
        except io.TransferError as error:
            return jsonify(error=str(error)), 502 if error.retry else 400

    @app.post('/api/jobs/datasets')
    def dataset_create():
        administrator()
        data = form()
        validate_task_settings(data)
        identity = uuid.uuid4().hex
        source_kind = data.get('source_type', 'huggingface')
        if source_kind not in ('huggingface', 'nemo'):
            raise ValueError('不支持的任务类型。')
        source = (io.source_id(field(data, 'source', 400, required=True)) if source_kind == 'huggingface'
                  else nemo.source_type(field(data, 'nemo_source_type', 32, required=True)))
        storage = task_storage.normalize(data.get('storage'))
        validate_nemo_storage(source_kind, storage)
        secret = dict(hf_token=field(data, 'hf_token', 2048), storage=storage)
        secrets = AccountSecrets()
        customer = field(data, 'customer', 200, required=True)
        name = field(data, 'name', 100, required=True)
        with transaction(store) as db:
            # 两种来源使用同一批次序号，使任务列表按创建顺序稳定分页。
            db.execute(batches.insert().values(id=identity, seq=store.db.sequence(db, 'batch'),
                                               created_at=stamp(), name=name))
            db.execute(jobs.insert().values(**destination(storage), id=identity, source=source,
                source_type=source_kind,
                name=name, state='draft', created_at=clock(db, store),
                key_id=secrets.key_id, secrets_ciphertext=secrets.encrypt(identity, secret)))
            db.execute(profiles.insert().values(job_id=identity, customer=customer,
                storage=json.dumps(task_storage.public(storage), ensure_ascii=False)))
        return jsonify(id=identity), 201

    @app.get('/api/jobs/datasets/<identity>/objects')
    def dataset_items(identity):
        mode = request.args.get('state', 'failed')
        if mode not in ('running', 'failed', 'complete', 'queued'):
            raise ValueError('无效的对象状态。')
        after = request.args.get('after', default=0, type=int)
        fields = ('seq', 'path', 'size', 'state', 'instance_id', 'attempts', 'error')
        with store.connect() as db:
            if not db.execute(select(jobs.c.id).where(jobs.c.id == identity, jobs.c.state != 'deleted')).scalar():
                abort(404, description='数据集任务不存在。')
            rows = db.execute(select(*(objects.c[k] for k in fields)).where(
                objects.c.job_id == identity, objects.c.state == mode, objects.c.seq > after)
                .order_by(objects.c.seq).limit(51)).mappings().all()
        return jsonify(items=[dict(row) for row in rows[:50]], next_cursor=rows[49]['seq'] if len(rows) > 50 else None)

    @app.post('/api/jobs/datasets/<identity>/control')
    def dataset_control(identity):
        data = form()
        action = data.get('action')
        with transaction(store) as db:
            from webapp.source_admission import lock_selection
            lock_selection(db, store)
            row = db.execute(select(jobs).where(jobs.c.id == identity).with_for_update()).mappings().first()
            if not row or row['state'] == 'deleted':
                abort(404)
            if action == 'delete':
                from webapp.datasets.control import delete_job
                administrator('仅管理员可以删除 Hugging Face 任务。')
                finished = delete_job(db, store, row, data.get('confirmation'))
                return jsonify(ok=True, cleanup_pending=not finished), 200 if finished else 202
            elif action == 'configure':
                administrator()
                validate_task_settings(data)
                change = dict(name=field({**row, **data}, 'name', 100, required=True))
                previous_customer = db.execute(select(profiles.c.customer).where(profiles.c.job_id == identity)).scalar()
                customer = field({'customer': previous_customer or '', **data}, 'customer', 200, required=True)
                secrets = AccountSecrets()
                secret = secrets.decrypt(row)
                previous = storage_settings(row, secret)
                storage = task_storage.normalize(data.get('storage'), previous)
                validate_nemo_storage(row['source_type'], storage)
                # 一个清单的核验结果绑定保存位置，开工后只能更新任务信息和凭据。
                locked = {'storage_mode', 'path', 'dir', 'oss_endpoint', 'oss_bucket', 'oss_prefix',
                          'tos_region', 'tos_bucket', 'tos_prefix',
                          'ks3_endpoint', 'ks3_region', 'ks3_bucket', 'ks3_prefix'}
                if row['state'] != 'draft' and any(storage[key] != previous.get(key, '') for key in locked):
                    raise Conflict('任务已经启动。请新建任务以更换保存方式或目标位置。')
                if row['state'] == 'draft':
                    if row['source_type'] == 'nemo':
                        source = nemo.source_type(field({**row, **data}, 'nemo_source_type', 32, required=True))
                    else:
                        source = io.source_id(field({**row, **data}, 'source', 400, required=True))
                    change.update(destination(storage), source=source)
                secret = dict(hf_token=field(data, 'hf_token', 2048) or secret.get('hf_token', ''), storage=storage)
                change.update(key_id=secrets.key_id, secrets_ciphertext=secrets.encrypt(identity, secret))
                db.execute(store.db.upsert(profiles, dict(job_id=identity, customer=customer,
                    storage=json.dumps(task_storage.public(storage), ensure_ascii=False)), ['job_id']))
                db.execute(jobs.update().where(jobs.c.id == identity).values(**change))
            else:
                from webapp.datasets.control import control
                from webapp.fleet_routes import selected_id
                control(db, store, row, selected_id() if store.fleet else 'local', action)
        return jsonify(ok=True)

