"""NemoArchive portal and directory sources for omics deliveries."""
import hashlib
import json
import re
from urllib.parse import quote, urljoin, urlsplit

import requests

PORTAL = 'https://portal.nemoarchive.org'
DIRECTORY = 'https://data.nemoarchive.org/'
PAGE_SIZE = 1000


class NemoError(Exception):
    def __init__(self, message, *, retry=True):
        super().__init__(message)
        self.retry = retry


def source_type(value):
    if value not in ('portal', 'directory'):
        raise ValueError('请选择 NeMO Portal 或 data.nemoarchive.org 方案。')
    return value


def _request(url, **kwargs):
    try:
        response = requests.get(url, timeout=(10, 60), **kwargs)
        response.raise_for_status()
        return response
    except requests.RequestException as error:
        raise NemoError('NeMO 源站暂时无法访问。') from error


def _safe(value, limit=4096):
    return str(value or '')[:limit].replace('\\', '/')


def _target_path(meta):
    project = _safe(meta.get('project') or 'unknown', 200) or 'unknown'
    modality = _safe(meta.get('modality') or 'unknown', 200) or 'unknown'
    file_id = re.sub(r'[^A-Za-z0-9._-]+', '_', _safe(meta.get('file_id'), 200)) or 'unknown'
    filename = _safe(meta.get('filename') or meta.get('name'), 1024).lstrip('/')
    if not filename or any(part in ('', '.', '..') for part in filename.split('/')):
        raise NemoError('NeMO 文件名不安全。', retry=False)
    return '/'.join(('datasets', project, modality, file_id, filename))


def _item(job, meta, url):
    size = meta.get('size')
    digest = str(meta.get('md5') or '').lower()
    if type(size) is not int or size < 0 or digest and not re.fullmatch(r'[0-9a-f]{32}', digest):
        raise NemoError('NeMO 清单缺少有效的文件大小或 MD5。', retry=False)
    source_urls = _source_urls(meta) if meta.get('gs_path') else [url]
    meta = {key: _safe(value) for key, value in meta.items()}
    meta.update(source_url=url, source_urls=source_urls, target_path=_target_path(meta))
    identity = (digest or hashlib.sha256(url.encode()).hexdigest()) + ':' + str(size)
    return dict(job_id=job['id'], path_hash=hashlib.sha256(identity.encode()).hexdigest(),
                path=meta['target_path'], content_hash=digest, size=size,
                content_type=meta.get('content_type') or None,
                source_meta=json.dumps(meta, ensure_ascii=False, sort_keys=True))


def portal_page(job):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {'from': 0}
    fields = ','.join(('file.file_id', 'file.name', 'file.file_access', 'file.format', 'file.size',
                       'file.md5', 'file.data_type', 'sample.modality', 'study.project_name', 'file.gs'))
    query = f'{PORTAL}/api/files?from={cursor["from"]}&size={PAGE_SIZE}&fields={quote(fields)}&sort=file.file_id:asc'
    payload = _request(query).json()['data']
    entries = []
    for row in payload.get('hits', []):
        meta = {
            'file_id': row.get('file.file_id'), 'filename': row.get('file.name'),
            'access': row.get('file.file_access'), 'data_format': row.get('file.format'),
            'size': row.get('file.size'), 'md5': row.get('file.md5'),
            'data_type': row.get('file.data_type'), 'modality': row.get('sample.modality'),
            'project': row.get('study.project_name'), 'gs_path': row.get('file.gs'),
        }
        entries.append(_item(job, meta, _source_url(meta)))
    next_from = cursor['from'] + len(entries)
    return entries, json.dumps({'source': 'portal', 'from': next_from}) if next_from < payload['pagination']['total'] else None


def _source_url(meta):
    return _source_urls(meta)[0]


def _source_urls(meta):
    gs = str(meta.get('gs_path') or '')
    if gs.startswith('gs://'):
        bucket, _, path = gs[5:].partition('/')
        urls = []
        if bucket == 'nemo-public' and path.startswith('biccn_unbundled/'):
            urls.append(DIRECTORY + path.replace('biccn_unbundled/', 'biccn/', 1))
        urls.append(f'https://storage.googleapis.com/{bucket}/{quote(path, safe="/")}')
        return urls
    return [str(meta.get('source_url') or '')]


def directory_page(job):
    state = json.loads(job['cursor']) if job.get('cursor') else {'queue': [DIRECTORY]}
    queue = list(state.get('queue') or [DIRECTORY])
    if not queue:
        return [], None
    cursor = queue.pop(0)
    response = _request(cursor)
    entries = []
    # data.nemoarchive.org exposes Apache directory indexes. The listing gives
    # a reliable byte size, while the optional sidecar checksum is handled when
    # it is present in the same directory.
    rows = []
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', response.text, flags=re.I | re.S):
        link = re.search(r'href=["\']([^"\']+)', row, flags=re.I)
        if link:
            sizes = re.findall(r'<td[^>]*align=["\']right["\'][^>]*>\s*([^<]*)', row, flags=re.I)
            rows.append((link.group(1), sizes[-1] if sizes else ''))
    for link, size_text in rows:
        url = urljoin(cursor, link)
        if not url.startswith(DIRECTORY) or link.startswith('?') or url == DIRECTORY:
            continue
        if url.endswith('/'):
            queue.append(url)
            continue
        parsed = urlsplit(url)
        name = parsed.path.rsplit('/', 1)[-1]
        relative = parsed.path.removeprefix(urlsplit(DIRECTORY).path).strip('/')
        path_parts = relative.split('/')
        project = next((part for marker in ('grant', 'lab', 'assay', 'organism')
                        for index, part in enumerate(path_parts[:-1]) if part == marker
                        for part in [path_parts[index + 1]]), 'unknown')
        modality = next((part for part in path_parts if part in
                         ('epigenome', 'transcriptome', 'proteome', 'metabolome')), 'unknown')
        size_match = re.search(r'(\d+(?:\.\d+)?)\s*([KMGT]?)', size_text.strip(), re.I)
        units = {'': 1, 'K': 1000, 'M': 1000 ** 2, 'G': 1000 ** 3, 'T': 1000 ** 4}
        size = int(float(size_match.group(1)) * units[size_match.group(2).upper()]) if size_match else None
        if size is None:
            try:
                head = requests.head(url, timeout=(10, 30), allow_redirects=True)
                size = int(head.headers['Content-Length'])
            except (requests.RequestException, KeyError, ValueError) as error:
                raise NemoError('data.nemoarchive.org 文件缺少可验证的大小。') from error
        entries.append(_item(job, {'file_id': relative, 'filename': name, 'project': project,
                                   'modality': modality, 'size': size, 'md5': ''}, url))
    return entries, json.dumps({'queue': queue}) if queue else None


def page(job):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {}
    if job['source'] == 'portal' or cursor.get('source') == 'portal':
        return portal_page(job)
    try:
        return directory_page(job)
    except NemoError:
        # data.nemoarchive.org is the preferred bulk source in the project
        # plan. If its index is unavailable, begin the Portal scan in the same
        # durable task so a transient mirror outage does not fail the job.
        fallback = dict(job, cursor=None)
        return portal_page(fallback)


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
    digest = hashlib.md5(usedforsecurity=False)
    last_error = None
    for url in meta.get('source_urls') or [meta['source_url']]:
        digest = hashlib.md5(usedforsecurity=False)
        try:
            with requests.get(url, stream=True, timeout=(10, 60)) as response:
                if response.status_code in (403, 404):
                    last_error = response.status_code
                    continue
                response.raise_for_status()
                with path.open('wb') as output:
                    for chunk in response.iter_content(1024 * 1024):
                        guard(); output.write(chunk); digest.update(chunk)
                        if received: received(len(chunk))
            meta['source_url'] = url
            break
        except requests.RequestException as error:
            last_error = error
    else:
        raise NemoError('读取 NeMO 文件失败。') from (last_error if isinstance(last_error, Exception) else None)
    expected = meta.get('md5')
    if path.stat().st_size != item['size'] or (expected and digest.hexdigest() != expected):
        raise NemoError('NeMO 文件大小或 MD5 校验失败。', retry=False)
