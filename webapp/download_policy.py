"""One failure vocabulary and recovery policy for download admission layers.

HTTP evidence is never manufactured from a policy category. Records are bounded,
sanitized and carry one incident ID across exception wrappers and scheduler layers.
"""
from dataclasses import asdict, dataclass, replace
from email.utils import parsedate_to_datetime
import errno
from http.client import IncompleteRead
import math
import re
import socket
import time
import uuid

from yt_dlp.networking.exceptions import IncompleteRead as YtdlpIncompleteRead
from yt_dlp.networking.exceptions import CertificateVerifyError, TransportError

from webapp.diagnostics import safe_text
from webapp.downloads import RangeRecoveryExhausted, cookie_rejection


def retry_after(value, now=None):
    now = time.time() if now is None else now
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(str(value)).timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return None
    return min(86400, max(1, seconds)) if math.isfinite(seconds) and seconds >= 0 else None


@dataclass(frozen=True)
class FailureEvidence:
    incident_id: str
    observed_at: float
    source: str
    phase: str
    kind: str
    http_status: int | None
    evidence: str
    retry_after: float | None
    retryable: bool
    message: str
    task_id: str | None = None
    profile_id: str | None = None
    profile_name: str | None = None
    reason: str | None = None

    def public(self):
        return asdict(self)


def exception_chain(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)


def failure_evidence(error, *, phase=None, source=None, task_id=None, profile_id=None, profile_name=None):
    chain = list(exception_chain(error))
    for cause in chain:
        saved = getattr(cause, '_download_evidence', None)
        if isinstance(saved, FailureEvidence):
            saved = replace(saved, phase=phase if saved.phase == 'unknown' and phase else saved.phase,
                            source=source if saved.source == 'unknown' and source else saved.source,
                            task_id=saved.task_id or task_id, profile_id=saved.profile_id or profile_id,
                            profile_name=saved.profile_name or (safe_text(profile_name)[:80] if profile_name else None))
            for member in chain:
                _attach(member, saved)
            return saved
    # URLs and secrets must not take part in classification, either.
    text = '\n'.join(safe_text(str(cause))[:2000] for cause in chain)
    text = re.sub(r'https?://[^\s<>"\']+', '[url]', text)
    lower = text.lower()
    status, evidence = None, 'message'
    delay = None
    for cause in chain:
        response = getattr(cause, 'response', None)
        candidate = (getattr(cause, 'http_status', None) or getattr(cause, 'status', None)
                     or getattr(response, 'status', None) or getattr(response, 'status_code', None)
                     or getattr(cause, 'code', None))
        if type(candidate) is int and 100 <= candidate <= 599 and status is None:
            status, evidence = candidate, 'http_response'
        headers = getattr(cause, 'headers', None) or getattr(response, 'headers', None) or {}
        value = retry_after(getattr(cause, 'retry_after', None) or headers.get('Retry-After') or headers.get('retry-after'))
        delay = max(delay or 0, value) if value else delay
    if status is None:
        match = re.search(r'\bHTTP(?:\s+Error)?[\s:]+([45]\d\d)\b', text, re.I)
        if match:
            status, evidence = int(match[1]), 'http_message'
    result = next((getattr(c, 'result') for c in chain
                   if type(c).__name__ == 'YouTubeAuthRequired'), {})
    rejected_cookie = result.get('reason') == 'cookie_rejected' or cookie_rejection(lower)
    if result or any(getattr(c, 'account_rate_limited', False) for c in chain):
        source = source or 'youtube'
    local_types = {'PipelineBusy', 'DownloadLeaseLost', 'DiskPressure', 'DiskCoordinationBusy',
                   'DownloadEnvironmentRequired', 'LocalDeliveryError'}
    local = any(any(cls.__name__ in local_types for cls in type(c).__mro__) or type(c).__module__.startswith('sqlalchemy') or
                isinstance(c, OSError) and c.errno in (5, 13, 28, 30, 122) for c in chain)
    range_exhausted = any(isinstance(cause, RangeRecoveryExhausted) for cause in chain)
    transient = range_exhausted or any(bool(getattr(c, 'retryable', False)) or isinstance(c, (TimeoutError, ConnectionError))
                    or isinstance(c, TransportError) and not isinstance(c, CertificateVerifyError)
                    or type(c).__name__ == 'WebsiteTimeoutError' for c in chain)
    # yt-dlp may flatten IncompleteRead into its terminal error message before
    # returning a failure code, including responses with no expected byte count.
    # Match that short form only in the downloader's error/retry diagnostic.
    incomplete_read = any(isinstance(c, (IncompleteRead, YtdlpIncompleteRead)) for c in chain) or bool(re.search(
        r'\b\d+ bytes read,\s*\d+ more expected\b|'
        r'\[download\]\s+got error:\s*\d+ bytes read\.\s*'
        r'(?:giving up after \d+ retries|retrying\s*\(\d+/\d+\))', lower))
    no_data = 'did not get any data blocks' in lower
    # These failures occur before an HTTP response and say nothing about the
    # selected account. yt-dlp can preserve the exception or flatten its text.
    network_reason = None
    if status is None:
        if any(isinstance(c, socket.gaierror) for c in chain) or any(term in lower for term in (
                'temporary failure in name resolution', 'name or service not known',
                'failed to resolve', 'getaddrinfo failed', 'nodename nor servname provided')):
            network_reason = 'dns_resolution'
        elif any(isinstance(c, OSError) and (c.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN)
                 or getattr(c, 'winerror', None) in (10050, 10051, 10065)) for c in chain) or any(
                term in lower for term in ('network is unreachable', 'network is down',
                                          'no route to host', 'host is unreachable')):
            network_reason = 'network_unreachable'
    if any(type(c).__name__ in ('OSSUploadError', 'TOSUploadError', 'KS3UploadError') for c in chain):
        kind, source, phase = 'storage_failure', 'oss', 'upload'
    elif local:
        kind, source, evidence = 'local_resource', 'local', 'typed_exception'
    elif any(getattr(c, 'account_rate_limited', False) for c in chain) or 'your account has been rate-limited' in lower:
        kind = 'account_rate_limit'
    elif status == 429:
        kind = 'request_rate_limit'
    elif (result and not transient) or rejected_cookie:
        kind = 'authentication_required'
        phase = phase or 'auth'
    elif any(getattr(c, 'player_extraction_failed', False) for c in chain) and status not in (401, 403):
        kind, phase, evidence = 'extractor_failure', 'resolve', 'typed_exception'
    elif any(getattr(c, 'failure_scope', None) == 'video' for c in chain) or any(term in lower for term in (
            'private video', 'this video is private', 'members-only content', 'not available in your country',
            'requested format is not available', 'drm protected', 'video has been deleted',
            'video has been removed',
            'account associated with this video has been terminated')):
        kind = 'content_restriction'
    elif ('confirm' in lower and 'bot' in lower or 'captcha' in lower or any(phrase in lower for phrase in (
            'your youtube account has been suspended', 'your youtube account has been terminated',
            'your youtube account has been disabled'))):
        kind = 'verification_required'
    elif status in (401, 403):
        kind = 'access_denied'
    elif status in (408, 500, 502, 503, 504) or network_reason or transient or incomplete_read or no_data or any(getattr(c, 'connection_failure', False) for c in chain) or any(term in lower for term in (
            'timed out', 'timeout', 'connection reset', 'connection refused', 'name resolution',
            'connection aborted', 'temporary failure', 'sslerror', 'ssleoferror', 'network is unreachable',
            'remote end closed connection', 'err_connection_', 'err_proxy_connection_', 'err_tunnel_connection_')):
        kind = 'transient_failure'
    else:
        kind = 'unknown'
    retryable = kind in ('request_rate_limit', 'transient_failure', 'extractor_failure') or kind == 'storage_failure' and transient
    if range_exhausted and kind == 'transient_failure':
        retryable = False
    reason = next((getattr(c, 'failure_reason') for c in chain if getattr(c, 'failure_reason', None)), None)
    if kind == 'authentication_required' and rejected_cookie:
        reason = 'cookie_rejected'
    if kind == 'content_restriction' and not reason:
        reason = ('private' if 'private video' in lower or 'this video is private' in lower else
                  'deleted' if 'video has been removed' in lower or 'video has been deleted' in lower else
                  'geo_blocked' if 'not available in your country' in lower else
                  'drm_only' if 'drm protected' in lower and 'only images' in lower else
                  'format_unavailable' if 'requested format is not available' in lower else None)
    if kind == 'transient_failure' and not reason:
        reason = network_reason or ('no_data' if no_data else 'incomplete_response' if incomplete_read else None)
    value = FailureEvidence(uuid.uuid4().hex, time.time(), source or 'unknown', phase or 'unknown', kind,
                            status, evidence, delay, retryable, safe_text(str(error))[:1000],
                            task_id, profile_id, safe_text(profile_name)[:80] if profile_name else None, reason)
    for cause in chain:
        _attach(cause, value)
    return value


def _attach(error, value):
    try:
        error._download_evidence = value
    except (AttributeError, TypeError):
        pass


@dataclass(frozen=True)
class RecoveryPolicy:
    action: str = 'none'
    delay: float = 0
    manual: bool = False
    targets: tuple[str, ...] = ()


def recovery_policy(failure, config, *, youtube=True):
    if (youtube and config.get('youtube_cookie_pool') and failure.profile_id
            and failure.kind in ('account_rate_limit', 'request_rate_limit')):
        delay = max(3600 if failure.kind == 'account_rate_limit' else
                    int(config.get('youtube_throttle_cooldown', 300)), failure.retry_after or 0)
        return RecoveryPolicy('cooldown', delay, False, ('session',))
    if (youtube and config.get('youtube_cookie_pool') and failure.profile_id
            and failure.kind in ('authentication_required', 'verification_required')):
        return RecoveryPolicy('halt', manual=True, targets=('session',))
    if failure.kind in ('account_rate_limit', 'authentication_required', 'verification_required'):
        targets = ('execution',)
        return RecoveryPolicy('halt', max(3600, failure.retry_after or 0), True, targets)
    if failure.kind == 'request_rate_limit':
        return RecoveryPolicy('cooldown', max(int(config.get('youtube_throttle_cooldown', 300)) if youtube else 30,
                                               failure.retry_after or 0), targets=('task',))
    if failure.kind == 'transient_failure':
        # Transport faults never change account pacing or recovery observations.
        # Server responses get a task delay; repeated 5xx may briefly pause the
        # source service. Retry-After is still honored by task settlement.
        if failure.http_status in (408, 500, 502, 503, 504):
            return RecoveryPolicy('retry', max(15, failure.retry_after or 0),
                                  targets=('task', 'source') if failure.http_status >= 500 else ('task',))
        return RecoveryPolicy()
    if failure.kind == 'extractor_failure':
        return RecoveryPolicy('retry', max(60, failure.retry_after or 0), targets=('task',))
    return RecoveryPolicy()


def cooldown_deadline(error, stamp, delay):
    """All layers handling one exception share a deadline; waits are not added."""
    base = getattr(error, '_download_cooldown_base', stamp)
    until = max(getattr(error, '_download_cooldown_until', 0), base + delay)
    try:
        error._download_cooldown_base = base
        error._download_cooldown_until = until
        error._download_recovery_delay = until - base
    except (AttributeError, TypeError):
        pass
    return until


def remember_decision(state, failure, *, layer, scope, action, until=0, manual=False, stamp=None):
    record = dict(incident_id=failure.incident_id, time=time.time() if stamp is None else stamp,
                  layer=layer, scope=scope, action=action, until=until, manual=manual,
                  failure=failure.public())
    history = [r for r in state.get('decisions', [])
               if (r.get('incident_id'), r.get('layer')) != (failure.incident_id, layer)]
    state['decisions'] = [*history[-7:], record]
    state['last_decision'] = record
    return record


def execution_decision(store, db, identity, *, error=None, stamp=None):
    """Persist/clear an executor stop in the same transaction as its control flag."""
    import hashlib
    import json
    from sqlalchemy import select
    from webapp.database import download_resources
    stamp = time.time() if stamp is None else stamp
    key = hashlib.sha256(('execution:' + identity).encode()).hexdigest()
    from webapp.notifications import system_issue
    system_issue(store, db, identity, 'execution', dict(headline='实例停止领取，需要处理执行条件',
        phase='执行环境与登录检查', reason=safe_text(str(error))[:1000],
        next_step='检查账号、实例下载环境与运行日志；处理后重新启动任务。') if error is not None else None)
    if error is not None:
        store.db.ensure(db, download_resources, {'key': key, 'state': '{}'})
    raw = db.execute(select(download_resources.c.state).where(download_resources.c.key == key).with_for_update()).scalar_one_or_none()
    if raw is None:
        return
    state = json.loads(raw)
    state['active'] = error is not None
    if error is not None:
        if not isinstance(error, BaseException):
            error = RuntimeError(str(error))
        failure = failure_evidence(error)
        remember_decision(state, failure, layer='execution', scope='当前实例停止领取',
            action='halt', until=getattr(error, '_download_cooldown_until', 0), manual=True, stamp=stamp)
    else:
        state['recovered_at'] = stamp
    db.execute(download_resources.update().where(download_resources.c.key == key).values(state=json.dumps(state)))
