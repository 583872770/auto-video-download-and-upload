"""直链分块先持久化，收齐后按租约解析。清单分片与发布进度原子提交。"""
import gzip
import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
import zlib
from pathlib import Path

from webapp.disk_budget import file_lock

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import Conflict

from webapp.database import batches, dataset_jobs as jobs, dataset_job_profiles as profiles, dataset_objects as objects
from webapp.database import (link_failures, link_import_chunks as chunks, link_imports as uploads,
                             link_manifest_chunks as manifests)
from webapp.statistics import stamp
from webapp.tasks.datasets import link_manifest
from webapp.tasks.datasets.sources.links import parse_chunk
from webapp.tasks.datasets.transfer import clock, transaction
from webapp.throughput import resource_limits


CHUNK_BYTES = 4 * 1024**2
MAX_COMPRESSED_BYTES = 5 * 1024**2
TTL = 24 * 3600
LEASE = 90
QUEUE_HIGH_WATER = 5000
QUEUE_LOW_WATER = 3000
QUEUE_BATCH = 2000
LOGGER = logging.getLogger(__name__)


def create_job(db, store, token, settings, total=0):
    job = settings['job']
    db.execute(batches.insert().values(id=token, seq=store.db.sequence(db, 'batch'),
                                       created_at=stamp(), name=job['name']))
    db.execute(jobs.insert().values(**job, id=token, total=total, state='draft', created_at=clock(db, store)))
    db.execute(profiles.insert().values(job_id=token, **settings['profile']))


def begin(db, store, username, token, size, settings):
    if type(size) is not int or not 0 < size < 2**53:
        raise ValueError('请选择非空的 TXT 文件。')
    configured = os.environ.get('VIDEO_LINK_IMPORT_ROOT')
    spool_root = Path(configured).resolve() if configured else store.directory / 'link-import-spool'
    spool_root.mkdir(parents=True, exist_ok=True)
    required = max(512 * 1024**2, size * 6)
    available = shutil.disk_usage(spool_root).free
    if available < required:
        raise ValueError(f'链接清单导入需要至少 {required // 1024**3 + 1} GiB 暂存空间，'
                         f'当前可用约 {available // 1024**3} GiB。')
    db.execute(uploads.insert().values(job_id=token, username=username, size=size, state='uploading',
        name=settings['job']['name'], settings=json.dumps(settings, ensure_ascii=False),
        expires_at=clock(db, store) + TTL))
    return dict(id=token, chunk_bytes=CHUNK_BYTES)


def progress(store, username):
    with store.connect() as db:
        c = uploads.c
        rows = db.execute(select(c.job_id.label('id'), c.name, c.size, c.received, c.processed, c.lines,
            c.files, c.written, c.duplicates, c.state, c.phase, c.error).where(c.username == username, c.state != 'cancelled',
            (c.state != 'published') | select(jobs.c.id).where(jobs.c.id == c.job_id, jobs.c.state != 'deleted').exists(),
            (c.expires_at > clock(db, store)) | c.state.in_(('importing', 'published'))).order_by(c.id.desc())).mappings()
        return [dict(row) for row in rows]


def unpack(payload):
    # 限制解压后的实际字节数，拒绝截断、拼接以及超过上限的 gzip 流。
    try:
        decoder = zlib.decompressobj(31)
        raw = decoder.decompress(payload, CHUNK_BYTES + 1)
    except zlib.error:
        raise ValueError('压缩分块无效。') from None
    if not decoder.eof or decoder.unused_data or not 0 < len(raw) <= CHUNK_BYTES:
        raise ValueError('压缩分块不完整或解压后超过 4 MiB。')
    return raw


def append(store, username, token, offset, payload, compressed=False):
    if not payload or len(payload) > (MAX_COMPRESSED_BYTES if compressed else CHUNK_BYTES) or offset is None or offset < 0:
        raise ValueError('清单分块大小或偏移无效。')
    raw = unpack(payload) if compressed else payload
    digest = hashlib.sha256(raw).hexdigest()
    end = offset + len(raw)
    if not compressed:
        payload = gzip.compress(raw, compresslevel=1)
    with transaction(store) as db:
        upload = db.execute(select(uploads).where(uploads.c.job_id == token,
            uploads.c.username == username).with_for_update()).first()
        now = clock(db, store)
        if not upload or upload.state == 'cancelled' or (upload.state == 'uploading' and upload.expires_at <= now):
            raise Conflict('上传已失效，请重新提交。')
        # 最后一块和导入状态原子提交，浏览器在确认收齐后即可退出。
        if end == upload.received and digest == upload.last_digest:
            return dict(received=end)
        if upload.state != 'uploading' or offset != upload.received or end > upload.size:
            raise Conflict('上传进度不一致，请检查任务中心。')
        if end < upload.size and not raw.endswith((b'\n', b'\r')):
            raise ValueError('清单分块必须以完整的行结束。')
        db.execute(chunks.insert().values(import_id=upload.id, start_byte=offset, payload=payload))
        db.execute(uploads.update().where(uploads.c.id == upload.id).values(received=end, last_digest=digest,
            state='importing' if end == upload.size else 'uploading', expires_at=now + TTL))
    return dict(received=end)


def control(store, username, token, retry=False):
    with transaction(store) as db:
        row = db.execute(select(uploads).where(uploads.c.job_id == token,
            uploads.c.username == username).with_for_update()).first()
        now = clock(db, store)
        if not row or row.state == 'cancelled':
            if retry:
                raise Conflict('导入已失效。')
            return
        if row.state == 'published':
            raise Conflict('任务已创建，请刷新任务列表。')
        if not retry and row.state not in ('uploading', 'importing', 'failed'):
            return
        if retry:
            if row.state != 'failed' or row.expires_at <= now:
                raise Conflict('当前状态不能重试。')
            values = dict(state='importing', error=None, expires_at=now + TTL)
        else:
            values = dict(state='cancelled', expires_at=now + LEASE, lease_until=now + LEASE)
        values['owner'] = None
        db.execute(uploads.update().where(uploads.c.id == row.id).values(**values))


def scratch_directory(store, upload):
    configured = os.environ.get('VIDEO_LINK_IMPORT_ROOT')
    root = Path(configured).resolve() if configured else store.directory / 'link-import-spool'
    path = root / f'{upload.job_id}-{upload.id}'
    path.mkdir(parents=True, exist_ok=True)
    return path


def update_progress(store, upload, owner, *, processed=None, lines=None, phase=None):
    values = {}
    if processed is not None:
        values['processed'] = processed
    if lines is not None:
        values['lines'] = lines
    if phase is not None:
        values['phase'] = phase
    with transaction(store) as db:
        values['lease_until'] = clock(db, store) + LEASE
        return db.execute(uploads.update().where(uploads.c.id == upload.id, uploads.c.owner == owner,
            uploads.c.state == 'importing', uploads.c.lease_until > clock(db, store)).values(**values)).rowcount == 1


class ImportLeaseLost(Exception):
    pass


def owned_row(db, store, upload, owner):
    row = db.execute(select(uploads).where(uploads.c.id == upload.id,
        uploads.c.owner == owner, uploads.c.state == 'importing').with_for_update()).first()
    if not row or row.lease_until <= clock(db, store):
        raise ImportLeaseLost()
    return row


def prepare(store, upload, owner, root, lost):
    def guard():
        if lost.is_set():
            raise ImportLeaseLost()
        link_manifest.space_guard(root)

    def report(**values):
        if not update_progress(store, upload, owner, **values):
            raise ImportLeaseLost()

    final = root / 'sorted.tsv'
    if upload.first_seq and final.exists() and final.stat().st_size >= upload.file_offset:
        return final, upload.files, upload.lines, upload.files + upload.duplicates
    report(phase='parsing')
    paths = []
    offset = lines = valid = 0
    while offset < upload.size:
        guard()
        path = root / f'{offset}.gz'
        if path.exists():
            with gzip.open(path, 'rb') as stream:
                end, lines, count = map(int, stream.readline().split())
        else:
            # 不在解析或排序期间持有数据库连接，单次只读取一块上传内容。
            with store.connect() as db:
                payload = db.execute(select(chunks.c.payload).where(
                    chunks.c.import_id == upload.id, chunks.c.start_byte == offset)).scalar()
            if not payload:
                raise ValueError('上传分片缺失，请重新提交。')
            raw = unpack(payload)
            end = offset + len(raw)
            entries, lines = parse_chunk(raw, offset, lines)
            count = len(entries)
            link_manifest.checkpoint(path, entries, end, lines)
            del entries, raw
            report(processed=end, lines=lines)
        if not offset < end <= upload.size:
            raise ValueError('上传分片长度不一致。')
        offset = end
        valid += count
        paths.append(path)
    report(phase='deduplicating', processed=offset, lines=lines)
    memory = resource_limits()['memory_available']
    budget = max(8 * 1024**2, min(64 * 1024**2, memory // 12))
    # 同一暂存盘上只允许一个排序者，崩溃遗留的中间文件不能当成检查点。
    work = root / 'work'
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    try:
        total = link_manifest.build(paths, work, guard, budget, work / 'final')
        if not total:
            raise ValueError('TXT 文件中没有下载链接。')
        (work / 'final').replace(final)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return final, total, lines, valid


def renew_import(store, upload, owner, stop, lost):
    while not stop.wait(20):
        try:
            if not update_progress(store, upload, owner):
                lost.set()
                return
        except Exception:
            lost.set()
            return


def publish_manifest(store, upload, owner, path, total, lines, valid):
    from webapp.tasks.datasets.object_ids import allocate

    with transaction(store) as db:
        row = owned_row(db, store, upload, owner)
        if row.first_seq and (row.files != total or row.lines != lines):
            raise ValueError('清单重建结果与已提交分片不一致。')
        first = row.first_seq or allocate(db, store, total)
        db.execute(uploads.update().where(uploads.c.id == row.id).values(phase='building_manifest',
            files=total, duplicates=valid - total, lines=lines, first_seq=first,
            lease_until=clock(db, store) + LEASE))
    written, offset, chunk_no = row.written, row.file_offset, row.next_chunk
    with path.open('rb') as stream:
        stream.seek(offset)
        block, used = [], 0
        for raw in stream:
            number, url, name = raw[:-1].decode().split('\t')
            item = link_manifest.encoded(dict(seq=first + written + len(block), line=int(number),
                                              url=url, path=name))
            if block and (used + len(item) > CHUNK_BYTES or len(block) >= 2000):
                commit_manifest_chunk(store, upload, owner, chunk_no, first + written, block, offset)
                written += len(block)
                chunk_no += 1
                block, used = [], 0
            block.append(item)
            used += len(item)
            offset += len(raw)
        if block:
            commit_manifest_chunk(store, upload, owner, chunk_no, first + written, block, offset)
            written += len(block)
    with transaction(store) as db:
        row = owned_row(db, store, upload, owner)
        if written != total or row.written != total:
            raise ValueError('清单排序结果数量不一致，请重试。')
        create_job(db, store, upload.job_id, json.loads(row.settings), total)
        db.execute(uploads.update().where(uploads.c.id == row.id).values(
            state='published', phase='ready', expires_at=0, owner=None, lease_until=0, error=None))


def commit_manifest_chunk(store, upload, owner, chunk_no, first_seq, records, offset):
    payload = gzip.compress(b''.join(records), compresslevel=1)
    with transaction(store) as db:
        row = owned_row(db, store, upload, owner)
        if (row.next_chunk != chunk_no or row.first_seq + row.written != first_seq
                or offset <= row.file_offset or row.written + len(records) > row.files):
            raise ValueError('清单分片进度不一致。')
        db.execute(manifests.insert().values(job_id=upload.job_id, chunk_no=chunk_no, first_seq=first_seq,
            last_seq=first_seq + len(records) - 1, row_count=len(records), payload=payload))
        # 分片和断点原子提交。失主不会重复写入，也不会删除接管者的工作。
        db.execute(uploads.update().where(uploads.c.id == upload.id).values(
            next_chunk=chunk_no + 1, written=row.written + len(records), file_offset=offset,
            lease_until=clock(db, store) + LEASE))


def manifest_records(db, job_id, sequences, *, max_chunks=None):
    # 按序号范围索引倒查一个分片，不扫过两个稀疏失败项之间的全部清单。
    found = {}
    end = -1
    for seq in sorted(set(sequences)):
        if seq > end:
            if max_chunks == 0:
                break
            if max_chunks is not None:
                max_chunks -= 1
            shard = db.execute(select(manifests).where(manifests.c.job_id == job_id,
                manifests.c.first_seq <= seq).order_by(manifests.c.first_seq.desc()).limit(1)).first()
            if not shard or seq > shard.last_seq:
                raise ValueError('失败记录对应的清单分片不完整。')
            rows = link_manifest.checked_rows(shard)
            end = shard.last_seq
        found[seq] = rows[seq - shard.first_seq]
    return found


def failure_generation(cursor):
    return json.loads(cursor or '{}').get('generation', 0)


def retry_link_failures(db, job, file_seq):
    # 任务行锁与结算串行。批量重试仅切换轮次，本轮再次失败的文件不会循环重入。
    cursor = json.loads(job['cursor'] or '{}')
    current = cursor.get('generation', 0)
    if file_seq is None:
        cursor['generation'] = current + 1
        count = job['failed']
    else:
        count = db.execute(link_failures.update().where(link_failures.c.job_id == job['id'],
            link_failures.c.object_seq == file_seq, link_failures.c.generation == current)
            .values(generation=-1)).rowcount
    if count:
        cursor['pending_retry'] = cursor.get('pending_retry', 0) + count
        db.execute(jobs.update().where(jobs.c.id == job['id']).values(cursor=json.dumps(cursor)))
    return count


def enqueue_rows(db, job_id, items):
    rows = [dict(seq=item['seq'], job_id=job_id, path=item['path'],
        path_hash=hashlib.sha256(item['path'].encode()).hexdigest(), content_hash='',
        source_meta=json.dumps(dict(line=item['line'], size_estimated=True)), url=item['url'],
        size=0, state='queued', attempts=0) for item in items]
    for start in range(0, len(rows), QUEUE_BATCH):
        db.execute(objects.insert(), rows[start:start + QUEUE_BATCH])


def fill_queue(db, job):
    # 调用方已锁任务行。已加载量减去已结算和等待重试的数量即活跃量，无需每次领取 COUNT。
    job_id = job['id']
    cursor = json.loads(job['cursor'] or '{}')
    loaded = cursor.get('loaded', 0)
    pending = cursor.get('pending_retry', 0)
    active = loaded - job['completed'] - job['failed'] - pending
    if active >= QUEUE_LOW_WATER or (not pending and loaded == job['total']):
        return
    slots = QUEUE_HIGH_WATER - active
    if pending:
        f = link_failures.c
        seqs = db.execute(select(f.object_seq).where(f.job_id == job_id,
            f.generation < cursor.get('generation', 0)).order_by(f.generation, f.object_seq)
            .limit(min(slots, QUEUE_BATCH))).scalars().all()
        records = manifest_records(db, job_id, seqs, max_chunks=3)
        if not records:
            raise ValueError('重试队列与任务计数不一致。')
        enqueue_rows(db, job_id, records.values())
        db.execute(link_failures.delete().where(f.job_id == job_id, f.object_seq.in_(list(records))))
        cursor['pending_retry'] = pending - len(records)
    else:
        # 每次至多解压三片。补队列与分片偏移、任务计数在同一事务提交。
        for _ in range(3):
            shard = db.execute(select(manifests).where(manifests.c.job_id == job_id,
                manifests.c.queued == 0).order_by(manifests.c.chunk_no).limit(1)).first()
            if not shard:
                raise ValueError('直链清单缺失。')
            start = shard.queued_offset
            selected = link_manifest.checked_rows(shard)[start:start + slots]
            if not selected:
                raise ValueError('清单游标无效。')
            enqueue_rows(db, job_id, selected)
            end = start + len(selected)
            db.execute(manifests.update().where(manifests.c.job_id == job_id,
                manifests.c.chunk_no == shard.chunk_no).values(queued_offset=end, queued=int(end == shard.row_count)))
            loaded += len(selected)
            slots -= len(selected)
            if slots == 0 or loaded == job['total']:
                break
        cursor['loaded'] = loaded
    db.execute(jobs.update().where(jobs.c.id == job_id).values(cursor=json.dumps(cursor)))


def claim_chunk(store):
    # 每次领取一个上传任务，超时后可由其他实例用原始上传块重建。
    with transaction(store) as db:
        now = clock(db, store)
        row = db.execute(select(uploads).where(uploads.c.state == 'importing',
            uploads.c.lease_until <= now)
            .order_by(uploads.c.lease_until, uploads.c.id).limit(1).with_for_update(skip_locked=True)).first()
        if not row:
            return None
        owner = uuid.uuid4().hex
        db.execute(uploads.update().where(uploads.c.id == row.id).values(owner=owner, lease_until=now + LEASE))
        return row, owner


def process_next(store):
    claim = claim_chunk(store)
    if not claim:
        return False
    upload, owner = claim
    owned = (uploads.c.id == upload.id) & (uploads.c.owner == owner) & (uploads.c.state == 'importing')
    stop = threading.Event()
    lost = threading.Event()
    heartbeat = threading.Thread(target=renew_import, args=(store, upload, owner, stop, lost),
                                 name='link-import-lease', daemon=True)
    heartbeat.start()
    terminal = False
    root = None
    try:
        root = scratch_directory(store, upload)
        with file_lock(root / 'sort.lock', blocking=True) as acquired:
            if not acquired or not update_progress(store, upload, owner):
                raise ImportLeaseLost()
            result = prepare(store, upload, owner, root, lost)
            publish_manifest(store, upload, owner, *result)
            terminal = True
    except Exception as error:
        if isinstance(error, ImportLeaseLost):
            return True
        if isinstance(error, OperationalError):
            code = error.orig.args[0] if getattr(error.orig, 'args', ()) else None
            if code in (1205, 1213, 2006, 2013, 2055):
                LOGGER.warning('直链导入数据库临时中断，记录 %s，MySQL 错误码 %s，等待租约后恢复',
                               upload.id, code)
                return True
        # 只向页面返回解析器生成的错误，不保存可能含签名地址的 SQL 异常文本。
        message = str(error) if isinstance(error, ValueError) else '导入中断，请在 24 小时内点击重试，无需重新上传。'
        LOGGER.warning('直链导入中断，记录 %s，异常类型 %s', upload.id, type(error).__name__)
        with transaction(store) as db:
            db.execute(uploads.update().where(owned, uploads.c.lease_until > clock(db, store)).values(state='failed', owner=None, lease_until=0,
                error=message[:256], expires_at=clock(db, store) + TTL))
    finally:
        stop.set()
        heartbeat.join()
        if terminal and root is not None:
            shutil.rmtree(root, ignore_errors=True)
    return True


def start_worker(store):
    def run():
        while True:
            try:
                if not process_next(store):
                    time.sleep(3)
            except Exception as error:
                LOGGER.warning('直链导入服务稍后重试（%s）', type(error).__name__)
                time.sleep(5)

    threading.Thread(target=run, name='link-import', daemon=True).start()


def clean_expired(store, seconds=1):
    # 只清理过期导入。每批重新锁定上传行，限制单次占用清理线程的时长。
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        with transaction(store) as db:
            upload = db.execute(select(uploads).where(uploads.c.expires_at <= clock(db, store),
                uploads.c.lease_until <= clock(db, store), uploads.c.state != 'importing')
                .order_by(uploads.c.expires_at, uploads.c.id).limit(1).with_for_update(skip_locked=True)).first()
            if not upload:
                return
            parts = db.execute(select(chunks.c.start_byte).where(chunks.c.import_id == upload.id)
                               .order_by(chunks.c.start_byte).limit(2)).scalars().all()
            if parts:
                db.execute(chunks.delete().where(chunks.c.import_id == upload.id,
                                                 chunks.c.start_byte.in_(parts)))
                continue
            if upload.state != 'published':
                if db.execute(select(jobs.c.id).where(jobs.c.id == upload.job_id)).first():
                    raise RuntimeError('待回收清单已关联任务，停止回收。')
                ids = db.execute(select(manifests.c.chunk_no).where(
                    manifests.c.job_id == upload.job_id).order_by(manifests.c.chunk_no).limit(2)).scalars().all()
                if ids:
                    db.execute(manifests.delete().where(manifests.c.job_id == upload.job_id,
                                                        manifests.c.chunk_no.in_(ids)))
                    continue
            db.execute(uploads.delete().where(uploads.c.id == upload.id))
            directory = scratch_directory(store, upload)
        shutil.rmtree(directory, ignore_errors=True)
