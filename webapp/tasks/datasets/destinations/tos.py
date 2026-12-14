"""数据集 TOS 发布、分片上传与回收。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from functools import partial
from threading import Event

from webapp.network_proxy import source_session

from webapp.tasks.datasets.cleanup import multipart, track_upload, workspace_task
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.external_log import observe_session, record_failure
from webapp.tasks.datasets.sources import huggingface, huggingface_ranges as ranges
from webapp.tasks.storage.tos import object_key, open_tos, write_file
from webapp.tasks.storage.workspace import MIB


def publish_to_tos(store, settings, job, item, storage, token, guard, received, report):
    from webapp.tasks.datasets.transfer import LeaseLost, TransferStopped
    from webapp.disk_budget import DiskBudget, DiskPressure
    track = partial(track_upload, store, job)

    def open_client():
        client = tos_client(job, {'storage': storage})
        observe_session(getattr(client, 'session', None), 'TOS 请求')
        return client

    with closing(open_client()) as client:
        if existing(client, job, item):
            return
        try:
            try:
                report('streaming')
                transfer_ranges(client, job, item, token, guard, open_client, received=received, track=track)
            except ranges.RangeUnavailable:
                # 源站不支持安全分段时才使用受磁盘预算约束的 Xet 临时文件。
                with DiskBudget(store.directory, settings()[0]).lease(
                        'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
                    path = lease.path / 'payload'
                    guard()
                    report('downloading')
                    huggingface.download(job, item, token, path, received=received)

                    def check_upload():
                        guard()
                        lease.check(item['size'])

                    report('saving')
                    upload(client, job, item, path, check_upload, track=track)
        except (TransferError, DiskPressure, LeaseLost, TransferStopped):
            raise
        except Exception as error:
            # 成功提交后的网络中断可通过同名对象的校验恢复结算。
            if not existing(client, job, item):
                raise
            record_failure('TOS 上传异常，已重新核对目标对象', error, file_only=True)
        else:
            if not existing(client, job, item):
                raise TransferError('上传完成后未找到目标对象。')


def probe_tos(job, secret):
    with closing(tos_client(job, secret)) as client:
        client.head_bucket(job['bucket'])


def abort_tos(job, storage, item):
    from tos.exceptions import TosServerError

    try:
        with closing(tos_client(job, {'storage': storage})) as client:
            client.abort_multipart_upload(job['bucket'], item['object_key'], item['upload_id'])
    except TosServerError as error:
        if error.code != 'NoSuchUpload':
            raise


def tos_client(job, credentials):
    from webapp.tasks.datasets.destinations import storage_settings
    return open_tos(storage_settings(job, credentials))


def existing(client, job, item):
    from tos.exceptions import TosServerError
    try:
        current = client.head_object(job['bucket'], object_key(job['prefix'], item['path']))
    except TosServerError as error:
        if error.status_code == 404:
            return False
        raise
    if current.content_length == item['size'] and (current.meta or {}).get('hf-xet-hash') == item['content_hash']:
        return True
    raise TransferError('目标中已存在同名对象，内容标识或大小不一致。请检查目标路径。', retry=False)


def upload(client, job, item, path, guard, *, track=None):
    from tos.exceptions import TosClientError
    bucket, key = job['bucket'], object_key(job['prefix'], item['path'])
    metadata = {'hf-xet-hash': item['content_hash']}
    try:
        write_file(client, bucket, key, path, item['size'], metadata=metadata,
                   content_type=item['content_type'], guard=guard, track=track)
    except TosClientError as error:
        if error.message.startswith('Check CRC failed'):
            record_failure('TOS 校验上传内容失败', error, file_only=True)
            raise TransferError('目标对象 CRC 校验失败，请检查目标对象后重试。', retry=False) from None
        raise


def transfer_ranges(client, job, item, token, guard, open_client, *, received=None, track=None):
    from tos.exceptions import TosClientError
    from tos.models2 import UploadedPart

    size = item['size']
    part_size = max(ranges.PART, (size + ranges.MAX_PARTS - 1) // ranges.MAX_PARTS)
    if part_size > ranges.MAX_PART:
        raise ranges.RangeUnavailable()
    url = ranges.resolve(job, item, token) if size else None
    bucket, key = job['bucket'], object_key(job['prefix'], item['path'])
    options = dict(meta={'hf-xet-hash': item['content_hash']}, content_type=item['content_type'])
    if size <= ranges.PART:
        data = bytes(ranges.read_range(url, item, 0, size, guard, received=received)) if size else b''
        guard()
        try:
            client.put_object(bucket, key, content=data, content_length=size, forbid_overwrite=True, **options)
        except TosClientError as error:
            if error.message.startswith('Check CRC failed'):
                record_failure('TOS 校验上传内容失败', error, file_only=True)
                raise TransferError('目标对象 CRC 校验失败，请检查目标对象后重试。', retry=False) from None
            raise
        return

    upload = client.create_multipart_upload(bucket, key, **options)

    stop = Event()
    count = (size + part_size - 1) // part_size

    def upload_ranges(first):
        results = []
        try:
            with closing(open_client()) as part_client, source_session() as source:
                for number in range(first, count + 1, ranges.RANGES_PER_OBJECT):
                    if stop.is_set():
                        break
                    offset = (number - 1) * part_size
                    length = min(size - offset, part_size)
                    data = bytes(ranges.read_range(url, item, offset, length, guard, get=source.get, received=received))
                    if stop.is_set():
                        break
                    guard()
                    status = part_client.upload_part(bucket, key, upload.upload_id, number,
                                                     content=data, content_length=length)
                    del data
                    if status.hash_crc64_ecma is None:
                        raise TransferError('TOS 未提供分片校验值，请检查目标后重试。')
                    results.append(UploadedPart(number, status.etag))
        except Exception:
            stop.set()
            raise
        return results

    with multipart(key, upload.upload_id, lambda: client.abort_multipart_upload(bucket, key, upload.upload_id), track):
        # 每路复用源站与目标连接。每路只持有一个分片，上传慢时自然限制读取。
        with ThreadPoolExecutor(max_workers=ranges.RANGES_PER_OBJECT) as pool:
            lanes = [pool.submit(copy_context().run, upload_ranges, first)
                     for first in range(1, ranges.RANGES_PER_OBJECT + 1)]
            parts = [part for lane in lanes for part in lane.result()]
        parts.sort(key=lambda item: item.part_number)
        guard()
        client.complete_multipart_upload(bucket, key, upload.upload_id, parts, forbid_overwrite=True)
