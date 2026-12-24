"""用户导入的公网文件直链。完整地址独立存放，列表和日志不展示签名参数。"""
import hashlib
import ipaddress
import json
import re
import socket
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from types import SimpleNamespace
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import urllib3

from webapp.network_proxy import current_proxy
from webapp.tasks.datasets.errors import LinkSourceUnavailable, TransferError, source_http_error
from webapp.tasks.datasets.external_log import record_failure, record_request
from webapp.tasks.datasets.sources.base import MAX_LINK_CHARS, DatasetSource
from webapp.tasks.storage.workspace import MIB


def public_address(address):
    ip = ipaddress.ip_address(address)
    # 排除组播、嵌入私网地址的过渡地址以及云主机平台服务。
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_loopback
            and not ip.is_link_local and str(ip) != '168.63.129.16'
            and (ip.version == 4 or (not ip.ipv4_mapped and not ip.sixtofour and not ip.teredo)))


@lru_cache(maxsize=512)
def normalized_host(hostname):
    host = hostname.encode('idna').decode('ascii').lower().rstrip('.')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if ('.' not in host or host in ('localhost', 'metadata', 'metadata.google.internal')
                or host.endswith(('.localhost', '.local', '.internal')) or len(host) > 253
                or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                           for label in host.split('.'))):
            raise ValueError from None
        return host, None
    return (f'[{host}]' if ':' in host else host), ip


def parse_link(value):
    if (len(value) > MAX_LINK_CHARS or re.search(r'[\s\\\x00-\x1f\x7f]', value)
            or re.search(r'%(?![0-9a-fA-F]{2})', value)):
        raise ValueError
    parsed = urlsplit(value)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.port == 0 or '%' in parsed.netloc or parsed.netloc.endswith(':')):
        raise ValueError
    authority, ip = normalized_host(parsed.hostname)
    if ip is not None and not public_address(ip):
        raise ValueError
    if parsed.port is not None:
        authority += f':{parsed.port}'
    return parsed._replace(netloc=authority, path=parsed.path or '/', fragment='')


def file_parts(parsed, number):
    # 只用路径最后一段。查询串可能带签名，绝不拼入文件名或日志。
    name = unquote(parsed.path.rsplit('/', 1)[-1])
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]', '_', name).strip(' .')
    if not name:
        name = f'file-{number}'
    if re.fullmatch(r'(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])', name.split('.')[0].rstrip()):
        name = '_' + name
    stem, dot, extension = name.rpartition('.')
    if not dot or len(extension.encode()) > 40:
        stem, dot, extension = name, '', ''
    stem = stem.encode()[:160].decode('utf-8', 'ignore')
    return stem, dot + extension


def parse_chunk(payload, offset, line):
    try:
        text = payload.decode('utf-8-sig' if offset == 0 else 'utf-8')
    except UnicodeDecodeError as error:
        number = line + payload[:error.start].count(b'\n') + 1
        raise ValueError(f'第 {number} 行编码无效，请使用 UTF-8 编码的 TXT 文件。') from None
    entries = []
    for raw in text.splitlines():
        line += 1
        value = raw.strip()
        if not value:
            continue
        try:
            parsed = parse_link(value)
        except (ValueError, UnicodeError):
            raise ValueError(f'第 {line} 行无效，请每行填写一个不含账号密码的公网 HTTP/HTTPS 文件直链。') from None
        url = parsed.geturl()
        # 域名转为 ASCII 后可能变长，入库前再检查一次，避免截断签名。
        if len(url) > MAX_LINK_CHARS:
            raise ValueError(f'第 {line} 行规范化后超过 {MAX_LINK_CHARS} 个字符。')
        entries.append((line, url, *file_parts(parsed, line)))
    return entries, line


@contextmanager
def request_file(parsed):
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise LinkSourceUnavailable('无法解析文件服务器域名，请检查 DNS。') from None
    if not addresses or not all(public_address(entry[4][0]) for entry in addresses):
        raise TransferError('仅允许下载公网地址的文件。', retry=False)
    # 使用已检查的 IP 建立连接，代理也不再解析源站域名。TLS 和 Host 仍按原域名校验。
    address = addresses[0][4][0]
    authority = f'[{address}]' if ':' in address else address
    url = urlunsplit(parsed._replace(netloc=f'{authority}:{port}'))
    tls = dict(server_hostname=host, assert_hostname=host) if parsed.scheme == 'https' else {}
    proxy = current_proxy.get()
    if proxy:
        auth = urllib3.util.parse_url(proxy).auth
        headers = urllib3.make_headers(proxy_basic_auth=unquote(auth)) if auth else {}
        manager = urllib3.ProxyManager(proxy, proxy_headers=headers, **tls)
    else:
        manager = urllib3.PoolManager(**tls)
    with manager, manager.request('GET', url, headers={'Host': parsed.netloc, 'Accept-Encoding': 'identity'},
                                  timeout=urllib3.Timeout(connect=8, read=35), redirect=False, retries=False,
                                  preload_content=False, decode_content=False) as response:
        yield response


def receive(response, item, path, guard, received, check_size):
    headers = response.headers
    if headers.get('Content-Type', '').partition(';')[0].strip().lower() in ('text/html', 'application/xhtml+xml'):
        raise TransferError('链接返回了网页，请提供可直接下载的文件地址。', retry=False)
    length = headers.get('Content-Length')
    if length is not None and not re.fullmatch(r'[0-9]{1,18}', length):
        raise TransferError('文件服务器返回的文件大小无效。')
    expected = int(length) if length is not None else None
    if expected is None and not response.chunked:
        raise TransferError('源站未提供文件长度或分块结束标记，无法确认文件完整。')
    if check_size and expected:
        check_size(expected)
    size = 0
    digest = hashlib.md5(usedforsecurity=False)
    # 测试处理只对流计数和核验，复用执行器在成功结算时创建空文件的规则。
    with (path.open('xb') if path else nullcontext()) as output:
        for chunk in response.stream(MIB, decode_content=False):
            guard()
            size += len(chunk)
            if size > 2**63 - 1:
                raise TransferError('文件大小超过当前清单支持范围。', retry=False)
            if check_size:
                check_size(size)
            if output:
                output.write(chunk)
            digest.update(chunk)
            received(len(chunk))
    if expected is not None and size != expected:
        raise LinkSourceUnavailable('实际接收字节数与文件服务器声明的大小不一致。')
    item.update(size=size, verified_size=size, verified_md5=digest.hexdigest())


class LinkSource(DatasetSource):
    concurrency_key = 'links_file_concurrency'
    verify_local_digest = True

    def source_id(self, read):
        return 'TXT 文件直链'

    def local_directory(self, identity):
        return f'links/{identity}'

    def test_file(self, store, settings, job, item, token, guard, received):
        self.download(job, item, token, None, guard, received)

    def download(self, job, item, token, path, guard, received, *, check_size=None):
        meta = json.loads(item['source_meta'])
        url = item['url']
        if not url:
            raise TransferError('清单缺少下载地址。', retry=False)
        for hop in range(6):
            guard()
            stage = '重定向目标' if hop else '直链源站'
            details = {'TXT 行号': meta['line'], '请求阶段': stage}
            try:
                parsed = parse_link(url)
                with request_file(parsed) as response:
                    # 跳转地址可能携带临时签名。只记阶段、行号和状态，不记录地址与响应头。
                    status = SimpleNamespace(status_code=response.status)
                    if response.status in (301, 302, 303, 307, 308) and response.headers.get('Location'):
                        if hop == 5:
                            record_failure('下载直链文件：重定向次数过多', response=status,
                                           method='GET', diagnostics=details)
                            raise TransferError('下载链接重定向次数过多。', retry=False)
                        url = urljoin(url, response.headers['Location'])
                        record_request('下载直链文件：收到重定向，继续请求目标', response=status,
                                       method='GET', diagnostics=details)
                        continue
                    if response.status != 200:
                        record_failure(f'下载直链文件：{stage}请求失败', response=status,
                                       method='GET', diagnostics=details)
                        temporary = response.status in (408, 429) or 500 <= response.status < 600
                        raise source_http_error(stage, SimpleNamespace(status_code=response.status, headers=response.headers),
                                                error_type=LinkSourceUnavailable if temporary else TransferError,
                                                access_hint='请确认直链无需登录且未过期', missing_hint='请核对原始链接')
                    record_request(f'下载直链文件：{stage}开始传输', response=status,
                                   method='GET', diagnostics=details)
                    return receive(response, item, path, guard, received, check_size)
            except urllib3.exceptions.ProxyError:
                reason = '代理连接失败'
            except urllib3.exceptions.SSLError:
                reason = 'TLS 证书验证失败'
            except urllib3.exceptions.NewConnectionError:
                reason = '连接失败'
            except urllib3.exceptions.ConnectTimeoutError:
                reason = '连接超时'
            except urllib3.exceptions.ReadTimeoutError:
                reason = '读取超时'
            except urllib3.exceptions.HTTPError:
                reason = '连接失败或传输中断'
            except ValueError:
                raise TransferError('文件地址或重定向地址无效，仅支持公网 HTTP/HTTPS 直链。', retry=False) from None
            record_failure(f'下载直链文件：{stage}{reason}', method='GET', diagnostics=details)
            raise LinkSourceUnavailable(f'{stage}{reason}。') from None

    def settlement_metadata(self, db, item, error):
        meta = json.loads(item['source_meta'])
        if error is None:
            meta['verified_md5'] = item['verified_md5']
        return meta, error, item.get('verified_size', 0)
