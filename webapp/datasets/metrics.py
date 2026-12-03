"""按下载实例采样源站流量，并保存当前数据集会话的结算字节数。"""
from collections import deque
import json
import threading
import time
import uuid

from sqlalchemy import select

from webapp.database import settings
from webapp.source_admission import DATASET_ACTIVE_STATES, dataset_files_in_flight


class DownloadMeter:
    def __init__(self):
        self.lock = threading.Lock()
        self.buckets = deque(maxlen=5)

    def received(self, size):
        if size <= 0:
            return
        with self.lock:
            second = int(time.monotonic())
            if self.buckets and self.buckets[-1][0] == second:
                self.buckets[-1][1] += size
            else:
                self.buckets.append([second, size])

    def speed(self):
        with self.lock:
            second = int(time.monotonic())
            return sum(size for bucket, size in self.buckets if second - 4 <= bucket < second) / 4


def session_prefix(job):
    return f'dataset_session:{job}:'


def session_key(job, instance):
    return session_prefix(job) + instance


def read_session(db, job, instance):
    value = db.execute(select(settings.c.value).where(
        settings.c.key == session_key(job, instance))).scalar_one_or_none()
    return json.loads(value) if value else None


def start_session(db, store, job, instance, stamp):
    session = dict(id=uuid.uuid4().hex, started_at=stamp, bytes=0)
    db.execute(store.db.upsert(settings, dict(key=session_key(job, instance),
                                            value=json.dumps(session)), ['key']))
    return session


def record_delivery(db, job, instance, session_id, size):
    # 调用方持有任务行锁。暂停后恢复会替换会话，旧租约的回执仍进入 24 小时账本。
    session = read_session(db, job, instance)
    if session and session['id'] == session_id:
        session['bytes'] += size
        db.execute(settings.update().where(settings.c.key == session_key(job, instance))
                   .values(value=json.dumps(session)))


def session_status(db, job, instance, stamp):
    if not job['selected_here'] or job['state'] not in DATASET_ACTIVE_STATES:
        return None
    session = read_session(db, job['id'], instance)
    if not session:
        return None
    if job['paused'] and not db.execute(select(dataset_files_in_flight(
            stamp, [instance], job_id=job['id']))).scalar_one():
        return None
    elapsed = max(0, stamp - session['started_at'])
    return dict(output_mbps=(session['bytes'] * 8 / elapsed / 1e6) if elapsed else 0,
                file_bytes_exact=str(session['bytes']))
