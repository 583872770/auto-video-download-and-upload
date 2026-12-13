"""为单个文件记录第三方请求异常，避免将原始响应和凭据写入日志。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit

from webapp.diagnostics import safe_text


current = ContextVar('dataset_external_log', default=None)
SECRET_FIELD = re.compile(r'token|secret|password|cookie|authorization|access[_-]?key', re.I)
URL = re.compile(r'[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>"\']+')
SIGNED_QUERY = re.compile(r'\?[^\s<>"\']+')
HF_TOKEN = re.compile(r'\bhf_[a-zA-Z0-9]{16,}\b')


def secret_values(data):
    for key, value in data.items():
        if isinstance(value, dict):
            yield from secret_values(value)
        elif isinstance(value, str) and value and SECRET_FIELD.search(key):
            yield value


@dataclass
class ExternalLog:
    activity: object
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


@contextmanager
def collect(activity):
    trace = ExternalLog(activity) if activity is not None else None
    token = current.set(trace)
    try:
        yield trace
    finally:
        current.reset(token)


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
            'Content-Length': headers.get('Content-Length'), 'Content-Range': headers.get('Content-Range')}


def record_failure(operation, error=None, *, response=None, url=None, method=None, received=None, include_message=False):
    trace = current.get()
    if trace is None:
        return
    if response is None and error is not None:
        response = getattr(error, 'response', None)
    request = getattr(response, 'request', None) or getattr(error, 'request', None)
    url = url or getattr(request, 'url', None)
    method = method or getattr(request, 'method', None)
    host = None
    if isinstance(url, str):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            pass
    details = {'请求方法': method, '服务主机': host, '接口操作': getattr(error, 'operation_name', None),
               '异常类型': type(error).__name__ if error else None}
    details.update(response_fields(response))
    if error is not None:
        if not details['HTTP 状态']:
            status = getattr(error, 'status_code', None) or getattr(error, 'status', None)
            details['HTTP 状态'] = status if isinstance(status, int) and 100 <= status <= 599 else None
        details['错误码'] = details['错误码'] or getattr(error, 'code', None)
        details['请求 ID'] = details['请求 ID'] or getattr(error, 'request_id', None)
        details['响应摘要'] = details['响应摘要'] or getattr(error, 'message', None)
        if not details['HTTP 状态'] and not details['响应摘要']:
            module = type(error).__module__.split('.')[0]
            if include_message or module in ('requests', 'urllib3', 'httpx', 'httpcore', 'botocore',
                                             'huggingface_hub', 'hf_xet', 'oss2', 'tos'):
                details['异常摘要'] = str(error)
    if received is not None:
        details['已接收字节'] = received
    lines = [f'{label}：{value}' for label, raw in details.items() if (value := trace.text(raw))]
    status = trace.text(details['HTTP 状态'])
    title = f'{operation}（HTTP {status}）' if status else operation
    trace.activity.event(title, level='error', details='\n'.join(lines)[:1080])
