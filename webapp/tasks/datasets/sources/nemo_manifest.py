"""方案二的逐文件交付清单。"""
from contextlib import closing
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote

from sqlalchemy import select

from webapp.database import dataset_objects as objects, settings as state_table
from webapp.tasks.datasets.cleanup import track_upload, workspace_task
from webapp.tasks.datasets.destinations.local import local_root, shared_delivery_lock
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources.nemo_http import DELIVERY_DIRECTORY, DIRECTORY, METADATA_FILE
from webapp.tasks.storage.workspace import MIB
from webapp.disk_budget import DiskBudget


def local_manifest_prefix(job_id):
    return 'dataset_manifest:' + job_id + ':'


def rows(store, job, instance):
    after = 0
    while True:
        query = select(objects.c.seq, objects.c.path, objects.c.size, objects.c.source_meta,
                       objects.c.state).where(objects.c.job_id == job['id'], objects.c.seq > after)
        if instance:
            query = query.where(objects.c.instance_id == instance)
        with store.connect() as db:
            batch = db.execute(query.order_by(objects.c.seq).limit(1000)).mappings().all()
        if not batch:
            return
        yield from batch
        after = batch[-1]['seq']


def publish(store, settings, job, storage, guard, check_publication):
    runtime, base = settings()
    local = job['storage_mode'] == 'local'
    root = local_root(job, storage, base) if local else None
    bucket = storage['ks3_bucket']
    digest = hashlib.sha256()
    size = 0
    with DiskBudget(store.directory, runtime).lease('downloads', task=workspace_task(job['id']), reserve=MIB) as lease:
        payload = lease.path / METADATA_FILE
        with payload.open('wb') as stream:
            for row in rows(store, job, job['manifest_instance'] if local else None):
                guard()
                meta = json.loads(row['source_meta'])
                location = str(root.joinpath(*row['path'].split('/'))) if local else (
                    f"ks3://{bucket}/{DELIVERY_DIRECTORY}/{row['path']}")
                source = DIRECTORY + quote(row['path'], safe='/')
                if meta.get('portal_candidate'):
                    location = ''
                    source = meta['source_url']
                record = dict(_timestamp=str(meta['downloaded_at']), filename=meta['filename'],
                              last_modified=meta.get('last_modified', ''),
                              size_byte='' if meta.get('size_estimated') else str(row['size']),
                              web_file_path=source, os_file_path=location,
                              status='成功' if row['state'] == 'complete' else '失败')
                line = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')
                if size // MIB != (size + len(line)) // MIB:
                    lease.check(size + len(line), force=True)
                stream.write(line)
                digest.update(line)
                size += len(line)
        check_publication()
        if local:
            publish_local(store, root, payload, job, digest.hexdigest(), lease, guard, check_publication)
        else:
            publish_ks3(store, job, storage, payload, size, digest.hexdigest(), guard, check_publication)


def publish_local(store, root, payload, job, digest, lease, guard, check_publication):
    if root.resolve() != root:
        raise TransferError('组学交付目录包含符号链接。', retry=False)
    root.mkdir(parents=True, exist_ok=True)
    lease.check_media_space(root)
    with shared_delivery_lock(root):
        commit_local_manifest(store, root, payload, job, digest, lease, guard, check_publication)


def commit_local_manifest(store, root, payload, job, digest, lease, guard, check_publication):
    target = root / METADATA_FILE
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise TransferError('已有组学交付清单的路径不可安全写入。', retry=False)
    previous = None
    if target.exists():
        checksum = hashlib.sha256()
        with target.open('rb') as stream:
            while chunk := stream.read(MIB):
                guard()
                checksum.update(chunk)
        previous = checksum.hexdigest()
    identity = local_manifest_prefix(job['id']) + job['manifest_instance']
    check_publication()
    with store.connect() as db:
        known = db.execute(select(state_table.c.value).where(state_table.c.key == identity)).scalar()
        if previous and previous != digest and (not known or previous not in json.loads(known)):
            raise TransferError('此目录已有其他交付的 metadatas.jsonl。', retry=False)
        db.execute(store.db.upsert(state_table, dict(key=identity, value=json.dumps([previous, digest])), ['key']))
    if previous == digest:
        return

    def commit(staged):
        check_publication()
        if previous:
            os.replace(staged, target)
        else:
            os.link(staged, target)

    if os.stat(root).st_dev == payload.stat().st_dev:
        commit(payload)
        return
    with tempfile.NamedTemporaryFile(dir=root, prefix=f".frameflow-{job['id']}-", suffix='.partial', delete=False) as stream:
        staged = Path(stream.name)
        try:
            with payload.open('rb') as source:
                while chunk := source.read(MIB):
                    guard()
                    lease.check_media_space(root)
                    stream.write(chunk)
            stream.close()
            commit(staged)
        finally:
            stream.close()
            staged.unlink(missing_ok=True)


def publish_ks3(store, job, storage, payload, size, digest, guard, check_publication):
    from webapp.tasks.datasets.destinations.ks3 import observe_ks3
    from webapp.tasks.storage.ks3 import head, open_ks3, write_file

    bucket = storage['ks3_bucket']
    key = f'{DELIVERY_DIRECTORY}/{METADATA_FILE}'
    metadata = {'frameflow-sha256': digest, 'frameflow-manifest-job': job['id']}

    def value(response, name):
        headers = response.get('ResponseMetadata', {}).get('HTTPHeaders', {})
        return headers.get('x-kss-meta-' + name, response.get('Metadata', {}).get(name))

    def matches(response):
        return (response is not None and response['ContentLength'] == size
                and value(response, 'frameflow-sha256') == digest)

    def write(client):
        write_file(client, bucket, key, payload, size, guard, metadata, 'application/x-ndjson',
                   track=partial(track_upload, store, job))

    with closing(open_ks3(storage)) as client:
        observe_ks3(client, '（交付清单）')
        previous = head(client, bucket, key)
        if matches(previous):
            return
        if previous is not None:
            if value(previous, 'frameflow-manifest-job') != job['id']:
                raise TransferError('此 KS3 桶已有其他交付的 metadatas.jsonl。', retry=False)
            check_publication()
            with closing(open_ks3(storage, overwrite=True)) as writer:
                observe_ks3(writer, '（交付清单）')
                write(writer)
        else:
            write(client)
        if not matches(head(client, bucket, key)):
            raise TransferError('金山云 KS3 的组学交付清单校验失败。')
