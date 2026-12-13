"""读取 NeMOArchive 门户和文件目录，校验下载大小及 MD5。"""
import hashlib
import math
import time
from contextvars import ContextVar
from decimal import Decimal
from email.utils import parsedate_to_datetime
from html import unescape
import json
import re
from threading import Lock
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests
from urllib3.exceptions import HTTPError as StreamError

from webapp.config.schema import SETTINGS
from webapp.disk_budget import DiskPressure
from webapp.network_proxy import current_proxy, fetch_source, source_response
from webapp.tasks.datasets.errors import TransferError, retry_after_seconds, source_http_error, source_network_error
from webapp.tasks.datasets.external_log import record_failure, record_request

PORTAL = 'https://portal.nemoarchive.org'
DIRECTORY = 'https://data.nemoarchive.org/'
BROWSER_HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'),
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
}
DELIVERY_DIRECTORY = 'nemoarchive/data.nemoarchive.org'
METADATA_FILE = 'metadatas.jsonl'
LEGACY_LAYOUT_ERROR = '此组学任务已按旧目录登记文件，请按方案二新建任务。'
PAGE_SIZE = 1000
REQUEST_INTERVAL = SETTINGS['nemo_request_interval_seconds']
MAX_REQUEST_INTERVAL = REQUEST_INTERVAL.limits[1]


class NemoError(TransferError):
    pass


class NemoRateLimited(NemoError):
    pass


source_pacing = ContextVar('nemo_source_pacing', default=None)


class SourcePacing:
    def __init__(self):
        self.lock = Lock()
        self.interval = REQUEST_INTERVAL.default
        self.last_request = {}
        self.cooldowns = {}
        self.backoff = {}
        self.relax_after = {}

    def configure(self, interval):
        with self.lock:
            # 等待中的线程按最近一次发起时间重算间隔，保存配置时保留源站冷却。
            self.interval = interval

    def directory_waiting(self):
        with self.lock:
            return self.cooldowns.get(urlsplit(DIRECTORY).hostname, 0) > time.monotonic()

    def wait(self, url, operation, guard=None):
        host = urlsplit(url).hostname
        while True:
            if guard:
                guard()
            with self.lock:
                now = time.monotonic()
                cooldown = math.ceil(self.cooldowns.get(host, 0) - now)
                if cooldown > 0:
                    raise NemoRateLimited(f'NeMO 源站限流等待中（{operation}）。', retry_after=cooldown)
                factor = self.backoff.get(host, 1)
                interval = min(MAX_REQUEST_INTERVAL, self.interval * factor)
                remaining = self.last_request.get(host, -math.inf) + interval - now
                if remaining <= 0:
                    # 稳定运行后逐步缩短请求间隔，避免一次限流长期压低吞吐。
                    if factor > 1 and now >= self.relax_after[host]:
                        self.backoff[host] = factor // 2
                        self.relax_after[host] = now + 300
                    self.last_request[host] = now
                    return
            time.sleep(min(remaining, 0.25))

    def limit(self, url, delay):
        host = urlsplit(url).hostname
        with self.lock:
            now = time.monotonic()
            previous = self.cooldowns.get(host, 0)
            if previous <= now:
                self.backoff[host] = min(8, 2 * self.backoff.get(host, 1))
            self.cooldowns[host] = max(previous, now + delay)
            self.relax_after[host] = self.cooldowns[host] + 300


def _wait(url, operation, guard=None):
    pacing = source_pacing.get()
    if pacing is not None:
        pacing.wait(url, operation, guard)


def _elapsed_ms(started):
    return round((time.monotonic() - started) * 1000)


def _start_file_request(operation, request, timeout, guard, *, diagnostics=None):
    waiting_since = time.monotonic()
    try:
        _wait(request['url'], operation, guard)
    except NemoRateLimited as error:
        record_failure(f'{operation}：源站冷却中，未发出请求', error, **request, include_message=True,
                       diagnostics={**(diagnostics or {}), '剩余冷却（秒）': error.retry_after})
        raise
    proxy = current_proxy.get()
    record_request(f'{operation}：发起请求', **request, diagnostics={
        **(diagnostics or {}), '请求排队（毫秒）': _elapsed_ms(waiting_since),
        '连接超时（秒）': timeout[0], '读取超时（秒）': timeout[1],
        '网络路径': '使用实例代理' if proxy else '直连' if proxy == '' else '使用进程网络配置',
    })
    return time.monotonic()


def _http_error(response, url, operation):
    if response.status_code == 429:
        delay = retry_after_seconds(response) or 45
        pacing = source_pacing.get()
        if pacing is not None:
            pacing.limit(url, delay)
        return NemoRateLimited(f'NeMO 源站请求过于频繁（HTTP 429，{operation}）。', retry_after=delay)
    return source_http_error('NeMO 源站', response, access_hint='请检查该资源是否公开',
                             missing_hint='请核对源站清单', error_type=NemoError)


def _source_headers(url, *, identity=False):
    headers = BROWSER_HEADERS.copy() if url.startswith(DIRECTORY) else {}
    if identity:
        # 文件大小和 MD5 按源文件字节校验，文件请求要求使用原始编码。
        headers['Accept-Encoding'] = 'identity'
    return headers


def _request(url, *, guard=None):
    operation = '读取目录列表' if url.startswith(DIRECTORY) else '读取 Portal 清单'
    _wait(url, operation, guard)
    try:
        response = fetch_source(requests.get, url, timeout=(10, 60), headers=_source_headers(url))
    except requests.RequestException as error:
        raise source_network_error('NeMO 源站', error, error_type=NemoError) from error
    if response.status_code == 200:
        return response
    with response:
        raise _http_error(response, url, operation)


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


def _item(job, meta, url, *, size_estimated=False):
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
    if size_estimated:
        meta['size_estimated'] = True
    return dict(job_id=job['id'], path_hash=hashlib.sha256(path.encode()).hexdigest(),
                path=path, content_hash=digest, size=size,
                content_type=meta.get('content_type') or None,
                source_meta=json.dumps(meta, ensure_ascii=False, sort_keys=True))


def merge_sources(previous, entry):
    first = previous['content_hash']
    second = entry['content_hash']
    meta = json.loads(previous['source_meta'])
    other = json.loads(entry['source_meta'])
    actual = meta.get('verified_md5')
    first_exact = not meta.get('size_estimated')
    second_exact = not other.get('size_estimated')
    if (previous['path'] != entry['path'] or (first_exact and second_exact and previous['size'] != entry['size'])
            or (second and any(digest and digest != second for digest in (first, actual)))):
        raise NemoError(f"NeMO 两份清单对同一路径的文件大小或校验值不一致：{entry['path']}", retry=False)
    size = previous['size']
    if not first_exact and second_exact:
        size = entry['size']
        meta.pop('size_estimated')
        meta['size'] = str(size)
    meta['source_urls'] = list(dict.fromkeys(meta['source_urls'] + other['source_urls']))
    meta['md5'] = first or second
    meta['last_modified'] = meta.get('last_modified') or other.get('last_modified', '')
    return dict(size=size, content_hash=meta['md5'], source_meta=json.dumps(meta, ensure_ascii=False))


def portal_page(job, *, guard=None):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {}
    fields = ','.join(('file.file_id', 'file.name', 'file.file_access', 'file.format', 'file.size',
                       'file.md5', 'file.data_type', 'sample.modality', 'study.project_name', 'file.gs'))
    query = f'{PORTAL}/api/files?size={PAGE_SIZE}&fields={quote(fields)}&sort=file.file_id:asc'
    after = cursor.get('after', '')
    if after:
        filters = {'op': 'gt', 'content': {'field': 'file.file_id', 'value': after}}
        query += '&filters=' + quote(json.dumps(filters), safe='')
    payload = _request(query, guard=guard).json()['data']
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


def _decimal_size(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,19}', value):
        size = int(value)
        if size <= 2**63 - 1:
            return size
    return None


def _directory_estimate(value):
    match = re.fullmatch(r'([0-9]{1,12}(?:\.[0-9]{1,4})?)\s*([KMGTPE])', value, flags=re.I)
    if not match:
        return 0
    amount, unit = match.groups()
    return min(2**63 - 1, int(Decimal(amount) * 1024 ** ('KMGTPE'.index(unit.upper()) + 1)))


def _probe_http_error(response, url, operation, portal):
    if portal and response.status_code in (401, 403, 404, 410):
        return NemoError(f'Portal 文件没有可确认的方案二原始路径（目录站 HTTP {response.status_code}），'
                         '请核对原始文件是否公开且仍在目录中。', retry=False)
    return _http_error(response, url, operation)


def _probe_size(url, guard=None, *, portal=False):
    stage = '核对 Portal 原始路径' if portal else '探测目录文件大小'
    operation = f'NeMO {stage}'
    headers = _source_headers(url, identity=True)
    timeout = (10, 30)
    if guard:
        guard()
    request = dict(url=url, method='HEAD', headers=headers)
    started = _start_file_request(operation, request, timeout, guard)
    try:
        with source_response(requests.head, url, timeout=timeout, allow_redirects=True, headers=headers) as response:
            timing = {'响应头耗时（毫秒）': _elapsed_ms(started)}
            if response.status_code == 200:
                size = _decimal_size(response.headers.get('Content-Length'))
                if size is not None:
                    record_request(operation, response=response, **request,
                                   diagnostics={**timing, '确认大小（字节）': size})
                    return size, response.headers.get('Last-Modified')
            record_failure(operation + '：HEAD 未取得文件大小', response=response, **request, diagnostics=timing)
            if response.status_code in (401, 404, 410):
                raise _probe_http_error(response, url, stage, portal)
            if response.status_code == 429 or (response.status_code == 503 and retry_after_seconds(response)):
                raise _http_error(response, url, stage)
    except requests.exceptions.SSLError as error:
        record_failure(operation + '失败', error, **request, diagnostics={'请求耗时（毫秒）': _elapsed_ms(started)})
        raise source_network_error('NeMO 源站', error, error_type=NemoError) from error
    except requests.RequestException as error:
        record_failure(operation + '失败', error, **request, diagnostics={'请求耗时（毫秒）': _elapsed_ms(started)})

    # 核对 Portal 映射时，HEAD 不可用才用首字节响应确认目录站文件。
    if guard:
        guard()
    headers = {**headers, 'Range': 'bytes=0-0'}
    request = dict(url=url, method='GET', headers=headers)
    started = _start_file_request(operation, request, timeout, guard, diagnostics={'探测方式': 'HEAD 未确认大小，读取首字节'})
    try:
        with source_response(requests.get, url, timeout=timeout, stream=True, headers=headers) as response:
            timing = {'响应头耗时（毫秒）': _elapsed_ms(started)}
            range_header = response.headers.get('Content-Range', '')
            size = None
            if response.status_code == 206:
                match = re.fullmatch(r'bytes 0-0/([0-9]+)', range_header, flags=re.I)
                size = _decimal_size(match[1]) if match else None
                size = size or None
            elif response.status_code == 200 and not range_header:
                size = _decimal_size(response.headers.get('Content-Length'))
            elif response.status_code == 416 and range_header.lower() == 'bytes */0':
                size = 0
            if size is not None:
                record_request(operation, response=response, **request,
                               diagnostics={**timing, '确认大小（字节）': size})
                return size, response.headers.get('Last-Modified')
            record_failure(operation + '失败', response=response, **request, diagnostics=timing)
            if response.status_code not in (200, 206, 416):
                raise _probe_http_error(response, url, stage, portal)
            raise NemoError(f'NeMO 目录站未返回可核验的文件大小（HTTP {response.status_code}）。')
    except requests.RequestException as error:
        record_failure(operation + '失败', error, **request, diagnostics={'请求耗时（毫秒）': _elapsed_ms(started)})
        raise source_network_error('NeMO 源站', error, error_type=NemoError) from error


def confirm_portal_path(item, guard):
    meta = json.loads(item['source_meta'])
    if not meta.get('portal_candidate'):
        return
    url = meta['source_urls'][0]
    size, modified = _probe_size(url, guard, portal=True)
    if size != item['size']:
        error = NemoError(f'目录站报告 {size:,} 字节，Portal 清单登记 {item["size"]:,} 字节，请核对两个源站。',
                          retry=False)
        record_failure('NeMO Portal 原始路径核验失败', error, url=url, include_message=True,
                       diagnostics={'目录站大小（字节）': size, 'Portal 清单大小（字节）': item['size']})
        raise error
    meta['portal_candidate'] = False
    if modified:
        try:
            meta['last_modified'] = parsedate_to_datetime(modified).strftime('%Y-%m-%d %H:%M')
        except ValueError:
            pass
    item['source_meta'] = json.dumps(meta, ensure_ascii=False)


def directory_page(job, *, guard=None):
    state = json.loads(job['cursor']) if job.get('cursor') else {'queue': [DIRECTORY]}
    queue = list(state.get('queue') or [DIRECTORY])
    if not queue:
        return [], None
    cursor = queue.pop(0)
    response = _request(cursor, guard=guard)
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
        size = _decimal_size(size_text)
        estimated = size is None
        size = _directory_estimate(size_text) if estimated else size
        entries.append(_item(job, {'size': size, 'last_modified': modified.group() if modified else ''}, url,
                             size_estimated=estimated))
    return entries, json.dumps({'queue': queue}) if queue else None


def page(job, *, guard=None):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {}
    if cursor.get('source') == 'portal':
        return portal_page(job, guard=guard)
    try:
        return directory_page(job, guard=guard)
    except NemoError as error:
        if cursor or not error.retry or error.retry_after:
            raise
        return portal_page(job, guard=guard)


def read_range(item, offset, size, guard, received=None):
    url = json.loads(item['source_meta'])['source_url']
    end = offset + size - 1
    headers = {**_source_headers(url, identity=True), 'Range': f'bytes={offset}-{end}'}
    guard()
    try:
        with source_response(requests.get, url, headers=headers, stream=True, timeout=(10, 60)) as response:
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


def download(item, path, guard, received=None, *, check_size=None):
    meta = json.loads(item['source_meta'])
    expected = meta.get('md5')
    listed_size = None if meta.get('size_estimated') else item['size']
    failures = []
    timeout = (10, 60)
    urls = meta.get('source_urls') or [meta['source_url']]
    for ordinal, url in enumerate(urls, 1):
        digest = hashlib.md5(usedforsecurity=False)
        received_bytes = 0
        response = None
        headers = _source_headers(url, identity=True)
        request = dict(url=url, method='GET', headers=headers)
        diagnostics = {'候选地址': f'{ordinal}/{len(urls)}', '清单大小（字节）': item['size'],
                       '清单大小类型': '目录估算' if listed_size is None else '精确', '清单 MD5': expected}
        try:
            started = _start_file_request('下载文件正文', request, timeout, guard, diagnostics=diagnostics)
        except NemoRateLimited as error:
            failures.append(error)
            continue
        stage = '等待响应头'
        try:
            with source_response(requests.get, url, headers=headers, stream=True, timeout=timeout) as response:
                diagnostics['响应头耗时（毫秒）'] = _elapsed_ms(started)
                if response.status_code != 200:
                    error = _http_error(response, url, '下载文件正文')
                    record_failure('NeMO 下载源文件失败', response=response, **request, received=0,
                                   diagnostics={**diagnostics, '重试等待（秒）': error.retry_after or None})
                    failures.append(error)
                    continue
                record_request('NeMO 下载源文件', response=response, **request, diagnostics=diagnostics)
                stage = '检查响应大小'
                response_size = _decimal_size(response.headers.get('Content-Length'))
                if listed_size is not None and response_size is not None and response_size != listed_size:
                    raise NemoError(f'NeMO 源站报告 {response_size:,} 字节，清单登记 {listed_size:,} 字节，'
                                    '请核对源文件与清单。', retry=False)
                size = listed_size if listed_size is not None else response_size
                if size is None and not expected:
                    raise NemoError('NeMO 下载响应缺少精确大小和源站 MD5，无法核验文件完整性。')
                diagnostics['预期大小（字节）'] = size
                stage = '检查磁盘空间'
                if check_size and size is not None:
                    # 在写入正文前按同一个 GET 返回的大小补足磁盘预留。
                    check_size(size, force=True)
                stage = '读取并写入正文'
                body_started = time.monotonic()
                with path.open('wb') as output:
                    for chunk in response.raw.stream(1024 * 1024, decode_content=False):
                        guard()
                        received_bytes += len(chunk)
                        if size is not None and received_bytes > size:
                            raise NemoError(f'NeMO 源站返回的内容超过预期的 {size:,} 字节，'
                                            '请核对源文件与清单。', retry=False)
                        if check_size and size is None:
                            check_size(received_bytes)
                        output.write(chunk)
                        digest.update(chunk)
                        if received:
                            received(len(chunk))
                body_ms = _elapsed_ms(body_started)
            stage = '核验正文大小和 MD5'
            actual = digest.hexdigest()
            diagnostics['实际 MD5'] = actual
            if size is not None and received_bytes != size:
                raise NemoError(f'NeMO 文件传输提前结束，收到 {received_bytes:,} / {size:,} 字节。')
            if expected and actual != expected:
                raise NemoError('NeMO 文件的 MD5 与清单不一致，请核对源文件与清单。', retry=False)
            item['verified_md5'] = actual
            item['verified_size'] = item['size'] = received_bytes
            record_request('NeMO 正文下载和校验完成', **request, diagnostics={
                **diagnostics, '已接收字节': received_bytes, '正文读写耗时（毫秒）': body_ms,
                '请求总耗时（毫秒）': _elapsed_ms(started), '正文平均速度（字节/秒）': round(received_bytes * 1000 / max(1, body_ms)),
            })
            return url
        except (requests.RequestException, StreamError) as error:
            failures.append(source_network_error('NeMO 源站', error, error_type=NemoError))
            record_failure('NeMO 下载源文件失败', error, response=response, **request,
                           received=received_bytes, include_message=True, diagnostics={
                               **diagnostics, '失败阶段': stage, '请求耗时（毫秒）': _elapsed_ms(started)})
        except NemoError as error:
            failures.append(error)
            record_failure('NeMO 文件校验失败', error, response=response, **request,
                           received=received_bytes, include_message=True, diagnostics={
                               **diagnostics, '失败阶段': stage, '请求耗时（毫秒）': _elapsed_ms(started)})
        except (OSError, DiskPressure) as error:
            # 本地空间或写入失败交给执行器结算，不能当作源站故障切换镜像。
            record_failure('NeMO 本地写入或空间检查失败', error, response=response, **request,
                           received=received_bytes, diagnostics={**diagnostics, '失败阶段': stage,
                               '系统错误编号': getattr(error, 'errno', None), '请求耗时（毫秒）': _elapsed_ms(started)})
            raise
    # 任一已登记的镜像有机会恢复，就采用可恢复的失败重排以及最长的源站等待时间。
    raise max(reversed(failures),
              key=lambda failure: (isinstance(failure, NemoRateLimited), failure.retry, failure.retry_after))
