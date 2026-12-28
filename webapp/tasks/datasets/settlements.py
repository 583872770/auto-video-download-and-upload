"""直链文件批量结算。等待提交时，传输线程仍持有原文件的续租和取消上下文。"""
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import time

from webapp.tasks.datasets.activity import FileActivity


LINK_BATCH = 16
COLLECT_SECONDS = .008


@dataclass
class FileResult:
    item: dict
    owner: str
    error: Exception | None = None
    space: bool = False
    destination_blocked: bool = False
    stopped: bool = False
    source_url: str | None = None
    activity: FileActivity | None = None
    placeholder: Path | None = None


class LinkWriter:
    def __init__(self, commit):
        self.commit = commit
        self.queue = Queue(maxsize=LINK_BATCH * 4)
        self.thread = Thread(target=self._run, name='link-settlements', daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        # 外层先等文件线程退出，确保不会在最后一次提交之后又收到新的结果。
        self.queue.put(None)
        self.thread.join()

    def submit(self, job_id, result):
        done = Future()
        self.queue.put((job_id, result, done))
        return done.result()

    def _run(self):
        while True:
            first = self.queue.get()
            if first is None:
                return
            # 上一批写库期间新结果已在排队。最多再等一个短窗口，不等待慢文件。
            deadline = time.monotonic() + COLLECT_SECONDS
            batch = [first]
            while len(batch) < LINK_BATCH:
                try:
                    batch.append(self.queue.get(timeout=max(0, deadline - time.monotonic())))
                except Empty:
                    break
            self._commit_batch(batch)
            del batch, first

    def _commit_batch(self, batch):
        groups = {}
        for job_id, result, done in batch:
            groups.setdefault(job_id, []).append((result, done))
        for job_id, entries in groups.items():
            try:
                signals = self.commit(job_id, [result for result, _ in entries])
                # 回调契约异常也必须唤醒所有等待者，避免唯一写线程退出后续租一直持续。
                if len(signals) != len(entries):
                    raise RuntimeError('直链结算返回的文件数不一致。')
            except Exception as exc:
                for _, done in entries:
                    done.set_exception(exc)
            else:
                for (_, done), signal in zip(entries, signals, strict=True):
                    if isinstance(signal, Exception):
                        done.set_exception(signal)
                    else:
                        done.set_result(signal)
