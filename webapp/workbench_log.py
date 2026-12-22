"""按实例保留工作台的第三方请求滚动日志。"""
from collections import Counter, defaultdict, deque
from datetime import datetime
from hashlib import sha256
from threading import Lock
import time

from webapp.config.schema import SETTINGS


LOG_LINES = SETTINGS['workbench_log_lines']
MAX_LINES = LOG_LINES.limits[1]


class WorkbenchLog:
    def __init__(self):
        self.lock = Lock()
        self.lines = deque(maxlen=MAX_LINES)
        self.request_results = defaultdict(Counter)

    def write(self, text):
        # 在同一把锁内追加请求日志，多个下载线程按记录时间进入同一个滚动窗口。
        with self.lock:
            self.lines.append((time.time(), text))

    def count_result(self, purpose, result, status):
        # 请求结束时只更新计数，滚动日志覆盖旧行后仍保留本次运行的统计。
        with self.lock:
            counts = self.request_results[purpose]
            counts[result] += 1
            if result == 'failed' and status == '429':
                counts['limited'] += 1

    def snapshot(self, limit, revision):
        with self.lock:
            latest = tuple(self.lines)[-limit:]
            request_stats = [{'purpose': purpose, 'success': counts['success'], 'failed': counts['failed'],
                              'limited': counts['limited'], 'redirected': counts['redirected']}
                             for purpose, counts in sorted(self.request_results.items())]
        text = '\n'.join(f'{datetime.fromtimestamp(stamp).isoformat(sep=" ", timespec="milliseconds")} {message}'
                         for stamp, message in latest)
        current = sha256(text.encode('utf-8')).hexdigest()
        result = {'limit': limit, 'count': len(latest), 'revision': current, 'request_stats': request_stats}
        if revision != current:
            result['text'] = text
        return result
