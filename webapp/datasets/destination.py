"""数据集目的地与任务配置之间的转换，以及本地和 OSS 发布。"""
from contextlib import closing
from dataclasses import dataclass
import errno
import hashlib
import json
import os
import shutil
import tempfile
from functools import partial
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable

from webapp import task_storage
from webapp.datasets.cleanup import track_upload, workspace_task
from webapp.datasets.io import MIB, TransferError, download
from webapp.datasets.sources import dataset_source


def storage_settings(job, secret):
    if 'storage' in secret:
        return secret['storage']
    return {**task_storage.defaults(), 'storage_mode': job['storage_mode'], 'tos_region': job['region'],
            'tos_bucket': job['bucket'], 'tos_prefix': job['prefix'],
            'tos_access_key_id': secret.get('access_key', ''), 'tos_access_key_secret': secret.get('secret_key', ''),
            'tos_security_token': secret.get('security_token', '')}


def local_root(job, storage, base):
    from Utils.config import video_directory
    root = video_directory(storage, base).resolve()
    return root / dataset_source(job['source_type']).local_directory(job['id'])


def publish_local(store, settings, job, item, storage, token, guard, received, report):
    from webapp.disk_budget import DiskBudget, DiskPressure

    raw = item['path']
    parts = raw.split('/')
    if ('\\' in raw or any(part in ('', '.', '..') or any(ord(c) < 32 for c in part) for part in parts)
            or PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).drive
            or os.name == 'nt' and any(PureWindowsPath(part).is_reserved() or ':' in part
                                      or part.endswith(('.', ' ')) for part in parts)):
        raise TransferError('源对象路径无法安全保存在当前实例的文件系统。', retry=False)
    runtime, base = settings()
    root = local_root(job, storage, base)
    target = root.joinpath(*parts)
    if target.resolve() != target:
        raise TransferError('本地目标路径包含符号链接，请检查任务目录。', retry=False)
    target.parent.mkdir(parents=True, exist_ok=True)

    source = dataset_source(job['source_type'])
    verify_digest = source.verify_local_digest
    md5 = item['content_hash'] if verify_digest else ''
    if target.exists():
        validate_local(target, item, guard, md5, verify_digest=verify_digest)
        return
    # 使用实例共享的临时额度，同盘发布不复制内容。跨盘时在目标磁盘上完成副本后再发布。
    with DiskBudget(store.directory, runtime).lease(
            'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
        lease.check_media_space(target.parent)
        guard()
        temporary = lease.path / 'payload'
        report('downloading')
        source_url = source.download(job, item, token, temporary, guard, received)
        guard()
        report('saving')
        try:
            os.link(temporary, target)
        except FileExistsError:
            # 旧执行者可能在失去租约前已经发布此清单对象。
            validate_local(target, item, guard, md5, verify_digest=verify_digest)
            return source_url
        except OSError as error:
            if error.errno != errno.EXDEV and getattr(error, 'winerror', None) != 17:
                raise
            retained = max(int(lease.budget.config.get('min_free_gb', 2)) * 2**30, lease.budget.watermarks[0])
            if shutil.disk_usage(target.parent).free < retained + item['size']:
                raise DiskPressure('本地目标磁盘空间不足，无法复制文件。') from None
            prefix = source.partial_prefix(job['id'])
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=prefix, suffix='.partial', delete=False) as output:
                staged = Path(output.name)
            try:
                shutil.copyfile(temporary, staged)
                guard()
                try:
                    os.link(staged, target)
                except FileExistsError:
                    validate_local(target, item, guard, md5, verify_digest=verify_digest)
                    return source_url
            finally:
                staged.unlink(missing_ok=True)
        validate_local(target, item)
        return source_url


def validate_local(target, item, guard=None, md5='', *, verify_digest=False):
    if target.is_symlink() or not target.is_file() or target.stat().st_size != item['size']:
        raise TransferError('本地目标已有同名文件，大小与清单不一致。', retry=False)
    if verify_digest:
        digest = hashlib.md5(usedforsecurity=False)
        with target.open('rb') as payload:
            while chunk := payload.read(MIB):
                guard()
                digest.update(chunk)
        actual = digest.hexdigest()
        if md5 and actual != md5:
            raise TransferError('本地目标已有同名文件，MD5 与清单不一致。', retry=False)
        item['verified_md5'] = actual


def oss_existing(bucket, key, item):
    from oss2.exceptions import NoSuchKey
    try:
        result = bucket.head_object(key)
    except NoSuchKey:
        return False
    if (result.content_length == item['size']
            and result.headers.get('x-oss-meta-hf-xet-hash') == item['content_hash']):
        return True
    raise TransferError('OSS 已存在同名对象，内容标识或大小不一致。', retry=False)


def publish_oss(bucket, key, job, item, token, guard, store, settings, storage, received, report):
    import oss2
    from webapp.datasets import stream
    track = partial(track_upload, store, job)

    if len(key.encode('utf-8')) > 1023:
        raise TransferError('OSS 对象键超过 1023 字节，请缩短前缀。', retry=False)
    if oss_existing(bucket, key, item):
        return
    headers = {'x-oss-meta-hf-xet-hash': item['content_hash'], 'x-oss-forbid-overwrite': 'true'}
    if item.get('content_type'):
        headers['Content-Type'] = item['content_type']
    try:
        try:
            report('streaming')
            stream.transfer_oss(bucket, key, job, item, token, guard, headers, received=received, track=track)
        except stream.RangeUnavailable:
            from webapp.disk_budget import DiskBudget
            budget = DiskBudget(store.directory, settings()[0])
            with budget.lease('downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
                temporary = lease.path / 'payload'
                guard()
                report('downloading')
                download(job, item, token, temporary, received=received)
                guard()
                report('saving')
                with temporary.open('rb') as source:
                    size = item['size']
                    if size <= 16 * MIB:
                        bucket.put_object(key, source, headers=headers)
                    else:
                        def read(offset, length):
                            source.seek(offset)
                            return oss2.SizedFileAdapter(source, length)

                        # 与内存路径共用禁止覆盖和终止分片逻辑，避免 SDK 续传默认行为覆盖同名对象。
                        part_size = max(storage['oss_part_size_mb'] * MIB, (size + 9999) // 10000)
                        stream.upload_oss_parts(bucket, key, size, part_size, read, guard, headers, track=track)
    except oss2.exceptions.OssError:
        if not oss_existing(bucket, key, item):
            raise
    if not oss_existing(bucket, key, item):
        raise TransferError('上传完成后未找到 OSS 对象。')


def publish_to_oss(store, settings, job, item, storage, token, guard, received, report):
    from Utils.oss_storage import OSSStorage

    target = OSSStorage({**storage, '_task_storage': True})
    key = '/'.join(filter(None, (target.prefix, item['path'])))
    publish_oss(target.bucket, key, job, item, token, guard, store, settings, storage, received, report)


def publish_to_tos(store, settings, job, item, storage, token, guard, received, report):
    from webapp.datasets import io, stream
    from webapp.datasets.transfer import LeaseLost, TransferStopped
    from webapp.disk_budget import DiskBudget, DiskPressure
    track = partial(track_upload, store, job)

    def open_client():
        return io.tos_client(job, {'storage': storage})

    with closing(open_client()) as client:
        if io.existing(client, job, item):
            return
        try:
            try:
                report('streaming')
                stream.transfer(client, job, item, token, guard, open_client, received=received, track=track)
            except stream.RangeUnavailable:
                # 源站不支持安全分段时才使用受磁盘预算约束的 Xet 临时文件。
                with DiskBudget(store.directory, settings()[0]).lease(
                        'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
                    path = lease.path / 'payload'
                    guard()
                    report('downloading')
                    io.download(job, item, token, path, received=received)

                    def check_upload():
                        guard()
                        lease.check(item['size'])

                    report('saving')
                    io.upload(client, job, item, path, check_upload, track=track)
        except (TransferError, DiskPressure, LeaseLost, TransferStopped):
            raise
        except Exception:
            # 成功提交后的网络中断可通过同名对象的校验恢复结算。
            if not io.existing(client, job, item):
                raise
        else:
            if not io.existing(client, job, item):
                raise TransferError('上传完成后未找到目标对象。')


def publish_to_ks3(store, settings, job, item, storage, token, guard, received, report):
    import requests
    from webapp import ks3_storage
    from webapp.datasets import stream
    from webapp.disk_budget import DiskBudget

    bucket = storage['ks3_bucket']
    key = '/'.join(filter(None, (storage['ks3_prefix'], item['path'])))
    size = item['size']
    metadata = {'hf-xet-hash': item['content_hash']}
    content_type = item.get('content_type')
    track = partial(track_upload, store, job)

    with closing(ks3_storage.open_ks3(storage)) as client:
        def write():
            try:
                if ks3_storage.part_size(size) > stream.MAX_PART:
                    raise stream.RangeUnavailable()
                report('streaming')
                url = stream.resolve(job, item, token)
                with requests.Session() as source:
                    def read(offset, length):
                        return bytes(stream.read_range(url, item, offset, length, guard,
                                     get=source.get, received=received)) if length else b''

                    ks3_storage.write_object(client, bucket, key, size, read, guard, metadata, content_type, track=track)
            except stream.RangeUnavailable:
                with DiskBudget(store.directory, settings()[0]).lease(
                        'downloads', task=workspace_task(job['id']), reserve=max(MIB, size)) as lease:
                    temporary = lease.path / 'payload'
                    guard()
                    report('downloading')
                    download(job, item, token, temporary, received=received)
                    report('saving')
                    ks3_storage.write_file(client, bucket, key, temporary, size, guard, metadata, content_type, track=track)

        ks3_storage.checked_publish(client, bucket, key, size, metadata, write)


def publish_nemo_to_ks3(store, settings, job, item, storage, token, guard, received, report):
    from webapp.datasets import nemo
    from webapp.disk_budget import DiskBudget
    from webapp.ks3_storage import checked_publish, open_ks3, write_file

    key = f"{nemo.DELIVERY_DIRECTORY}/{item['path']}"
    bucket = storage['ks3_bucket']
    source_url = None
    metadata = {'frameflow-artifact': item['path_hash']}
    if item['content_hash']:
        metadata['nemo-md5'] = item['content_hash']
    with closing(open_ks3(storage)) as client:
        def write():
            nonlocal source_url
            with DiskBudget(store.directory, settings()[0]).lease(
                    'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
                temporary = lease.path / 'payload'
                report('downloading')
                source_url = nemo.download(item, temporary, guard, received)
                checksum = {'nemo-md5': item['verified_md5']} if item.get('verified_md5') else {}
                report('saving')
                write_file(client, bucket, key, temporary, item['size'], guard, {**metadata, **checksum}, item.get('content_type'),
                           track=partial(track_upload, store, job))

        result = checked_publish(client, bucket, key, item['size'], metadata, write)
        headers = result.get('ResponseMetadata', {}).get('HTTPHeaders', {})
        item['verified_md5'] = headers.get('x-kss-meta-nemo-md5', result.get('Metadata', {}).get('nemo-md5'))
    return source_url


def probe_tos(job, secret):
    from webapp.datasets.io import tos_client

    with closing(tos_client(job, secret)) as client:
        client.head_bucket(job['bucket'])


def abort_oss(job, storage, item):
    from oss2.exceptions import NoSuchUpload
    from Utils.oss_storage import OSSStorage

    try:
        target = OSSStorage({**storage, '_task_storage': True})
        target.bucket.abort_multipart_upload(item['object_key'], item['upload_id'])
    except NoSuchUpload:
        pass


def abort_tos(job, storage, item):
    from tos.exceptions import TosServerError
    from webapp.datasets.io import tos_client

    try:
        with closing(tos_client(job, {'storage': storage})) as client:
            client.abort_multipart_upload(job['bucket'], item['object_key'], item['upload_id'])
    except TosServerError as error:
        if error.code != 'NoSuchUpload':
            raise


def abort_ks3(job, storage, item):
    from webapp import ks3_storage

    with closing(ks3_storage.open_ks3(storage)) as client:
        ks3_storage.abort_upload(client, storage['ks3_bucket'], item['object_key'], item['upload_id'])


@dataclass(frozen=True)
class DatasetDestination:
    publish: Callable
    abort: Callable | None = None
    probe: Callable | None = None


DATASET_DESTINATIONS = {
    'local': DatasetDestination(publish_local),
    'oss': DatasetDestination(publish_to_oss, abort_oss),
    'tos': DatasetDestination(publish_to_tos, abort_tos, probe_tos),
    'ks3': DatasetDestination(publish_to_ks3, abort_ks3),
}
