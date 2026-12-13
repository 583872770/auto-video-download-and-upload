"""火山云 TOS 配置、对象连接和本地文件上传。"""
import re
from contextlib import closing


REGION = re.compile(r'(?:cn|ap|us|eu|me|sa|af)(?:-[a-z0-9]+)+')
BUCKET = re.compile(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]')
MIB = 2**20


def object_key(prefix, path):
    return f'{prefix}/{path}' if prefix else path


class TOSUploadError(RuntimeError):
    retryable = True


def validate_tos(config):
    config['tos_region'] = config['tos_region'].strip()
    config['tos_bucket'] = config['tos_bucket'].strip()
    config['tos_prefix'] = config['tos_prefix'].strip('/')
    if not REGION.fullmatch(config['tos_region']) or not BUCKET.fullmatch(config['tos_bucket']):
        raise ValueError('请填写有效的 TOS 地域和桶名。')
    prefix = config['tos_prefix']
    if len(prefix.encode('utf-8')) > 512 or '\\' in prefix or any(part in ('.', '..') for part in prefix.split('/')):
        raise ValueError('TOS 对象前缀不能包含 .、.. 或反斜杠，长度不能超过 512 字节。')
    if not config['tos_access_key_id'].strip() or not config['tos_access_key_secret'].strip():
        raise ValueError('请填写火山云 TOS Access Key 和 Secret Key。')


def open_tos(config):
    import tos
    from webapp.network_proxy import configure_requests, proxy_mapping

    region = config['tos_region']
    client = tos.TosClientV2(config['tos_access_key_id'], config['tos_access_key_secret'],
        f'tos-{region}.volces.com', region, security_token=config.get('tos_security_token') or None,
        enable_crc=True, connection_time=10, socket_timeout=30)
    if (proxies := proxy_mapping(config)) is not None:
        configure_requests(client.session, proxies)
        client.proxies = proxies
    return client


def write_file(client, bucket, key, path, size, *, metadata=None, content_type=None, guard=lambda: None, track=None):
    from tos.models2 import UploadedPart
    from webapp.tasks.datasets.cleanup import multipart

    guard()
    if size <= 32 * MIB:
        with path.open('rb') as stream:
            client.put_object(bucket, key, content=stream, content_length=size,
                              content_type=content_type, meta=metadata, forbid_overwrite=True)
        return
    upload_id = client.create_multipart_upload(bucket, key, meta=metadata, content_type=content_type).upload_id
    parts = []
    part_size = max(32 * MIB, (size + 9999) // 10000)
    with multipart(key, upload_id, lambda: client.abort_multipart_upload(bucket, key, upload_id), track):
        for number, offset in enumerate(range(0, size, part_size), start=1):
            guard()
            result = client.upload_part_from_file(bucket, key, upload_id, number, file_path=str(path),
                                                  part_size=min(size - offset, part_size), offset=offset)
            if result.hash_crc64_ecma is None:
                raise TOSUploadError('TOS 未返回分片校验值。')
            parts.append(UploadedPart(number, result.etag))
        guard()
        client.complete_multipart_upload(bucket, key, upload_id, parts, forbid_overwrite=True)


def head(client, bucket, key):
    from tos.exceptions import TosServerError
    try:
        return client.head_object(bucket, key)
    except TosServerError as error:
        if error.status_code != 404:
            raise
        return None


def publish(config, key, path, identity, content_type, guard):
    from tos.exceptions import TosError

    if len(key.encode('utf-8')) > 1024:
        raise TOSUploadError('TOS 对象键超过 1024 字节，请缩短对象前缀。')
    bucket, size = config['tos_bucket'], path.stat().st_size
    metadata = {'frameflow-artifact': identity}

    def verified(client):
        result = head(client, bucket, key)
        return result is not None and result.content_length == size and (result.meta or {}) == metadata

    try:
        with closing(open_tos(config)) as client:
            try:
                write_file(client, bucket, key, path, size, metadata=metadata, content_type=content_type, guard=guard)
            except TosError:
                # 服务端可能已经提交，对象身份和大小一致时可以继续登记。
                if verified(client):
                    return
                raise
            if not verified(client):
                raise TOSUploadError('TOS 上传后的对象校验失败，本地副本已保留。')
    except TosError as error:
        status = getattr(error, 'status_code', None)
        failure = TOSUploadError('TOS 上传失败，请检查地域、桶权限和网络。本地副本已保留。')
        failure.retryable = status not in (400, 401, 403, 404)
        raise failure from None
