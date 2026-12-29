"""为单个文件记录有界的第三方请求详情，并对访问凭据脱敏。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from collections.abc import Callable
import json
import re
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit, urlunsplit

from requests import Session

from webapp.diagnostics import safe_text


current = ContextVar('dataset_external_log', default=None)
SECRET_FIELD = re.compile(r'token|secret|password|cookie|authorization|access[_-]?key', re.I)
URL = re.compile(r'[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>"\']+')
SIGNED_QUERY = re.compile(r'\?[^\s<>"\']+')
HF_TOKEN = re.compile(r'\bhf_[a-zA-Z0-9]{16,}\b')
QUERY_KEYS = frozenset('fields size sort filters recursive limit expand revision download partnumber uploads'.split())
REQUEST_HEADERS = ('Range', 'Accept-Encoding', 'Content-Type', 'Content-Length', 'User-Agent', 'Accept')
DETAIL_LIMIT = 2200


def secret_values(data):
    for key, value in data.items():
        if isinstance(value, dict):
            yield from secret_values(value)
        elif isinstance(value, str) and value and SECRET_FIELD.search(key):
            yield value


@dataclass
class ExternalLog:
    activity: object | None
    publish: Callable[[str], None] | None = None
    count_result: Callable[[str, str, str], None] | None = None
    secrets: tuple[str, ...] = ()

    def text(self, value, limit=360):
        if not isinstance(value, (str, int)):
            return ''
        text = str(value)[:4096]
        for secret in self.secrets:
            text = text.replace(secret, '[已隐藏]')
        text = URL.sub('[地址已隐藏]', text)
        text = SIGNED_QUERY.sub('?[已隐藏]', text)
        text = HF_TOKEN.sub('[已隐藏]', text)
        return ' '.join(safe_text(text).split())[:limit]

    def address(self, value):
        if not value:
            return '', ''
        try:
            parsed = urlsplit(str(value))
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                return '', ''
            url = urlunsplit((parsed.scheme, parsed.netloc.rsplit('@', 1)[-1], parsed.path, '', ''))
            for secret in self.secrets:
                for form in {secret, quote(secret, safe=''), quote_plus(secret)}:
                    url = re.sub(re.escape(form), '[已隐藏]', url, flags=re.I)
                if secret in unquote(url):
                    return '', ''
            url = HF_TOKEN.sub('[已隐藏]', url)
            if HF_TOKEN.search(unquote(url)):
                return '', ''
            # 签名和 SDK 扩展参数可能使用任意名称，只展示明确允许的参数值。
            query = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=64)
        except ValueError:
            return '', ''
        params = []
        for name, field in query:
            if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', name):
                name = '[参数名已隐藏]'
            name = self.text(name, limit=80)
            shown = self.text(field, limit=300) if name.lower() in QUERY_KEYS else '[已隐藏]'
            params.append(f'{name}={shown}')
        return url[:1000], ' & '.join(params)[:620]


@contextmanager
def collect(activity, *, publish=None, count_result=None):
    trace = ExternalLog(activity, publish, count_result) if any(
        sink is not None for sink in (activity, publish, count_result)) else None
    token = current.set(trace)
    try:
        yield trace
    finally:
        current.reset(token)


def record_file_size(size):
    # 复用本次执行上下文发布响应头，不增加源站探测或数据库进度写入。
    trace = current.get()
    if trace is not None and trace.activity is not None:
        trace.activity.set_total_size(size)


def response_fields(response):
    if isinstance(response, dict):
        metadata = response.get('ResponseMetadata')
        metadata = metadata if isinstance(metadata, dict) else {}
        nested = response.get('Error')
        error = nested if isinstance(nested, dict) else response
        return {'HTTP 状态': metadata.get('HTTPStatusCode'), '错误码': error.get('Code'),
                '请求 ID': metadata.get('RequestId'), '响应摘要': error.get('Message')}
    headers = getattr(response, 'headers', {})
    if not hasattr(headers, 'get'):
        headers = {}
    # 流式错误响应也可记录状态和响应头。只解析 SDK 或客户端已经缓冲的小型 JSON，不额外读网络。
    body = getattr(response, '_content', None)
    error = {}
    if isinstance(body, bytes) and len(body) <= 4096 and 'json' in str(headers.get('Content-Type', '')):
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                nested = parsed.get('error')
                error = nested if isinstance(nested, dict) else parsed
        except (ValueError, UnicodeError):
            pass
    return {'HTTP 状态': getattr(response, 'status_code', None), 'HTTP 原因': getattr(response, 'reason', None),
            '错误码': headers.get('X-Error-Code') or error.get('code') or error.get('Code'),
            '请求 ID': headers.get('X-Request-ID') or headers.get('X-Amz-Request-ID') or headers.get('X-OSS-Request-ID')
            or headers.get('X-Tos-Request-ID') or headers.get('X-Kss-Request-ID'),
            'Retry-After': headers.get('Retry-After'),
            '响应摘要': headers.get('X-Error-Message') or error.get('message') or error.get('Message') or error.get('error'),
            'Content-Length': headers.get('Content-Length'), 'Content-Range': headers.get('Content-Range'),
            'Content-Type': headers.get('Content-Type'), 'Content-Encoding': headers.get('Content-Encoding'),
            'Server': headers.get('Server')}


def request_details(trace, request, response, url, method, headers):
    displayed_url, params = trace.address(getattr(request, 'url', None))
    if not displayed_url:
        displayed_url, params = trace.address(getattr(response, 'url', None))
    original, original_params = trace.address(url)
    if not displayed_url:
        displayed_url, params = original, original_params
    prepared_headers = getattr(request, 'headers', None)
    safe_headers = {}
    for name in REQUEST_HEADERS:
        for source in (prepared_headers, headers):
            value = source.get(name) if hasattr(source, 'get') else None
            if isinstance(value, bytes):
                value = value.decode('ascii', errors='replace')
            if shown := trace.text(value, limit=120):
                safe_headers[name] = shown
                break
    fields = {'请求方法': trace.text(getattr(request, 'method', None)) or trace.text(method), '请求 URL': displayed_url,
              '查询参数': params,
              '请求头': ', '.join(f'{name}={value}' for name, value in safe_headers.items() if value)}
    if original and (original != displayed_url or original_params != params):
        fields.update({'重定向前 URL': original, '重定向前查询参数': original_params})
    return fields


def record_request(operation, *, response=None, request=None, url=None, method=None, headers=None, diagnostics=None,
                   result=None):
    write_event(operation, response=response, request=request, url=url, method=method, headers=headers,
                diagnostics=diagnostics, level='info', result=result)


def observe_session(session, operation):
    if current.get() is None or not isinstance(session, Session):
        return

    def observe(response, **kwargs):
        if response.status_code >= 400:
            record_failure(operation, response=response)
        else:
            record_request(operation, response=response)

    session.hooks['response'].append(observe)


def record_failure(operation, error=None, *, response=None, url=None, method=None, headers=None, received=None,
                   include_message=False, diagnostics=None, count_result=False, file_only=False):
    write_event(operation, error, response=response, url=url, method=method, headers=headers, received=received,
                include_message=include_message, diagnostics=diagnostics, level='error',
                result='failed' if count_result else None, file_only=file_only)


def write_event(operation, error=None, *, response=None, request=None, url=None, method=None, headers=None,
                received=None, include_message=False, diagnostics=None, level, result, file_only=False):
    trace = current.get()
    if trace is None or (file_only and trace.activity is None):
        return
    if response is None and error is not None:
        response = getattr(error, 'response', None)
    request = request or getattr(response, 'request', None) or getattr(error, 'request', None)
    details = {'接口操作': getattr(error, 'operation_name', None),
               '异常类型': type(error).__name__ if error else None}
    details.update(response_fields(response))
    if error is not None:
        if not details['HTTP 状态']:
            status = getattr(error, 'status_code', None) or getattr(error, 'status', None)
            details['HTTP 状态'] = status if isinstance(status, int) and 100 <= status <= 599 else None
        details['错误码'] = details['错误码'] or getattr(error, 'code', None)
        details['请求 ID'] = details['请求 ID'] or getattr(error, 'request_id', None)
        details['响应摘要'] = details['响应摘要'] or getattr(error, 'message', None)
        module = type(error).__module__.split('.')[0]
        if include_message or (not details['HTTP 状态'] and not details['响应摘要'] and module in (
                'requests', 'urllib3', 'httpx', 'httpcore', 'botocore', 'huggingface_hub', 'hf_xet', 'oss2', 'tos')):
            details['异常摘要'] = str(error)
    if received is not None:
        details['已接收字节'] = received
    fields = request_details(trace, request, response, url, method, headers)
    fields.update({label: trace.text(raw) for label, raw in details.items()})
    fields.update({label: trace.text(raw) for label, raw in (diagnostics or {}).items()})
    lines = [f'{label}：{value}' for label, value in fields.items() if value]
    status = trace.text(details['HTTP 状态'])
    purpose, separator, phase = operation.partition('：')
    if result and trace.count_result is not None and not file_only:
        trace.count_result(purpose, result, status)
    title = f'{operation}（HTTP {status}）' if status else operation
    if trace.activity is not None:
        trace.activity.event(title, level=level, details='\n'.join(lines)[:DETAIL_LIMIT])
    if trace.publish is not None and not file_only:
        label = f'【{purpose}】'
        if separator:
            label += phase
        if status:
            label += f'（HTTP {status}）'
        details = ' | '.join(lines)[:DETAIL_LIMIT]
        trace.publish(f'{label} {details}'.rstrip())
