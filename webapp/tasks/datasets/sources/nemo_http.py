"""读取 NeMOArchive 门户和文件目录，校验下载大小及 MD5。"""
import hashlib
import math
import time
from contextvars import ContextVar
from decimal import Decimal
from email.utils import parsedate_to_datetime
from html import unescape
import json
from random import randint
import re
from threading import Event, Lock
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests
from urllib3.exceptions import HTTPError as StreamError

from webapp.config.schema import DEFAULTS
from webapp.disk_budget import DiskPressure
from webapp.network_proxy import current_proxy, fetch_source, source_response
from webapp.tasks.datasets.errors import TransferError, retry_after_seconds, source_http_error, source_network_error
from webapp.tasks.datasets.external_log import record_failure, record_request
from webapp.tasks.datasets.sources.base import MAX_PATH_CHARS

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
DEFAULT_INTERVAL_MS = (DEFAULTS['nemo_request_interval_min_ms'], DEFAULTS['nemo_request_interval_max_ms'])
DEFAULT_COOLDOWN_SECONDS = 45


class NemoError(TransferError):
    pass


class NemoRateLimited(NemoError):
    pass


source_pacing = ContextVar('nemo_source_pacing', default=None)


class SourcePacing:
    def __init__(self):
        self.lock = Lock()
        self.interval_ms = DEFAULT_INTERVAL_MS if DEFAULTS['nemo_request_interval_enabled'] else (0, 0)
        self.retry_after_enabled = DEFAULTS['nemo_retry_after_enabled']
        self.last_request = {}
        self.next_delay = {}
        self.cooldowns = {}
        self.rotation_pending = Event()

    def configure(self, minimum_ms, maximum_ms, enabled, *, retry_after_enabled=DEFAULTS['nemo_retry_after_enabled']):
        interval_ms = (minimum_ms, maximum_ms) if enabled else (0, 0)
        with self.lock:
            if interval_ms != self.interval_ms:
                self.interval_ms = interval_ms
                self.next_delay.clear()
            self.retry_after_enabled = retry_after_enabled

    def directory_waiting(self):
        with self.lock:
            return self.cooldowns.get(urlsplit(DIRECTORY).hostname, 0) > time.monotonic()

    def wait(self, url, operation, guard=None):
        host = urlsplit(url).hostname
        queued_at = time.monotonic()
        while True:
            if guard:
                guard()
            with self.lock:
                now = time.monotonic()
                cooldown = math.ceil(self.cooldowns.get(host, 0) - now)
                if cooldown > 0:
                    raise NemoRateLimited(f'NeMO 源站限流等待中（{operation}）。', retry_after=cooldown)
                # 同域名的扫描和下载线程竞争同一个发起时点，每放行一次才重新抽取，避免并发线程选中最短值。
                if host not in self.next_delay and self.interval_ms[1]:
                    self.next_delay[host] = randint(*self.interval_ms) / 1000
                earliest = max(queued_at, self.last_request.get(host, queued_at))
                remaining = earliest + self.next_delay.get(host, 0) - now
                if remaining <= 0:
                    self.last_request[host] = now
                    self.next_delay.pop(host, None)
                    return
            time.sleep(min(remaining, 0.25))

    def limit(self, url, retry_after):
        host = urlsplit(url).hostname
        with self.lock:
            now = time.monotonic()
            previous = self.cooldowns.get(host, 0)
            # 开关只决定新响应采用的等待时间。沿用已有的共享冷却，避免并发响应提前放行。
            fallback = DEFAULT_COOLDOWN_SECONDS if previous <= now else 0
            delay = (retry_after if self.retry_after_enabled else 0) or fallback
            deadline = max(previous, now + delay)
            self.cooldowns[host] = deadline
            self.rotation_pending.set()
            return math.ceil(deadline - now)


def _wait(url, operation, guard=None):
    pacing = source_pacing.get()
    if pacing is not None:
        pacing.wait(url, operation, guard)


def _elapsed_ms(started):
    return round((time.monotonic() - started) * 1000)


def _start_source_request(operation, request, timeout, guard, *, diagnostics=None):
    waiting_since = time.monotonic()
    try:
        _wait(request['url'], operation, guard)
    except NemoRateLimited as error:
        record_failure(f'{operation}：源站冷却中，未发出请求', error, **request, include_message=True, file_only=True,
                       diagnostics={**(diagnostics or {}), '剩余冷却（秒）': error.retry_after})
        raise
    proxy = current_proxy.get()
    record_request(f'{operation}：发起请求', **request, diagnostics={
        **(diagnostics or {}), '请求排队（毫秒）': _elapsed_ms(waiting_since),
        '连接超时（秒）': timeout[0], '读取超时（秒）': timeout[1],
        '网络路径': '使用实例代理' if proxy else '直连' if proxy == '' else '使用进程网络配置',
    })
    return time.monotonic()


def _record_redirects(operation, response):
    history = getattr(response, 'history', None)
    for hop in history if isinstance(history, (list, tuple)) else ():
        record_request(f'{operation}：收到重定向', response=hop, result='redirected')


def _http_error(response, url, operation):
    if response.status_code == 429:
        delay = retry_after_seconds(response)
        pacing = source_pacing.get()
        if pacing is not None:
            delay = pacing.limit(url, delay)
        elif not delay:
            delay = DEFAULT_COOLDOWN_SECONDS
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
    purpose = '扫描目录' if url.startswith(DIRECTORY) else '读取 Portal 清单'
    headers = _source_headers(url)
    timeout = (10, 60)
    request = dict(url=url, method='GET', headers=headers)
    started = _start_source_request(purpose, request, timeout, guard)
    try:
        response = fetch_source(requests.get, url, timeout=timeout, headers=headers)
    except requests.RequestException as error:
        record_failure(f'{purpose}：请求失败', error, **request, count_result=True,
                       diagnostics={'请求耗时（毫秒）': _elapsed_ms(started)})
        if isinstance(error, requests.exceptions.SSLError):
            raise NemoError('NeMO 源站 TLS 连接异常，请检查网络代理和证书。') from error
        raise source_network_error('NeMO 源站', error, error_type=NemoError) from error
    _record_redirects(purpose, response)
    timing = {'请求耗时（毫秒）': _elapsed_ms(started)}
    if response.status_code == 200:
        record_request(f'{purpose}：请求成功', response=response, **request, diagnostics=timing, result='success')
        return response
    with response:
        error = _http_error(response, url, operation)
        record_failure(f'{purpose}：请求失败', response=response, **request, count_result=True,
                       diagnostics={**timing, '重试等待（秒）': error.retry_after or None})
        raise error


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
    if len(path) > MAX_PATH_CHARS:
        raise NemoError(f'NeMO 文件路径超过 {MAX_PATH_CHARS} 个字符。', retry=False)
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
    original = json.loads(previous['source_meta'])
    meta = original.copy()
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
    meta['portal_candidate'] = bool(meta.get('portal_candidate') and other.get('portal_candidate'))
    if first or second:
        meta['md5'] = first or second
    if not meta.get('last_modified') and other.get('last_modified'):
        meta['last_modified'] = other['last_modified']
    if size == previous['size'] and meta == original:
        return None
    return dict(size=size, content_hash=first or second, source_meta=json.dumps(meta, ensure_ascii=False))


def portal_page(job, *, guard=None):
    cursor = json.loads(job['cursor']) if job.get('cursor') else {}
    fields = ','.join(('file.file_id', 'file.name', 'file.file_access', 'file.format', 'file.size',
                       'file.md5', 'file.data_type', 'sample.modality', 'study.project_name', 'file.gs'))
    query = f'{PORTAL}/api/files?size={PAGE_SIZE}&fields={quote(fields)}&sort=file.file_id:asc'
    # 旧游标若跳过过记录，从 Portal 首页重新核对，已登记文件仍按原路径去重。
    after = cursor.get('after', '') if not cursor.get('unmapped') else ''
    if after:
        filters = {'op': 'gt', 'content': {'field': 'file.file_id', 'value': after}}
        query += '&filters=' + quote(json.dumps(filters), safe='')
    response = _request(query, guard=guard)
    try:
        payload = response.json()['data']
        hits = payload['hits']
        total = payload['pagination']['total']
    except (KeyError, TypeError, ValueError) as error:
        raise NemoError('NeMO Portal 返回了无法识别的文件清单页。') from error
    if not isinstance(hits, list) or type(total) is not int or total < len(hits):
        raise NemoError('NeMO Portal 返回了无效的文件清单分页数据。')
    if not hits and total:
        raise NemoError('NeMO Portal 返回了未完成的空清单页。')
    entries = []
    for row in hits:
        if not isinstance(row, dict):
            raise NemoError('NeMO Portal 返回了无效的文件记录。')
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
        if not url:
            raise NemoError(f'NeMO Portal 文件 {_safe(file_id, 120)} 缺少方案二路径，已保留当前扫描进度。', retry=False)
        entries.append(_item(job, meta, url))
    return entries, json.dumps({'source': 'portal', 'after': after, 'done': len(hits) == total})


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


def _confirm_portal_response(item, meta, modified):
    meta['portal_candidate'] = False
    if modified:
        try:
            meta['last_modified'] = parsedate_to_datetime(modified).strftime('%Y-%m-%d %H:%M')
        except ValueError:
            pass
    item['source_meta'] = json.dumps(meta, ensure_ascii=False)


def directory_page(job, *, guard=None):
    state = json.loads(job['cursor']) if job.get('cursor') else {'queue': [DIRECTORY]}
    queue = list(state['queue'])
    cursor = queue.pop(0)
    response = _request(cursor, guard=guard)
    actual_url = getattr(response, 'url', None)
    if actual_url:
        actual, expected = urlsplit(actual_url), urlsplit(cursor)
        if (actual.scheme, actual.netloc, unquote(actual.path)) != (
                expected.scheme, expected.netloc, unquote(expected.path)):
            raise NemoError('data.nemoarchive.org 返回了其他地址的目录，将重试当前目录。')
    # 代理错误页也可能返回 HTTP 200。核对目录索引及结束标记后才允许提交这一页的游标。
    index = re.search(r'<h1>\s*Index of\s+([^<]+)</h1>\s*<table\b[^>]*>(.*?)</table>\s*</body>\s*</html>\s*\Z',
                      response.text, flags=re.I | re.S)
    if not index:
        raise NemoError('data.nemoarchive.org 未返回完整的目录索引，将重试当前目录。')
    heading = unescape(index.group(1))
    if unquote(urlsplit(cursor).path).rstrip('/') not in (heading.rstrip('/'), unquote(heading).rstrip('/')):
        raise NemoError('data.nemoarchive.org 返回了其他目录的索引，将重试当前目录。')
    fragments = re.split(r'<tr\b[^>]*>(.*?)</tr>', index.group(2), flags=re.I | re.S)
    if any(fragment.strip() for fragment in fragments[::2]):
        raise NemoError('data.nemoarchive.org 的目录条目不完整，将重试当前目录。')
    directory_rows = fragments[1::2]
    if not directory_rows or not re.search(r'<hr\b', directory_rows[-1], flags=re.I):
        raise NemoError('data.nemoarchive.org 的目录索引缺少结束标记，将重试当前目录。')
    entries = []
    seen = set(queue)
    parent = urljoin(cursor, '../')
    for row in directory_rows:
        if not re.search(r'<td\b', row, flags=re.I):
            if not re.search(r'<th\b', row, flags=re.I):
                raise NemoError('data.nemoarchive.org 返回了无法识别的目录行，将重试当前目录。')
            continue
        links = re.findall(r'''href\s*=\s*["']([^"']+)["']''', row, flags=re.I)
        if len(set(links)) != 1:
            raise NemoError('data.nemoarchive.org 的目录条目缺少唯一链接，将重试当前目录。')
        url = urljoin(cursor, unescape(links[0]))
        parsed = urlsplit(url)
        if url == parent or url in seen:
            continue
        if not url.startswith(cursor) or url == cursor or parsed.query or parsed.fragment:
            raise NemoError('data.nemoarchive.org 的目录条目链接异常，将重试当前目录。')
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
    return directory_page(job, guard=guard)


def download(item, path, guard, received=None, *, check_size=None):
    meta = json.loads(item['source_meta'])
    expected = meta.get('md5')
    listed_size = None if meta.get('size_estimated') else item['size']
    failures = []
    purpose = '下载文件'
    timeout = (10, 60)
    urls = meta.get('source_urls') or [meta['source_url']]
    for ordinal, url in enumerate(urls, 1):
        if ordinal > 1 and meta.get('portal_candidate'):
            # 方案二的路径必须有目录站响应或目录清单作为依据，Portal 镜像不能独立确认路径。
            break
        digest = hashlib.md5(usedforsecurity=False)
        received_bytes = 0
        response = None
        headers = _source_headers(url, identity=True)
        request = dict(url=url, method='GET', headers=headers)
        diagnostics = {'候选地址': f'{ordinal}/{len(urls)}', '清单大小（字节）': item['size'],
                       '清单大小类型': '目录估算' if listed_size is None else '精确', '清单 MD5': expected}
        try:
            started = _start_source_request(purpose, request, timeout, guard, diagnostics=diagnostics)
        except NemoRateLimited as error:
            failures.append(error)
            continue
        stage = '等待响应头'
        try:
            with source_response(requests.get, url, headers=headers, stream=True, timeout=timeout) as response:
                _record_redirects(purpose, response)
                diagnostics['响应头耗时（毫秒）'] = _elapsed_ms(started)
                if response.status_code != 200:
                    if meta.get('portal_candidate') and response.status_code in (401, 403, 404, 410):
                        error = NemoError('Portal 文件没有可确认的方案二原始路径'
                                          f'（目录站 HTTP {response.status_code}），请核对原始文件是否公开且仍在目录中。',
                                          retry=False)
                    else:
                        error = _http_error(response, url, '下载文件正文')
                    record_failure(f'{purpose}：请求失败', response=response, **request, received=0, count_result=True,
                                   diagnostics={**diagnostics, '重试等待（秒）': error.retry_after or None})
                    failures.append(error)
                    continue
                record_request(f'{purpose}：收到响应', response=response, **request, diagnostics=diagnostics)
                stage = '检查响应大小'
                response_size = _decimal_size(response.headers.get('Content-Length'))
                if listed_size is not None and response_size is not None and response_size != listed_size:
                    raise NemoError(f'NeMO 源站报告 {response_size:,} 字节，清单登记 {listed_size:,} 字节，'
                                    '请核对源文件与清单。', retry=False)
                size = listed_size if listed_size is not None else response_size
                if size is None and not expected:
                    raise NemoError('NeMO 下载响应缺少精确大小和源站 MD5，无法核验文件完整性。')
                modified = response.headers.get('Last-Modified')
                if meta.get('portal_candidate') and response_size is not None:
                    # 在同一个正文响应中确认路径；正文中断后可以使用已登记的镜像重试。
                    _confirm_portal_response(item, meta, modified)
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
            if meta.get('portal_candidate'):
                _confirm_portal_response(item, meta, modified)
            item['verified_md5'] = actual
            item['verified_size'] = item['size'] = received_bytes
            record_request(f'{purpose}：请求成功，正文下载和校验完成', response=response, **request,
                           result='success', diagnostics={
                **diagnostics, '已接收字节': received_bytes, '正文读写耗时（毫秒）': body_ms,
                '请求总耗时（毫秒）': _elapsed_ms(started), '正文平均速度（字节/秒）': round(received_bytes * 1000 / max(1, body_ms)),
            })
            return url
        except (requests.RequestException, StreamError) as error:
            failures.append(source_network_error('NeMO 源站', error, error_type=NemoError))
            record_failure(f'{purpose}：请求失败', error, response=response, **request,
                           received=received_bytes, include_message=True, count_result=True, diagnostics={
                               **diagnostics, '失败阶段': stage, '请求耗时（毫秒）': _elapsed_ms(started)})
        except NemoError as error:
            failures.append(error)
            record_failure(f'{purpose}：文件校验失败', error, response=response, **request,
                           received=received_bytes, include_message=True, count_result=True, diagnostics={
                               **diagnostics, '失败阶段': stage, '请求耗时（毫秒）': _elapsed_ms(started)})
        except (OSError, DiskPressure) as error:
            # 本地空间或写入失败交给执行器结算，不能当作源站故障切换镜像。
            record_failure(f'{purpose}：本地写入或空间检查失败', error, response=response, **request, file_only=True,
                           received=received_bytes, diagnostics={**diagnostics, '失败阶段': stage,
                               '系统错误编号': getattr(error, 'errno', None), '请求耗时（毫秒）': _elapsed_ms(started)})
            raise
    # 任一已登记的镜像有机会恢复，就采用可恢复的失败重排以及最长的源站等待时间。
    raise max(reversed(failures),
              key=lambda failure: (isinstance(failure, NemoRateLimited), failure.retry, failure.retry_after))
