"""数据集执行器与来源、保存方式之间的失败约定。"""
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import requests

class TransferError(Exception):
    def __init__(self, message, *, retry=True, retry_after=0):
        super().__init__(message)
        self.retry = retry
        self.retry_after = retry_after


class LinkSourceUnavailable(TransferError):
    """直链请求暂时失败，结算后向调度器反馈一次，HTTP 跳转不产生反馈。"""


def retry_after_seconds(response):
    value = response.headers.get('Retry-After', '').strip()
    if value.isascii() and value.isdecimal():
        return int(value) if len(value) <= 10 else 0
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0, math.ceil(deadline.timestamp() - time.time()))
    except (ValueError, OverflowError, OSError):
        return 0


def source_http_error(source, response, *, access_hint, missing_hint, error_type=TransferError):
    status = response.status_code
    if status == 429:
        return error_type(f'{source}请求过于频繁（HTTP 429）。', retry_after=retry_after_seconds(response) or 45)
    if status in (401, 403):
        return error_type(f'{source}拒绝访问（HTTP {status}），{access_hint}。', retry=False)
    if status in (404, 410):
        return error_type(f'{source}资源不存在或已移除（HTTP {status}），{missing_hint}。', retry=False)
    if status == 408 or 500 <= status <= 599:
        return error_type(f'{source}暂时无法响应（HTTP {status}）。', retry_after=retry_after_seconds(response))
    return error_type(f'{source}返回了意外的 HTTP {status}，请检查来源地址。', retry=False)


def source_network_error(source, error, *, error_type=TransferError):
    if isinstance(error, requests.exceptions.SSLError):
        return error_type(f'{source}的 TLS 连接验证失败，请检查网络代理和证书。', retry=False)
    if isinstance(error, requests.Timeout):
        return error_type(f'{source}响应超时。')
    return error_type(f'与{source}通信时连接失败或中断。')
