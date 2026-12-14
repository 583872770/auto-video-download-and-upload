"""数据集 OSS 发布、分片上传与回收。"""
from functools import partial

from webapp.network_proxy import source_session

from webapp.tasks.datasets.cleanup import multipart, track_upload, workspace_task
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.external_log import observe_session, record_failure
from webapp.tasks.datasets.sources import huggingface, huggingface_ranges as ranges
from webapp.tasks.storage.workspace import MIB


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
            transfer_oss(bucket, key, job, item, token, guard, headers, received=received, track=track)
        except ranges.RangeUnavailable:
            from webapp.disk_budget import DiskBudget
            budget = DiskBudget(store.directory, settings()[0])
            with budget.lease('downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
                temporary = lease.path / 'payload'
                guard()
                report('downloading')
                huggingface.download(job, item, token, temporary, received=received)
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
                        upload_oss_parts(bucket, key, size, part_size, read, guard, headers, track=track)
    except oss2.exceptions.OssError as error:
        if not oss_existing(bucket, key, item):
            raise
        record_failure('OSS 上传异常，已重新核对目标对象', error, file_only=True)
    if not oss_existing(bucket, key, item):
        raise TransferError('上传完成后未找到 OSS 对象。')


def publish_to_oss(store, settings, job, item, storage, token, guard, received, report):
    from webapp.tasks.storage.oss import OSSStorage

    target = OSSStorage({**storage, '_task_storage': True})
    observe_session(getattr(getattr(target.bucket, 'session', None), 'session', None), 'OSS 请求')
    key = '/'.join(filter(None, (target.prefix, item['path'])))
    publish_oss(target.bucket, key, job, item, token, guard, store, settings, storage, received, report)


def abort_oss(job, storage, item):
    from oss2.exceptions import NoSuchUpload
    from webapp.tasks.storage.oss import OSSStorage

    try:
        target = OSSStorage({**storage, '_task_storage': True})
        target.bucket.abort_multipart_upload(item['object_key'], item['upload_id'])
    except NoSuchUpload:
        pass


def transfer_oss(bucket, key, job, item, token, guard, headers, *, received=None, track=None):
    size = item['size']
    part_size = max(ranges.PART, (size + ranges.MAX_PARTS - 1) // ranges.MAX_PARTS)
    if part_size > ranges.MAX_PART:
        raise ranges.RangeUnavailable()
    url = ranges.resolve(job, item, token) if size else None
    if size <= ranges.PART:
        data = bytes(ranges.read_range(url, item, 0, size, guard, received=received)) if size else b''
        guard()
        bucket.put_object(key, data, headers=headers)
        return

    # 按文件并行，单个 OSS 对象只保留一个分片，源站与目标均复用连接。
    with source_session() as source:
        def read(offset, length):
            return bytes(ranges.read_range(url, item, offset, length, guard, get=source.get, received=received))

        upload_oss_parts(bucket, key, size, part_size, read, guard, headers, track=track)


def upload_oss_parts(bucket, key, size, part_size, read, guard, headers, *, track=None):
    from oss2.models import PartInfo

    guard()
    upload_id = bucket.init_multipart_upload(key, headers=headers).upload_id
    with multipart(key, upload_id, lambda: bucket.abort_multipart_upload(key, upload_id), track):
        parts = []
        for number, offset in enumerate(range(0, size, part_size), start=1):
            guard()
            length = min(size - offset, part_size)
            data = read(offset, length)
            guard()
            result = bucket.upload_part(key, upload_id, number, data)
            if result.crc is None:
                raise TransferError('OSS 未提供分片校验值，请检查目标后重试。')
            parts.append(PartInfo(number, result.etag, size=length, part_crc=result.crc))
            del data
        guard()
        bucket.complete_multipart_upload(key, upload_id, parts, headers={'x-oss-forbid-overwrite': 'true'})
