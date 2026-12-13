"""Stream executor-owned files without exposing its node credentials."""
from contextlib import closing, contextmanager
from flask import Response, request, stream_with_context
import requests


@contextmanager
def cloud_client(config):
    mode = config['storage_mode']
    if mode == 'oss':
        from webapp.tasks.storage.oss import OSSStorage
        yield OSSStorage(config).bucket
    else:
        if mode == 'ks3':
            from webapp.tasks.storage.ks3 import open_ks3 as open_client
        else:
            from webapp.tasks.storage.tos import open_tos as open_client
        with closing(open_client(config)) as client:
            yield client


def cloud_object_size(config, key):
    with cloud_client(config) as client:
        mode = config['storage_mode']
        if mode == 'oss':
            return client.head_object(key).content_length
        if mode == 'ks3':
            from webapp.tasks.storage.ks3 import head
            result = head(client, config['ks3_bucket'], key)
            return result['ContentLength'] if result is not None else None
        from webapp.tasks.storage.tos import head
        result = head(client, config['tos_bucket'], key)
        return result.content_length if result else None


def cloud_target(config, key):
    mode = config['storage_mode']
    location = config['tos_region'] if mode == 'tos' else config[mode + '_endpoint']
    return (mode, location, config[mode + '_bucket'], key)


def delete_cloud_object(config, key):
    with cloud_client(config) as client:
        mode = config['storage_mode']
        if mode == 'oss':
            client.delete_object(key)
            exists = client.object_exists(key)
        elif mode == 'ks3':
            from webapp.tasks.storage.ks3 import head
            bucket = config['ks3_bucket']
            client.delete_object(Bucket=bucket, Key=key)
            exists = head(client, bucket, key) is not None
        else:
            from webapp.tasks.storage.tos import head
            bucket = config['tos_bucket']
            client.delete_object(bucket, key)
            exists = head(client, bucket, key) is not None
        if exists:
            raise RuntimeError('云端交付文件仍存在')


def content_type(path):
    from pathlib import Path
    import mimetypes
    return {'.webp': 'image/webp', '.json': 'application/json', '.vtt': 'text/vtt',
            '.srt': 'text/plain', '.m4a': 'audio/mp4', '.mp4': 'video/mp4',
            '.webm': 'video/webm', '.mkv': 'video/x-matroska'}.get(
                Path(path).suffix.lower()) or mimetypes.guess_type(str(path))[0] or 'application/octet-stream'


def remote_content(fleet, identity):
    row = fleet.resolve_target(identity)
    session = requests.Session();session.trust_env = False
    headers = {'Authorization': 'Bearer ' + row['token']}
    for key in ('Range', 'If-Range', 'If-None-Match'):
        if key in request.headers:
            headers[key] = request.headers[key]
    try:
        response = session.request(request.method, row['url'] + request.full_path.rstrip('?'), headers=headers,
                               stream=True, allow_redirects=False, timeout=(5, 45))
    except requests.RequestException:
        session.close()
        raise ValueError('交付实例暂时无法连接，请检查实例状态。') from None
    if response.status_code not in (200, 206, 304, 404, 416):
        response.close();session.close()
        raise ValueError('交付实例拒绝文件请求，请检查版本和认证。')
    def content():
        try:
            yield from response.iter_content(1024 * 1024)
        finally:
            response.close();session.close()
    allowed = ('Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges', 'Content-Disposition', 'ETag', 'Last-Modified')
    result = Response([] if request.method == 'HEAD' else stream_with_context(content()), status=response.status_code,
                      headers={key: response.headers[key] for key in allowed if key in response.headers})
    def close():
        response.close();session.close()
    result.call_on_close(close)
    if request.method == 'HEAD':
        close()
    return result
