"""Hugging Face 范围读取、内容标识校验及并行测试。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import quote, urlsplit

import requests

from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources.huggingface import HF
from webapp.tasks.storage.workspace import MIB

PART = 8 * MIB
MAX_PART = 16 * MIB
RANGES_PER_OBJECT = 2
MAX_PARTS = 10000


class RangeUnavailable(Exception):
    """源站无法提供可核验的范围读取，由 Xet 下载路径接手。"""


def resolve(job, item, token):
    url = f'{HF}/buckets/{job["source"]}/resolve/{quote(item["path"], safe="/")}'
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    try:
        with requests.get(url, headers=headers, stream=True, allow_redirects=False, timeout=(8, 30)) as response:
            if response.status_code in (404, 405) and not response.headers.get('X-Xet-Hash'):
                raise RangeUnavailable()
            if response.status_code in (401, 403):
                raise TransferError('Hugging Face 拒绝读取源对象，请核对 Token 和源桶权限。', retry=False)
            if response.status_code not in (200, 302, 303, 307, 308):
                raise TransferError(f'Hugging Face 返回 HTTP {response.status_code}。')
            reported = response.headers.get('X-Xet-Hash') or response.headers.get('X-Linked-ETag', '').strip('"')
            if reported and reported != item['content_hash']:
                raise TransferError('源文件在生成清单后有变更，请重新生成交付清单。', retry=False)
            target = urlsplit(response.headers.get('Location', ''))
            host = target.hostname or ''
            # 只向源桶发送凭据。CDN 获取文件时使用源站提供的签名地址。
            if (not reported or target.scheme != 'https' or target.username or target.password
                    or not (host.endswith('.cdn.hf.co') or host.endswith('.xethub.hf.co'))):
                raise RangeUnavailable()
            return target.geturl()
    except requests.RequestException:
        raise TransferError('读取 Hugging Face 对象地址失败。') from None


def read_range(url, item, offset, size, guard, *, get=None, received=None):
    get = requests.get if get is None else get
    end = offset + size - 1
    guard()
    try:
        with get(url, headers={'Range': f'bytes={offset}-{end}', 'Accept-Encoding': 'identity'},
                          stream=True, allow_redirects=False, timeout=(8, 30)) as response:
            if response.status_code in (200, 405, 416, 501):
                raise RangeUnavailable()
            if response.status_code != 206:
                raise TransferError(f'读取 Hugging Face 文件分段失败（HTTP {response.status_code}）。')
            if response.headers.get('ETag', '').strip('"') != item['content_hash']:
                raise TransferError('源文件分段的内容标识与清单不一致。', retry=False)
            if response.headers.get('Content-Range') != f'bytes {offset}-{end}/{item["size"]}':
                raise TransferError('源文件返回的分段边界与请求不一致。')
            data = bytearray()
            for chunk in response.iter_content(256 * 1024):
                guard()
                if len(data) + len(chunk) > size:
                    raise TransferError('源文件分段超过清单声明的大小。')
                data.extend(chunk)
                if received is not None:
                    received(len(chunk))
            if len(data) != size:
                raise TransferError('源文件分段内容不完整。')
            return data
    except requests.RequestException:
        raise TransferError('读取 Hugging Face 文件分段中断。') from None


def verify_source(job, item, token, guard, *, received=None):
    size = item['size']
    url = resolve(job, item, token)
    if not size:
        # 零字节对象也检查源站身份，核验成功后无需请求媒体字节。
        return
    count = (size + PART - 1) // PART

    stop = Event()

    def read_lane(first):
        try:
            with requests.Session() as source:
                for index in range(first, count, RANGES_PER_OBJECT):
                    if stop.is_set():
                        break
                    offset = index * PART
                    read_range(url, item, offset, min(PART, size - offset), guard,
                               get=source.get, received=received)
        except Exception:
            # 一路失败后，另一路停止领取后续分片。
            stop.set()
            raise

    # 测试与正式传输采用相同的分段身份和长度校验，缓冲校验完即可回收。
    with ThreadPoolExecutor(max_workers=RANGES_PER_OBJECT) as pool:
        list(pool.map(read_lane, range(min(RANGES_PER_OBJECT, count))))
