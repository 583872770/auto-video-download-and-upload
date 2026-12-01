from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from urllib.parse import quote, urlsplit

import requests

from webapp.datasets.io import HF, MIB, TransferError, object_key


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


def transfer_oss(bucket, key, job, item, token, guard, headers, *, received=None):
    size = item['size']
    part_size = max(PART, (size + MAX_PARTS - 1) // MAX_PARTS)
    if part_size > MAX_PART:
        raise RangeUnavailable()
    url = resolve(job, item, token) if size else None
    if size <= PART:
        data = bytes(read_range(url, item, 0, size, guard, received=received)) if size else b''
        guard()
        bucket.put_object(key, data, headers=headers)
        return

    # 按文件并行，单个 OSS 对象只保留一个分片，源站与目标均复用连接。
    with requests.Session() as source:
        def read(offset, length):
            return bytes(read_range(url, item, offset, length, guard, get=source.get, received=received))

        upload_oss_parts(bucket, key, size, part_size, read, guard, headers)


def upload_oss_parts(bucket, key, size, part_size, read, guard, headers):
    from oss2.models import PartInfo

    guard()
    upload_id = bucket.init_multipart_upload(key, headers=headers).upload_id
    complete = False
    try:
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
        complete = True
    finally:
        if not complete:
            try:
                bucket.abort_multipart_upload(key, upload_id)
            except Exception:
                # 连接断开时由 OSS 的未完成分片生命周期规则兜底。
                pass


def transfer(client, job, item, token, guard, open_client, *, received=None):
    from tos.exceptions import TosClientError
    from tos.models2 import UploadedPart

    size = item['size']
    part_size = max(PART, (size + MAX_PARTS - 1) // MAX_PARTS)
    if part_size > MAX_PART:
        raise RangeUnavailable()
    url = resolve(job, item, token) if size else None
    bucket, key = job['bucket'], object_key(job, item['path'])
    options = dict(meta={'hf-xet-hash': item['content_hash']}, content_type=item['content_type'])
    if size <= PART:
        data = bytes(read_range(url, item, 0, size, guard, received=received)) if size else b''
        guard()
        try:
            client.put_object(bucket, key, content=data, content_length=size, forbid_overwrite=True, **options)
        except TosClientError as error:
            if error.message.startswith('Check CRC failed'):
                raise TransferError('目标对象 CRC 校验失败，请检查目标对象后重试。', retry=False) from None
            raise
        return

    upload = client.create_multipart_upload(bucket, key, **options)

    stop = Event()
    count = (size + part_size - 1) // part_size

    def upload_ranges(first):
        results = []
        try:
            with closing(open_client()) as part_client, requests.Session() as source:
                for number in range(first, count + 1, RANGES_PER_OBJECT):
                    if stop.is_set():
                        break
                    offset = (number - 1) * part_size
                    length = min(size - offset, part_size)
                    data = bytes(read_range(url, item, offset, length, guard, get=source.get, received=received))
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

    completed = False
    try:
        # 每路复用源站与目标连接。每路只持有一个分片，上传慢时自然限制读取。
        with ThreadPoolExecutor(max_workers=RANGES_PER_OBJECT) as pool:
            parts = [part for lane in pool.map(upload_ranges, range(1, RANGES_PER_OBJECT + 1)) for part in lane]
        parts.sort(key=lambda item: item.part_number)
        guard()
        client.complete_multipart_upload(bucket, key, upload.upload_id, parts, forbid_overwrite=True)
        completed = True
    finally:
        if not completed:
            try:
                client.abort_multipart_upload(bucket, key, upload.upload_id)
            except Exception:
                # 客户端被强制退出时，由 TOS 的未完成上传生命周期规则回收。
                pass

