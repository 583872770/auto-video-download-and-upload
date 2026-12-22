"""实例对外请求的代理选择。"""
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar

import requests

from webapp.clash import ClashError


current_proxy = ContextVar('instance_proxy', default=None)
PROXY_VARIABLES = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}


def resolve_proxy(config, clash=None, *, nemo=False):
    mode = config.get('proxy_mode', 'manual')
    if mode == 'clash':
        if clash is not None:
            snapshot = clash.nemo_snapshot() if nemo else clash.snapshot()
            return snapshot['proxy']
        proxy = config.get('_resolved_clash_proxy')
        if not proxy:
            raise ClashError('当前实例代理暂不可用，请检查「网络与代理」。')
        return proxy
    return config.get('proxy', '').strip() if mode == 'manual' else ''


@contextmanager
def use_proxy(config, clash=None, *, nemo=False):
    # 每次工作固定连接方式并随分片上下文传递，避免并发请求改写进程环境。
    token = current_proxy.set(resolve_proxy(config, clash, nemo=nemo))
    try:
        yield
    finally:
        current_proxy.reset(token)


def proxy_mapping(config=None):
    proxy = current_proxy.get()
    if proxy is None and config is not None and ('proxy_mode' in config or 'proxy' in config):
        proxy = resolve_proxy(config)
    return None if proxy is None else ({'http': proxy, 'https': proxy} if proxy else {})


def configure_requests(session, proxies):
    if proxies is not None:
        session.trust_env = False
        session.proxies = proxies
    return session


def source_session():
    return configure_requests(requests.Session(), proxy_mapping())


def probe_instance(config, clash, url, *, nemo=False):
    mode = config.get('proxy_mode', 'manual')
    snapshot = (clash.nemo_snapshot() if nemo else clash.snapshot()) if mode == 'clash' else None
    proxy = snapshot['proxy'] if snapshot else resolve_proxy(config)
    result = dict(ok=False, mode=mode, node=snapshot['node'] if snapshot else None)
    started = time.monotonic()
    # 用和任务相同的出口发起小请求，只读取响应头，避免拉取大文件或泄漏上游异常详情。
    with configure_requests(requests.Session(), {'http': proxy, 'https': proxy} if proxy else {}) as session:
        try:
            with session.get(url, stream=True, allow_redirects=False, timeout=(5, 10)) as response:
                status = response.status_code
        except requests.exceptions.Timeout:
            return {**result, 'message': '访问源站超时。'}
        except requests.exceptions.SSLError:
            return {**result, 'message': '源站证书校验失败。'}
        except requests.exceptions.RequestException:
            return {**result, 'message': '连接源站失败，请检查本实例的出口、代理和 DNS。'}
    message = {403: '源站拒绝访问。', 429: '源站请求受限，请稍后重试。'}.get(status, '源站返回异常响应。')
    ok = 200 <= status < 300
    return {**result, 'ok': ok, 'status': status, 'ms': round((time.monotonic() - started) * 1000),
            'message': '连接成功。' if ok else message}


def fetch_source(request, url, **kwargs):
    if current_proxy.get() is None:
        return request(url, **kwargs)
    with source_session() as session:
        return session.request(request.__name__.upper(), url, **kwargs)


@contextmanager
def source_response(request, url, **kwargs):
    if current_proxy.get() is None:
        with request(url, **kwargs) as response:
            yield response
        return
    with source_session() as session, session.request(request.__name__.upper(), url, **kwargs) as response:
        yield response


def subprocess_environment(proxy):
    env = {name: value for name, value in os.environ.items() if name.lower() not in PROXY_VARIABLES}
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
    return env
