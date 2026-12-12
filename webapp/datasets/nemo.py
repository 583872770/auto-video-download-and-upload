"""NemoArchive portal and directory sources for omics deliveries."""
import hashlib
from email.utils import parsedate_to_datetime
from html import unescape
import json
import re
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests
from urllib3.exceptions import HTTPError as StreamError

PORTAL = 'https://portal.nemoarchive.org'
DIRECTORY = 'https://data.nemoarchive.org/'
DELIVERY_DIRECTORY = 'nemoarchive/data.nemoarchive.org'
METADATA_FILE = 'metadatas.jsonl'
LEGACY_LAYOUT_ERROR = '此组学任务已按旧目录登记文件，请按方案二新建任务。'
PAGE_SIZE = 1000


class NemoError(Exception):
    def __init__(self, message, *, retry=True):
        super().__init__(message)
        self.retry = retry


def _request(url, **kwargs):
    try:
        response = requests.get(url, timeout=(10, 60), **kwargs)
        response.raise_for_status()
        return response
    except requests.RequestException as error:
        raise NemoError('NeMO 源站暂时无法访问。') from error


def _safe(value, limit=4096):
    return str(value or '')[:limit].replace('\\', '/')


def relative_path(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != urlsplit(DIRECTORY).netloc:
        raise NemoError('NeMO 文件缺少方案二目录路径。', retry=False)
    try:
        parts = [unquote(part, errors='strict') for part in parsed.path.removeprefix('/').split('/')]
    except UnicodeError as error:
        raise NemoError('NeMO 文件路径的编码无效。', retry=False) from error
    if any(part in ('', '.', '..') or '/' in part or chr(92) in part or
           any(ord(character) < 32 for character in part) for part in parts):
        raise NemoError('NeMO 文件路径包含无效的路径段。', retry=False)
    path = '/'.join(parts)
    if path == METADATA_FILE:
        raise NemoError('NeMO 源文件路径与交付清单冲突。', retry=False)
    return path


def legacy_layout(source_meta):
    return source_meta is not None and 'target_path' in json.loads(source_meta)


def _item(job, meta, url):
    size = meta.get('size')
    digest = str(meta.get('md5') or '').lower()
    if type(size) is not int or size < 0 or digest and not re.fullmatch(r'[0-9a-f]{32}', digest):
        raise NemoError('NeMO 清单缺少有效的文件大小或 MD5。', retry=False)
    path = relative_path(url)
    portal_urls = _source_urls(meta) if meta.get('gs_path') else None
    source_urls = portal_urls or [url]
    meta = {key: _safe(value) for key, value in meta.items()}
    meta.update(source_url=source_urls[-1], portal_candidate=bool(portal_urls),
                source_urls=source_urls, filename=path.rsplit('/', 1)[-1])
    return dict(job_id=job['id'], path_hash=hashlib.sha256(path.encode()).hexdigest(),
                path=path, content_hash=digest, size=size,
                content_type=meta.get('content_type') or None,
                source_meta=json.dumps(meta, ensure_ascii=False, sort_keys=True))


def merge_sources(previous, entry):
    first = previous['content_hash']
    second = entry['content_hash']
    meta = json.loads(previous['source_meta'])
    actual = meta.get('verified_md5')
    if (previous['path'] != entry['path'] or previous['size'] != entry['size']
            or (second and any(digest and digest != second for digest in (first, actual)))):
        raise NemoError(f"NeMO 两份清单对同一路径的文件大小或校验值不一致：{entry['path']}", retry=False)
    other = json.loads(entry['source_meta'])
    meta['source_urls'] = list(dict.fromkeys(meta['source_urls'] + other['source_urls']))
    meta['md5'] = first or second
    meta['last_modified'] = meta.get('last_modified') or other.get('last_modified', '')
    return dict(content_hash=meta['md5'], source_meta=json.dumps(meta, ensure_ascii=False))


def portal_page(job):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {}
    fields = ','.join(('file.file_id', 'file.name', 'file.file_access', 'file.format', 'file.size',
                       'file.md5', 'file.data_type', 'sample.modality', 'study.project_name', 'file.gs'))
    query = f'{PORTAL}/api/files?size={PAGE_SIZE}&fields={quote(fields)}&sort=file.file_id:asc'
    after = cursor.get('after', '')
    if after:
        filters = {'op': 'gt', 'content': {'field': 'file.file_id', 'value': after}}
        query += '&filters=' + quote(json.dumps(filters), safe='')
    payload = _request(query).json()['data']
    hits = payload.get('hits', [])
    total = payload['pagination']['total']
    if not hits and total:
        raise NemoError('NeMO Portal 返回了未完成的空清单页。')
    entries = []
    for row in hits:
        file_id = row.get('file.file_id')
        if not isinstance(file_id, str) or file_id <= after:
            raise NemoError('NeMO Portal 清单未按文件 ID 继续分页。')
        after = file_id
        meta = {
            'file_id': file_id, 'filename': row.get('file.name'),
            'access': row.get('file.file_access'), 'data_format': row.get('file.format'),
            'size': row.get('file.size'), 'md5': row.get('file.md5'),
            'data_type': row.get('file.data_type'), 'modality': row.get('sample.modality'),
            'project': row.get('study.project_name'), 'gs_path': row.get('file.gs'),
        }
        url = _source_url(meta)
        if url:
            entries.append(_item(job, meta, url))
    unmapped = cursor.get('unmapped', 0) + len(hits) - len(entries)
    return entries, json.dumps({'source': 'portal', 'after': after, 'unmapped': unmapped, 'done': len(hits) >= total})


def _source_url(meta):
    urls = _source_urls(meta)
    return urls[0] if urls else None


def _source_urls(meta):
    gs = str(meta.get('gs_path') or '')
    if not gs.startswith('gs://nemo-public/'):
        return None
    path = gs.removeprefix('gs://nemo-public/')
    if not path.startswith('biccn_unbundled/') or path.endswith('/'):
        return None
    directory_path = 'biccn/' + path.removeprefix('biccn_unbundled/')
    return [DIRECTORY + quote(directory_path, safe='/'),
            'https://storage.googleapis.com/nemo-public/' + quote(path, safe='/')]


def confirm_portal_path(item, guard):
    meta = json.loads(item['source_meta'])
    if not meta.get('portal_candidate'):
        return
    guard()
    try:
        with requests.head(meta['source_urls'][0], timeout=(10, 30), allow_redirects=True,
                           headers={'Accept-Encoding': 'identity'}) as response:
            if response.status_code in (403, 404, 410):
                raise NemoError(f'Portal 文件没有可确认的方案二原始路径（目录站 HTTP {response.status_code}）。',
                                retry=False)
            response.raise_for_status()
            if int(response.headers['Content-Length']) != item['size']:
                raise NemoError('Portal 文件和方案二候选路径的大小不一致。', retry=False)
            modified = response.headers.get('Last-Modified')
    except (requests.RequestException, KeyError, ValueError) as error:
        raise NemoError('暂时无法确认 Portal 文件的方案二原始路径。') from error
    meta['portal_candidate'] = False
    if modified:
        try:
            meta['last_modified'] = parsedate_to_datetime(modified).strftime('%Y-%m-%d %H:%M')
        except ValueError:
            pass
    item['source_meta'] = json.dumps(meta, ensure_ascii=False)


def directory_page(job):
    state = json.loads(job['cursor']) if job.get('cursor') else {'queue': [DIRECTORY]}
    queue = list(state.get('queue') or [DIRECTORY])
    if not queue:
        return [], None
    cursor = queue.pop(0)
    response = _request(cursor)
    entries = []
    seen = set(queue)
    directory_rows = re.findall(r'<tr[^>]*>(.*?)</tr>', response.text, flags=re.I | re.S)
    if not directory_rows:
        raise NemoError('data.nemoarchive.org 未返回目录索引。')
    for row in directory_rows:
        link = re.search(r'href=["\']([^"\']+)', row, flags=re.I)
        if not link:
            continue
        url = urljoin(cursor, unescape(link.group(1)))
        parsed = urlsplit(url)
        if (not url.startswith(cursor) or url == cursor or parsed.query or parsed.fragment or url in seen):
            continue
        seen.add(url)
        if url.endswith('/'):
            relative_path(url.rstrip('/'))
            queue.append(url)
            continue
        cells = re.findall(r'<td[^>]*align=["\']right["\'][^>]*>\s*([^<]*)', row, flags=re.I)
        size_text = unescape(cells[-1]).strip() if cells else ''
        modified = re.search(r'\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}', row)
        if size_text.isascii() and size_text.isdecimal():
            size = int(size_text)
        else:
            try:
                with requests.head(url, timeout=(10, 30), allow_redirects=True,
                                   headers={'Accept-Encoding': 'identity'}) as head:
                    head.raise_for_status()
                    size = int(head.headers['Content-Length'])
            except (requests.RequestException, KeyError, ValueError) as error:
                raise NemoError('data.nemoarchive.org 文件缺少可验证的大小。') from error
        entries.append(_item(job, {'size': size, 'last_modified': modified.group() if modified else ''}, url))
    return entries, json.dumps({'queue': queue}) if queue else None


def page(job):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {}
    if cursor.get('source') == 'portal':
        return portal_page(job)
    try:
        return directory_page(job)
    except NemoError as error:
        if cursor or not error.retry:
            raise
        return portal_page(job)


def read_range(item, offset, size, guard, received=None):
    url = json.loads(item['source_meta'])['source_url']
    end = offset + size - 1
    guard()
    try:
        with requests.get(url, headers={'Range': f'bytes={offset}-{end}', 'Accept-Encoding': 'identity'},
                          stream=True, timeout=(10, 60)) as response:
            if response.status_code != 206:
                raise NemoError(f'NeMO 文件不支持可靠的 HTTP Range（HTTP {response.status_code}）。')
            data = bytearray()
            for chunk in response.iter_content(256 * 1024):
                guard(); data.extend(chunk)
                if received: received(len(chunk))
            if len(data) != size:
                raise NemoError('NeMO 文件分段内容不完整。')
            return bytes(data)
    except requests.RequestException as error:
        raise NemoError('读取 NeMO 文件分段中断。') from error


def download(item, path, guard, received=None):
    meta = json.loads(item['source_meta'])
    expected = meta.get('md5')
    last_error = None
    for url in meta.get('source_urls') or [meta['source_url']]:
        digest = hashlib.md5(usedforsecurity=False)
        remaining = item['size']
        try:
            with requests.get(url, headers={'Accept-Encoding': 'identity'}, stream=True,
                              timeout=(10, 60)) as response:
                if response.status_code in (403, 404):
                    last_error = response.status_code
                    continue
                response.raise_for_status()
                with path.open('wb') as output:
                    for chunk in response.raw.stream(1024 * 1024, decode_content=False):
                        guard()
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise NemoError('NeMO 文件大小超出清单，已停止写入。', retry=False)
                        output.write(chunk)
                        digest.update(chunk)
                        if received:
                            received(len(chunk))
            actual = digest.hexdigest()
            if remaining or (expected and actual != expected):
                raise NemoError('NeMO 文件大小或 MD5 校验失败。', retry=False)
            item['verified_md5'] = actual
            return url
        except (requests.RequestException, StreamError) as error:
            last_error = error
        except NemoError as error:
            last_error = error
    if isinstance(last_error, NemoError):
        raise last_error
    raise NemoError('读取 NeMO 文件失败。') from (last_error if isinstance(last_error, Exception) else None)
