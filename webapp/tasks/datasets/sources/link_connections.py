"""直链调度实例共享空闲连接，文件线程独占正在读取的响应。"""
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import unquote, urlunsplit

import urllib3

from webapp.network_proxy import current_proxy


IDLE_SECONDS = 30
MAX_IDLE = 192
REDIRECT_BODY_LIMIT = 8192
REDIRECTS = (301, 302, 303, 307, 308)
_current = ContextVar('link_connections', default=None)


def _manager(scheme, host, proxy):
    options = dict(num_pools=1, maxsize=1)
    if scheme == 'https':
        options.update(server_hostname=host, assert_hostname=host)
    if proxy:
        auth = urllib3.util.parse_url(proxy).auth
        headers = urllib3.make_headers(proxy_basic_auth=unquote(auth)) if auth else {}
        return urllib3.ProxyManager(proxy, proxy_headers=headers, **options)
    return urllib3.PoolManager(**options)


class LinkConnections:
    def __init__(self):
        self.lock = threading.Lock()
        self.idle = OrderedDict()

    def expire(self, *, all_idle=False):
        stale = []
        with self.lock:
            cutoff = time.monotonic() - IDLE_SECONDS
            while self.idle:
                first = next(iter(self.idle))
                if not all_idle and self.idle[first][0] > cutoff:
                    break
                stale.append(self.idle.popitem(last=False)[0])
        for manager in stale:
            manager.clear()

    def take(self, key, addresses):
        # 逐跳重新解析并校验地址。只有当前 DNS 仍包含已连接的 IP 才允许复用。
        # 协议、域名、端口及代理（含认证信息）必须同时一致，禁止共享同 IP 的其他站点。
        with self.lock:
            cutoff = time.monotonic() - IDLE_SECONDS
            for manager in reversed(self.idle):
                stamp, previous, address = self.idle[manager]
                if stamp <= cutoff:
                    break
                if key == previous and address in addresses:
                    del self.idle[manager]
                    return manager, address
        scheme, host, _, proxy = key
        return _manager(scheme, host, proxy), addresses[0]

    def put(self, manager, key, address):
        # 只回收已读完的连接。淘汰和关闭不触碰任何在途请求，锁内不做网络操作。
        with self.lock:
            self.idle[manager] = (time.monotonic(), key, address)
            if len(self.idle) <= MAX_IDLE:
                return
            oldest, _ = self.idle.popitem(last=False)
        oldest.clear()


@contextmanager
def link_connections():
    pool = LinkConnections()
    token = _current.set(pool)
    try:
        yield pool
    finally:
        _current.reset(token)
        pool.expire(all_idle=True)


@contextmanager
def open_response(parsed, port, addresses):
    # 调度器通过 copy_context 传递共享池。独立调用不跨实例持有连接。
    pool = _current.get()
    proxy = current_proxy.get()
    key = (parsed.scheme, parsed.hostname, port, proxy)
    if pool is None:
        manager, address = _manager(parsed.scheme, parsed.hostname, proxy), addresses[0]
    else:
        manager, address = pool.take(key, addresses)
    reusable = False
    try:
        authority = f'[{address}]' if ':' in address else address
        url = urlunsplit(parsed._replace(netloc=f'{authority}:{port}'))
        with manager.request('GET', url, headers={'Host': parsed.netloc, 'Accept-Encoding': 'identity'},
                             timeout=urllib3.Timeout(connect=8, read=35), redirect=False, retries=False,
                             preload_content=False, decode_content=False) as response:
            yield response
            if pool is None or 'close' in response.headers.get('Connection', '').lower():
                return
            # 流式请求必须读到消息边界。仅排空长度明确的小跳转正文，避免无界读取或解压。
            if response.status in REDIRECTS and not response.chunked:
                left = response.length_remaining
                if left is not None and 0 <= left <= REDIRECT_BODY_LIMIT:
                    try:
                        response.read(REDIRECT_BODY_LIMIT + 1, decode_content=False)
                    except (urllib3.exceptions.HTTPError, OSError):
                        return
            reusable = response.connection is None and response.isclosed()
    finally:
        if reusable:
            pool.put(manager, key, address)
        else:
            manager.clear()
