"""Hugging Face Bucket 配置、清单和 Xet 下载。"""
import hashlib
import re
from urllib.parse import quote, urlsplit

import requests

from webapp.network_proxy import current_proxy, source_response
from webapp.tasks.datasets.errors import TransferError, source_http_error, source_network_error
from webapp.tasks.datasets.external_log import record_failure, record_request
from webapp.tasks.datasets.sources.base import MAX_PATH_CHARS, DatasetSource
from webapp.tasks.storage.tos import object_key
from webapp.tasks.storage.workspace import MIB

HF = 'https://huggingface.co'
SOURCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}')


def source_id(value):
    value = value.strip().rstrip('/')
    if value.startswith(HF + '/buckets/'):
        value = value[len(HF + '/buckets/'):]
    if not SOURCE.fullmatch(value):
        raise ValueError('请输入 Hugging Face Bucket 地址或组织名/桶名。')
    return value


def source_request(url, token):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    purpose = 'Hugging Face 扫描清单' if urlsplit(url).path.endswith('/tree') else 'Hugging Face 查询源桶'
    request = {'url': url, 'method': 'GET'}
    record_request(f'{purpose}：发起请求', **request)
    try:
        with source_response(requests.get, url, headers=headers, timeout=(8, 35), allow_redirects=False) as response:
            if response.status_code != 200:
                record_failure(f'{purpose}：请求失败', response=response, **request)
                raise source_http_error('Hugging Face 源桶', response, access_hint='请核对 Token 和读取权限',
                                        missing_hint='请核对组织名、桶名和可见性')
            record_request(f'{purpose}：请求成功', response=response, **request)
            try:
                return response.json(), response.links.get('next', {}).get('url')
            except ValueError:
                raise TransferError('Hugging Face 源桶返回了无法读取的清单。') from None
    except requests.RequestException as error:
        record_failure(f'{purpose}：请求失败', error, **request)
        raise source_network_error('Hugging Face 源桶', error) from None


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
        if len(path) > MAX_PATH_CHARS:
            raise TransferError(f'源文件路径超过 {MAX_PATH_CHARS} 个字符。', retry=False)
        content = entry.get('xetHash', '')
        if (not re.fullmatch(r'[a-f0-9]{64}', content) or type(entry['size']) is not int
                or entry['size'] < 0 or not path or '\x00' in path
                or (job.get('storage_mode') == 'tos' and len(object_key(job['prefix'], path).encode('utf-8')) > 1024)):
            raise TransferError('源文件路径或内容标识无效，或目标对象键超过 TOS 长度限制。', retry=False)
        fingerprint = hashlib.sha256(path.encode('utf-8')).hexdigest()
        items[fingerprint] = dict(job_id=job['id'], path_hash=fingerprint, path=path,
                                  content_hash=content, size=int(entry['size']),
                                  content_type=(entry.get('contentType') or '')[:255] or None)
    return list(items.values()), cursor


def download(job, item, token, path, *, received=None, guard=None):
    proxy = current_proxy.get()
    if proxy is not None and item['size']:
        from webapp.tasks.datasets.sources.xet_worker import download_with_proxy

        return download_with_proxy(job, item, token, path, proxy, received, guard)
    return download_xet(job, item, token, path, received=received)


def download_xet(job, item, token, path, *, received=None):
    from threading import Lock

    from hf_xet import XetFileInfo
    from huggingface_hub import HfApi
    from huggingface_hub.utils import build_hf_headers
    from huggingface_hub.utils._xet import get_xet_session, xet_headers_without_auth

    if not item['size']:
        path.touch()
        return
    api = HfApi(endpoint=HF)
    url = f'{HF}/buckets/{job["source"]}/resolve/{quote(item["path"], safe="")}'
    record_request('Hugging Face SDK 查询文件信息', url=url, method='HEAD', headers={'Accept-Encoding': 'identity'})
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
    try:
        with get_xet_session().new_file_download_group(
                token_refresh_url=metadata.xet_file_data.refresh_route, token_refresh_headers=headers,
                custom_headers=xet_headers_without_auth(headers), progress_callback=progress) as group:
            group.start_download_file(XetFileInfo(item['content_hash'], item['size']), str(path.absolute()))
    except RuntimeError as error:
        record_failure('Hugging Face Xet 下载失败', error, include_message=True)
        raise TransferError('Hugging Face Xet 下载失败，详情见文件日志。') from None
    if path.stat().st_size != item['size']:
        raise TransferError('下载文件的大小与清单不一致。')


def verify_source(store, settings, job, item, token, guard, received=None):
    from webapp.disk_budget import DiskBudget
    from webapp.tasks.datasets.cleanup import workspace_task
    from webapp.tasks.datasets.sources import huggingface_ranges as ranges

    try:
        ranges.verify_source(job, item, token, guard, received=received)
    except ranges.RangeUnavailable:
        # 不支持范围读取的源仍须完整下载验证。工作区退出时回收测试临时文件。
        with DiskBudget(store.directory, settings()[0]).lease(
                'test', task=workspace_task(job['id']),
                reserve=max(MIB, item['size'])) as lease:
            guard()
            download(job, item, token, lease.path / 'payload', received=received, guard=guard)
            guard()


class HuggingFaceSource(DatasetSource):
    network_probe = ('Hugging Face', HF + '/api/models?limit=1')
    cloud_modes = ('oss', 'tos', 'ks3')

    def source_id(self, read):
        return source_id(read('source', 400, required=True))

    def credentials(self, read, previous):
        return dict(hf_token=read('hf_token', 2048) or previous.get('hf_token', ''))

    def transfer_credentials(self, secret):
        return secret.get('hf_token')

    def preview(self, read):
        return bucket_info(self.source_id(read), read('hf_token', 2048))

    def page(self, job, secret, *, guard=None):
        return source_page(job, secret.get('hf_token'))

    def local_directory(self, identity):
        return 'huggingface/' + identity

    def download(self, job, item, token, path, guard, received, *, check_size=None):
        return download(job, item, token, path, received=received, guard=guard)

    def test_file(self, store, settings, job, item, token, guard, received):
        verify_source(store, settings, job, item, token, guard, received)
