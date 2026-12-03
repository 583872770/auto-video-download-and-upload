import hashlib
import re
from urllib.parse import urlsplit

import requests


HF = 'https://huggingface.co'
SOURCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}')
MIB = 2**20


class TransferError(Exception):
    def __init__(self, message, *, retry=True):
        super().__init__(message)
        self.retry = retry


def source_id(value):
    value = value.strip().rstrip('/')
    if value.startswith(HF + '/buckets/'):
        value = value[len(HF + '/buckets/'):]
    if not SOURCE.fullmatch(value):
        raise ValueError('请输入 Hugging Face Bucket 地址或组织名/桶名。')
    return value


def source_request(url, token):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    try:
        with requests.get(url, headers=headers, timeout=(8, 35), allow_redirects=False) as response:
            if response.status_code in (401, 403, 404):
                raise TransferError('无法读取源桶，请核对地址及 Hugging Face Token。', retry=False)
            if response.status_code != 200:
                raise TransferError(f'Hugging Face 返回 HTTP {response.status_code}，请稍后重试。')
            return response.json(), response.links.get('next', {}).get('url')
    except (requests.RequestException, ValueError):
        raise TransferError('Hugging Face 暂时无法响应，请检查网络后重试。') from None


def bucket_info(source, token):
    data, _ = source_request(f'{HF}/api/buckets/{source}', token)
    return dict(files=data.get('totalFiles'), bytes=data.get('size'), updated_at=data.get('updatedAt'))


def source_page(job, token):
    tree = f'/api/buckets/{job["source"]}/tree'
    url = job['cursor'] or f'{HF}{tree}?recursive=true&limit=1000'
    data, cursor = source_request(url, token)
    if cursor:
        target = urlsplit(cursor)
        if target.scheme != 'https' or target.netloc != 'huggingface.co' or target.path != tree or cursor == url:
            raise TransferError('源桶返回了无效的分页地址。', retry=False)
    items = {}
    for entry in data:
        if entry['type'] != 'file':
            continue
        path = entry['path']
        content = entry.get('xetHash', '')
        if (not re.fullmatch(r'[a-f0-9]{64}', content) or type(entry['size']) is not int
                or entry['size'] < 0 or not path or '\x00' in path
                or (job.get('storage_mode') == 'tos' and len(object_key(job, path).encode('utf-8')) > 1024)):
            raise TransferError('源文件路径或内容标识无效，或目标对象键超过 TOS 长度限制。', retry=False)
        fingerprint = hashlib.sha256(path.encode('utf-8')).hexdigest()
        items[fingerprint] = dict(job_id=job['id'], path_hash=fingerprint, path=path,
                                  content_hash=content, size=int(entry['size']),
                                  content_type=(entry.get('contentType') or '')[:255] or None)
    return list(items.values()), cursor


def object_key(job, path):
    return job['prefix'] + '/' + path if job['prefix'] else path


def tos_client(job, credentials):
    from webapp.datasets.destination import storage_settings
    from webapp.tos_storage import open_tos
    return open_tos(storage_settings(job, credentials))


def existing(client, job, item):
    from tos.exceptions import TosServerError
    try:
        current = client.head_object(job['bucket'], object_key(job, item['path']))
    except TosServerError as error:
        if error.status_code == 404:
            return False
        raise
    if current.content_length == item['size'] and (current.meta or {}).get('hf-xet-hash') == item['content_hash']:
        return True
    raise TransferError('目标中已存在同名对象，内容标识或大小不一致。请检查目标路径。', retry=False)


def download(job, item, token, path, *, received=None):
    from threading import Lock

    from hf_xet import XetFileInfo
    from huggingface_hub import HfApi
    from huggingface_hub.utils import build_hf_headers
    from huggingface_hub.utils._xet import get_xet_session, xet_headers_without_auth

    if not item['size']:
        path.touch()
        return
    api = HfApi(endpoint=HF)
    metadata = api.get_bucket_file_metadata(job['source'], item['path'], token=token or False)
    headers = build_hf_headers(token=token or False)
    transferred = 0
    progress_lock = Lock()

    def progress(report, _items=None):
        nonlocal transferred
        with progress_lock:
            # Xet 同时报网络字节和本地重建字节。只累计网络接收的增量。
            total = report.total_transfer_bytes_completed
            if total > transferred:
                if received is not None:
                    received(total - transferred)
                transferred = total

    # 与 Bucket SDK 共用 Xet 会话，并固定下载清单中登记的内容标识。
    with get_xet_session().new_file_download_group(
            token_refresh_url=metadata.xet_file_data.refresh_route, token_refresh_headers=headers,
            custom_headers=xet_headers_without_auth(headers), progress_callback=progress) as group:
        group.start_download_file(XetFileInfo(item['content_hash'], item['size']), str(path.absolute()))
    if path.stat().st_size != item['size']:
        raise TransferError('下载文件的大小与清单不一致。')


def upload(client, job, item, path, guard, *, track=None):
    from tos.exceptions import TosClientError
    from webapp.tos_storage import write_file
    bucket, key = job['bucket'], object_key(job, item['path'])
    metadata = {'hf-xet-hash': item['content_hash']}
    try:
        write_file(client, bucket, key, path, item['size'], metadata=metadata,
                   content_type=item['content_type'], guard=guard, track=track)
    except TosClientError as error:
        if error.message.startswith('Check CRC failed'):
            raise TransferError('目标对象 CRC 校验失败，请检查目标对象后重试。', retry=False) from None
        raise

