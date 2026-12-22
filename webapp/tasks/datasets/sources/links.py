"""用户导入的公网文件直链。每个对象独立保存加密地址，领取时只解密当前文件。"""
import hashlib
import ipaddress
import json
import re
import socket
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import urllib3

from webapp.account_secrets import AccountSecrets
from webapp.network_proxy import current_proxy
from webapp.tasks.datasets.errors import TransferError, source_http_error
from webapp.tasks.datasets.external_log import record_request
from webapp.tasks.datasets.sources.base import DatasetSource
from webapp.tasks.storage.workspace import MIB


MAX_TEXT = 4 * MIB
MAX_LINKS = 10000


def public_address(address):
    ip = ipaddress.ip_address(address)
    # 排除组播、嵌入私网地址的过渡地址以及云主机平台服务。
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_loopback
            and not ip.is_link_local and str(ip) != '168.63.129.16'
            and (ip.version == 4 or (not ip.ipv4_mapped and not ip.sixtofour and not ip.teredo)))


def parse_link(value):
    if (len(value) > 8192 or re.search(r'[\s\\\x00-\x1f\x7f]', value)
            or re.search(r'%(?![0-9a-fA-F]{2})', value)):
        raise ValueError
    parsed = urlsplit(value)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.port == 0 or '%' in parsed.netloc or parsed.netloc.endswith(':')):
        raise ValueError
    host = parsed.hostname.encode('idna').decode('ascii').lower().rstrip('.')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if ('.' not in host or host in ('localhost', 'metadata', 'metadata.google.internal')
                or host.endswith(('.localhost', '.local', '.internal')) or len(host) > 253
                or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                           for label in host.split('.'))):
            raise ValueError from None
    else:
        if not public_address(ip):
            raise ValueError
    authority = f'[{host}]' if ':' in host else host
    if parsed.port is not None:
        authority += f':{parsed.port}'
    return parsed._replace(netloc=authority, path=parsed.path or '/', fragment='')


def file_name(parsed, number, names):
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
    candidate = stem + dot + extension
    while candidate.casefold() in names:
        candidate = f'{stem}_{number}{dot}{extension}'
        number += 1
    names.add(candidate.casefold())
    return candidate


def manifest(read):
    text = read('links_text', MAX_TEXT)
    try:
        size = len(text.encode('utf-8'))
    except UnicodeError:
        raise ValueError('请使用 UTF-8 编码的 TXT 文件。') from None
    if size > MAX_TEXT:
        raise ValueError('请上传不超过 4 MiB 的 TXT 文件。')
    links, names = {}, set()
    duplicates = 0
    for number, raw in enumerate(text.removeprefix('\ufeff').splitlines(), 1):
        if not raw.strip():
            continue
        try:
            parsed = parse_link(raw.strip())
        except (ValueError, UnicodeError):
            raise ValueError(f'第 {number} 行无效，请每行填写一个不含账号密码的公网 HTTP/HTTPS 文件直链。') from None
        url = parsed.geturl()
        if url in links:
            duplicates += 1
            continue
        if len(links) >= MAX_LINKS:
            raise ValueError('每个任务最多导入 10,000 条不同的链接，请分批创建。')
        links[url] = (number, file_name(parsed, number, names))
    if not links:
        raise ValueError('TXT 文件中没有下载链接。')
    return links, duplicates


@contextmanager
def request_file(parsed):
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise TransferError('无法解析文件服务器域名，请检查 DNS。') from None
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
    if response.status != 200:
        raise source_http_error('下载链接', SimpleNamespace(status_code=response.status, headers=response.headers),
                                access_hint='请确认直链无需登录且未过期', missing_hint='请核对原始链接')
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
        raise TransferError('实际接收字节数与文件服务器声明的大小不一致。')
    item.update(size=size, verified_size=size, verified_md5=digest.hexdigest())


class LinkSource(DatasetSource):
    concurrency_key = 'links_file_concurrency'
    verify_local_digest = True

    def source_id(self, read):
        return 'TXT 文件直链'

    def local_directory(self, identity):
        return f'links/{identity}'

    def preview(self, read):
        links, duplicates = manifest(read)
        return dict(files=len(links), duplicates=duplicates, bytes=None)

    def initial_objects(self, identity, read, secrets):
        links, _ = manifest(read)
        entries = []
        for url, (number, name) in links.items():
            fingerprint = hashlib.sha256(name.encode()).hexdigest()
            meta = dict(line=number, size_estimated=True,
                        ciphertext=secrets.encrypt(identity + fingerprint, {'url': url}))
            entries.append(dict(job_id=identity, path_hash=fingerprint, path=name, content_hash='',
                                source_meta=json.dumps(meta), size=0))
        return entries

    def test_file(self, store, settings, job, item, token, guard, received):
        self.download(job, item, token, None, guard, received)

    def download(self, job, item, token, path, guard, received, *, check_size=None):
        meta = json.loads(item['source_meta'])
        url = AccountSecrets().decrypt(dict(id=job['id'] + item['path_hash'], key_id=job['key_id'],
                                            secrets_ciphertext=meta['ciphertext']))['url']
        for _ in range(6):
            guard()
            try:
                parsed = parse_link(url)
                with request_file(parsed) as response:
                    record_request('下载直链文件', method='GET', diagnostics={
                        'TXT 行号': meta['line'], 'HTTP 状态': response.status})
                    if response.status in (301, 302, 303, 307, 308) and response.headers.get('Location'):
                        url = urljoin(url, response.headers['Location'])
                        continue
                    return receive(response, item, path, guard, received, check_size)
            except urllib3.exceptions.ProxyError:
                raise TransferError('无法连接当前代理，请检查实例网络设置。') from None
            except urllib3.exceptions.SSLError:
                raise TransferError('文件服务器的 TLS 证书验证失败。', retry=False) from None
            except urllib3.exceptions.HTTPError:
                raise TransferError('连接文件服务器失败或传输中断。') from None
            except ValueError:
                raise TransferError('文件地址或重定向地址无效，仅支持公网 HTTP/HTTPS 直链。', retry=False) from None
        raise TransferError('下载链接重定向次数过多。', retry=False)

    def settlement_metadata(self, db, item, error):
        meta = json.loads(item['source_meta'])
        if error is None:
            meta['verified_md5'] = item['verified_md5']
        return meta, error, item.get('verified_size', 0)
