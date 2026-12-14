"""数据集 KS3 保存，NeMOArchive 使用方案二的固定目录和 MD5。"""
from contextlib import closing, contextmanager
from functools import partial
import json

from webapp.network_proxy import source_session

from webapp.disk_budget import DiskBudget
from webapp.tasks.datasets.cleanup import track_upload, workspace_task
from webapp.tasks.datasets.external_log import current, record_failure, record_request
from webapp.tasks.datasets.sources import huggingface, huggingface_ranges as ranges, nemo_http as nemo
from webapp.tasks.storage import ks3
from webapp.tasks.storage.workspace import MIB


KS3_OPERATIONS = {
    'HeadObject': '检查对象',
    'PutObject': '上传对象',
    'CreateMultipartUpload': '初始化分片上传',
    'UploadPart': '上传分片',
    'CompleteMultipartUpload': '合并上传分片',
    'AbortMultipartUpload': '取消分片上传',
}


def observe_ks3(client, subject=''):
    if current.get() is None:
        return

    def purpose(operation):
        return f'KS3 {KS3_OPERATIONS.get(operation, operation)}{subject}'

    def send(request, event_name, **kwargs):
        record_request(f'{purpose(event_name.rsplit(".", 1)[-1])}：发起请求', request=request)

    def receive(response, caught_exception, operation, request_dict, **kwargs):
        label = purpose(operation.name)
        address = dict(url=request_dict.get('url'), method=request_dict.get('method'))
        if response is None:
            record_failure(f'{label}：请求失败', caught_exception, **address, count_result=True)
            return
        http, parsed = response
        if 200 <= http.status_code < 300 and not parsed.get('Error'):
            record_request(f'{label}：请求成功', response=parsed, **address, result='success')
        elif 300 <= http.status_code < 400:
            record_request(f'{label}：收到重定向', response=parsed, **address, result='redirected')
        else:
            record_failure(f'{label}：请求失败', response=parsed, **address, count_result=True)

    client.meta.events.register('before-send.s3', send)
    # 按 HTTP 尝试记录响应，包含 SDK 内部重试。回调不参与 SDK 的重试决定。
    client.meta.events.register('needs-retry.s3', receive)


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
                with source_session() as source:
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
                            on_error=partial(record_failure, '金山云 KS3 上传或校验异常', file_only=True))


def publish_nemo_to_ks3(store, settings, job, item, storage, token, guard, received, report):
    # 方案二使用源站原始目录作为对象键。
    key = f"{nemo.DELIVERY_DIRECTORY}/{item['path']}"
    bucket = storage['ks3_bucket']
    source_url = None
    metadata = {'frameflow-artifact': item['path_hash']}
    if item['content_hash']:
        metadata['nemo-md5'] = item['content_hash']

    @contextmanager
    def downloaded():
        nonlocal source_url
        with DiskBudget(store.directory, settings()[0]).lease(
                'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
            temporary = lease.path / 'payload'
            report('downloading')
            source_url = nemo.download(item, temporary, guard, received, check_size=lease.check)
            yield temporary

    with closing(ks3.open_ks3(storage)) as client:
        observe_ks3(client)

        def upload(temporary):
            report('saving')
            ks3.write_file(client, bucket, key, temporary, item['size'], guard,
                           {**metadata, 'nemo-md5': item['verified_md5']}, item.get('content_type'),
                           track=partial(track_upload, store, job))

        def publish(write):
            return ks3.checked_publish(client, bucket, key, item['size'], metadata, write,
                                       on_error=partial(record_failure, '金山云 KS3 上传或校验异常', file_only=True))

        meta = json.loads(item['source_meta'])
        if meta.get('size_estimated') or meta.get('portal_candidate'):
            # 先用正文确认大小、摘要和方案二路径，再核验已有对象。
            with downloaded() as temporary:
                metadata['nemo-md5'] = item['verified_md5']
                result = publish(partial(upload, temporary))
        else:
            def write():
                with downloaded() as temporary:
                    upload(temporary)

            result = publish(write)
        headers = result.get('ResponseMetadata', {}).get('HTTPHeaders', {})
        item['verified_md5'] = headers.get('x-kss-meta-nemo-md5', result.get('Metadata', {}).get('nemo-md5'))
    return source_url


def abort_ks3(job, storage, item):
    with closing(ks3.open_ks3(storage)) as client:
        observe_ks3(client)
        ks3.abort_upload(client, storage['ks3_bucket'], item['object_key'], item['upload_id'])
