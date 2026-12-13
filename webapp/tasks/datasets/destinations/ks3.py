"""数据集 KS3 保存，NeMOArchive 使用方案二的固定目录和 MD5。"""
from contextlib import closing
from functools import partial

import requests

from webapp.disk_budget import DiskBudget
from webapp.tasks.datasets.cleanup import track_upload, workspace_task
from webapp.tasks.datasets.external_log import current, record_failure, record_request
from webapp.tasks.datasets.sources import huggingface, huggingface_ranges as ranges, nemo_http as nemo
from webapp.tasks.storage import ks3
from webapp.tasks.storage.workspace import MIB


def observe_ks3(client):
    if current.get() is not None:
        def observe(request, **kwargs):
            record_request('金山云 KS3 请求', request=request)

        client.meta.events.register('before-send.s3', observe)


def publish_to_ks3(store, settings, job, item, storage, token, guard, received, report):
    bucket = storage['ks3_bucket']
    key = '/'.join(filter(None, (storage['ks3_prefix'], item['path'])))
    size = item['size']
    metadata = {'hf-xet-hash': item['content_hash']}
    content_type = item.get('content_type')
    track = partial(track_upload, store, job)

    with closing(ks3.open_ks3(storage)) as client:
        observe_ks3(client)
        def write():
            try:
                if ks3.part_size(size) > ranges.MAX_PART:
                    raise ranges.RangeUnavailable()
                report('streaming')
                url = ranges.resolve(job, item, token)
                with requests.Session() as source:
                    def read(offset, length):
                        return bytes(ranges.read_range(url, item, offset, length, guard,
                                     get=source.get, received=received)) if length else b''

                    ks3.write_object(client, bucket, key, size, read, guard, metadata, content_type, track=track)
            except ranges.RangeUnavailable:
                with DiskBudget(store.directory, settings()[0]).lease(
                        'downloads', task=workspace_task(job['id']), reserve=max(MIB, size)) as lease:
                    temporary = lease.path / 'payload'
                    guard()
                    report('downloading')
                    huggingface.download(job, item, token, temporary, received=received)
                    report('saving')
                    ks3.write_file(client, bucket, key, temporary, size, guard, metadata, content_type, track=track)

        ks3.checked_publish(client, bucket, key, size, metadata, write,
                            on_error=partial(record_failure, '金山云 KS3 上传或校验异常'))


def publish_nemo_to_ks3(store, settings, job, item, storage, token, guard, received, report):
    # 方案二使用源站原始目录作为对象键。
    key = f"{nemo.DELIVERY_DIRECTORY}/{item['path']}"
    bucket = storage['ks3_bucket']
    source_url = None
    metadata = {'frameflow-artifact': item['path_hash']}
    if item['content_hash']:
        metadata['nemo-md5'] = item['content_hash']
    with closing(ks3.open_ks3(storage)) as client:
        observe_ks3(client)
        def write():
            nonlocal source_url
            with DiskBudget(store.directory, settings()[0]).lease(
                    'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
                temporary = lease.path / 'payload'
                report('downloading')
                source_url = nemo.download(item, temporary, guard, received)
                checksum = {'nemo-md5': item['verified_md5']} if item.get('verified_md5') else {}
                report('saving')
                ks3.write_file(client, bucket, key, temporary, item['size'], guard, {**metadata, **checksum}, item.get('content_type'),
                           track=partial(track_upload, store, job))

        result = ks3.checked_publish(client, bucket, key, item['size'], metadata, write,
                                     on_error=partial(record_failure, '金山云 KS3 上传或校验异常'))
        headers = result.get('ResponseMetadata', {}).get('HTTPHeaders', {})
        item['verified_md5'] = headers.get('x-kss-meta-nemo-md5', result.get('Metadata', {}).get('nemo-md5'))
    return source_url


def abort_ks3(job, storage, item):
    with closing(ks3.open_ks3(storage)) as client:
        ks3.abort_upload(client, storage['ks3_bucket'], item['object_key'], item['upload_id'])
