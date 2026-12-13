"""实例对外请求的代理选择。"""
import os
from contextlib import contextmanager
from contextvars import ContextVar

import requests

from webapp.clash import ClashError


current_proxy = ContextVar('instance_proxy', default=None)
PROXY_VARIABLES = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}


def resolve_proxy(config, clash=None):
    mode = config.get('proxy_mode', 'manual')
    if mode == 'clash':
        if clash is not None:
            return clash.snapshot()['proxy']
        proxy = config.get('_resolved_clash_proxy')
        if not proxy:
            raise ClashError('当前实例代理暂不可用，请检查「网络与代理」。')
        return proxy
    return config.get('proxy', '').strip() if mode == 'manual' else ''


@contextmanager
def use_proxy(config, clash=None):
    # 每次工作固定连接方式并随分片上下文传递，避免并发请求改写进程环境。
    token = current_proxy.set(resolve_proxy(config, clash))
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
