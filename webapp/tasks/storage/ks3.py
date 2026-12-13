"""金山云 KS3 对象上传、校验和读取。"""
from base64 import b64encode
from contextlib import closing
from functools import partial
import hashlib
from io import BufferedReader, RawIOBase
import re
from urllib.parse import urlsplit

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import Session


PART_SIZE = 8 * 2**20
MAX_PARTS = 10000


class KS3UploadError(RuntimeError):
    def __init__(self, message, *, status_code=None, retryable=True):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def validate_ks3(config):
    endpoint = config['ks3_endpoint'].strip().rstrip('/')
    endpoint = endpoint if '://' in endpoint else 'https://' + endpoint
    target = urlsplit(endpoint)
    if (target.scheme != 'https' or target.path or target.query or target.fragment
            or not re.fullmatch(r'ks3-[a-z0-9-]+\.(?:ksyuncs|ksyun)\.com', target.netloc.lower())):
        raise ValueError('请填写金山云 KS3 的 HTTPS 地域 Endpoint，例如 ks3-cn-beijing.ksyuncs.com。')
    region = config['ks3_region'].strip().upper()
    bucket = config['ks3_bucket'].strip()
    prefix = config['ks3_prefix'].strip('/')
    if (not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{0,63}', region)
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket) or bucket.startswith('kss')):
        raise ValueError('请填写有效的 KS3 地域英文名和 Bucket 名称。')
    if len(prefix.encode('utf-8')) > 512 or '\\' in prefix or any(part in ('.', '..') for part in prefix.split('/')):
        raise ValueError('KS3 对象前缀不能包含 .、.. 或反斜杠，长度不能超过 512 字节。')
    if not all(config[key].strip() for key in ('ks3_access_key_id', 'ks3_access_key_secret')):
        raise ValueError('请填写金山云 KS3 Access Key ID 和 Secret Access Key。')
    config.update(ks3_endpoint='https://' + target.netloc.lower(), ks3_region=region,
                  ks3_bucket=bucket, ks3_prefix=prefix)


def upload_headers(params, *, overwrite=False, **_):
    headers = params['headers']
    for name in tuple(headers):
        if name.lower().startswith('x-amz-meta-'):
            headers['x-kss-meta-' + name[11:]] = headers.pop(name)
    if not overwrite:
        headers['x-kss-forbid-overwrite'] = 'true'


def open_ks3(config, *, overwrite=False):
    from webapp.network_proxy import proxy_mapping

    region = config['ks3_region']
    client = Session().create_client('s3', endpoint_url=config['ks3_endpoint'], region_name=region.replace('_', '-'),
        aws_access_key_id=config['ks3_access_key_id'], aws_secret_access_key=config['ks3_access_key_secret'],
        config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual', 'payload_signing_enabled': False},
            request_checksum_calculation='when_required', response_checksum_validation='when_required',
            connect_timeout=8, read_timeout=30, retries={'mode': 'standard', 'total_max_attempts': 3},
            ignore_configured_endpoint_urls=True, proxies=proxy_mapping(config)))
    if '_' in region:
        def sign_with_ks3_region(request, **_):
            request.context.setdefault('signing', {})['region'] = region

        client.meta.events.register('before-sign.s3', sign_with_ks3_region)
    for operation in ('PutObject', 'CreateMultipartUpload', 'CompleteMultipartUpload'):
        client.meta.events.register('before-call.s3.' + operation, partial(upload_headers, overwrite=overwrite))
    return client


def status(error):
    return error.response.get('ResponseMetadata', {}).get('HTTPStatusCode')


def head(client, bucket, key):
    try:
        return client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if status(error) != 404:
            raise
        return None


def abort_upload(client, bucket, key, upload_id):
    try:
        client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
    except ClientError as error:
        if error.response.get('Error', {}).get('Code') != 'NoSuchUpload':
            raise


class FilePart(RawIOBase):
    def __init__(self, source, offset, size):
        self.source = source
        self.offset = offset
        self.size = size
        self.position = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        position = offset + (self.position if whence == 1 else self.size if whence == 2 else 0)
        if not 0 <= position <= self.size:
            raise ValueError('KS3 分片读取位置超出范围。')
        self.position = position
        return position

    def readinto(self, buffer):
        self.source.seek(self.offset + self.position)
        count = self.source.readinto(memoryview(buffer)[:self.size - self.position])
        if not count and self.position < self.size and buffer:
            raise OSError('KS3 上传文件在读取期间被截断。')
        self.position += count
        return count


def part_size(size):
    return max(PART_SIZE, (size + MAX_PARTS - 1) // MAX_PARTS)


def content_md5(body, guard):
    digest = hashlib.md5(usedforsecurity=False)
    if isinstance(body, (bytes, bytearray)):
        digest.update(body)
    else:
        while chunk := body.read(1024 * 1024):
            guard()
            digest.update(chunk)
        body.seek(0)
    return b64encode(digest.digest()).decode('ascii')


def write_object(client, bucket, key, size, read, guard, metadata, content_type, *, track=None):
    from webapp.tasks.datasets.cleanup import multipart

    target = dict(Bucket=bucket, Key=key)
    options = dict(Metadata=metadata)
    if content_type:
        options['ContentType'] = content_type
    guard()
    if size <= PART_SIZE:
        body = read(0, size)
        digest = content_md5(body, guard)
        guard()
        client.put_object(**target, **options, Body=body, ContentLength=size, ContentMD5=digest)
        return
    length = part_size(size)
    if length > 5 * 10**9:
        raise KS3UploadError('文件超过 KS3 支持的分片尺寸。', retryable=False)
    upload = client.create_multipart_upload(**target, **options)['UploadId']
    with multipart(key, upload, lambda: abort_upload(client, bucket, key, upload), track):
        parts = []
        for number, offset in enumerate(range(0, size, length), 1):
            guard()
            amount = min(length, size - offset)
            body = read(offset, amount)
            digest = content_md5(body, guard)
            guard()
            result = client.upload_part(**target, UploadId=upload, PartNumber=number,
                                        Body=body, ContentLength=amount, ContentMD5=digest)
            parts.append(dict(ETag=result['ETag'], PartNumber=number))
            del body
        guard()
        client.complete_multipart_upload(**target, UploadId=upload, MultipartUpload={'Parts': parts})


def write_file(client, bucket, key, path, size, guard, metadata, content_type, *, track=None):
    with path.open('rb', buffering=0) as source:
        def read(offset, length):
            return BufferedReader(FilePart(source, offset, length))

        write_object(client, bucket, key, size, read, guard, metadata, content_type, track=track)


def checked_publish(client, bucket, key, size, metadata, write, *, on_error=None):
    if not key or len(key.encode('utf-8')) > 1024 or any(marker in key for marker in ('@base@', '@style@')):
        raise KS3UploadError('KS3 对象键无效或超过 1024 字节，请检查对象前缀和文件路径。', retryable=False)

    def verified():
        result = head(client, bucket, key)
        if result is None:
            return False
        headers = result.get('ResponseMetadata', {}).get('HTTPHeaders', {})
        if result['ContentLength'] == size and all(
            headers.get('x-kss-meta-' + name, result.get('Metadata', {}).get(name)) == value
            for name, value in metadata.items()
        ):
            return result
        raise KS3UploadError('金山云 KS3 已有同名文件，文件标识或大小不一致。', retryable=False)

    try:
        if result := verified():
            return result
        try:
            write()
        except (ClientError, BotoCoreError) as error:
            if result := verified():
                if on_error:
                    on_error(error)
                return result
            raise
        if not (result := verified()):
            raise KS3UploadError('金山云 KS3 上传后未找到目标文件。')
        return result
    except ClientError as error:
        if on_error:
            on_error(error)
        code = status(error)
        raise KS3UploadError('金山云 KS3 上传或校验失败，请检查 Endpoint、地域、桶权限和网络。',
                             status_code=code, retryable=code not in (400, 401, 403, 404, 409, 412, 413)) from None
    except BotoCoreError as error:
        if on_error:
            on_error(error)
        raise KS3UploadError('金山云 KS3 连接失败，请检查网络。') from None


def publish(config, key, path, identity, content_type, guard):
    bucket = config['ks3_bucket']
    size = path.stat().st_size
    metadata = {'frameflow-artifact': identity}
    with closing(open_ks3(config)) as client:
        checked_publish(client, bucket, key, size, metadata,
            lambda: write_file(client, bucket, key, path, size, guard, metadata, content_type))
