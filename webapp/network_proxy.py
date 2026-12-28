"""实例对外请求的代理选择。"""
import os
from contextlib import contextmanager
from contextvars import ContextVar

import requests

from webapp.clash import ClashError


current_proxy = ContextVar('instance_proxy', default=None)
PROXY_VARIABLES = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}


def resolve_connection(config, clash=None, *, nemo=False):
    mode = config.get('proxy_mode', 'manual')
    if mode == 'clash':
        if clash is not None:
            snapshot = clash.nemo_snapshot() if nemo else clash.snapshot()
            return snapshot['proxy'], {'mode': mode, 'node': snapshot.get('node') or None}
        proxy = config.get('_resolved_clash_proxy')
        if not proxy:
            raise ClashError('当前实例代理暂不可用，请检查「网络与代理」。')
        return proxy, {'mode': mode, 'node': config.get('_resolved_clash_node') or None}
    proxy = config.get('proxy', '').strip() if mode == 'manual' else ''
    return proxy, {'mode': mode, 'node': None}


def resolve_proxy(config, clash=None, *, nemo=False):
    return resolve_connection(config, clash, nemo=nemo)[0]


@contextmanager
def use_proxy(config, clash=None, *, nemo=False):
    # 单次文件执行固定代理及其节点快照，节点名仅用于实例内运行状态展示。
    proxy, connection = resolve_connection(config, clash, nemo=nemo)
    proxy_token = current_proxy.set(proxy)
    try:
        yield connection
    finally:
        current_proxy.reset(proxy_token)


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
