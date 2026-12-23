"""直链分块先持久化，收齐后按租约解析。对象、去重键和处理游标一起提交。"""
import gzip
import hashlib
import json
import logging
import threading
import time
import uuid
import zlib

from sqlalchemy import select
from werkzeug.exceptions import Conflict

from webapp.database import batches, dataset_jobs as jobs, dataset_job_profiles as profiles, dataset_objects as objects
from webapp.database import link_import_chunks as chunks, link_import_keys as keys, link_imports as uploads
from webapp.statistics import stamp
from webapp.tasks.datasets.sources.links import parse_chunk
from webapp.tasks.datasets.transfer import clock, transaction
from webapp.throughput import resource_limits


CHUNK_BYTES = 4 * 1024**2
MAX_COMPRESSED_BYTES = 5 * 1024**2
TTL = 24 * 3600
LEASE = 90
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
    db.execute(uploads.insert().values(job_id=token, username=username, size=size, state='uploading',
        name=settings['job']['name'], settings=json.dumps(settings, ensure_ascii=False),
        expires_at=clock(db, store) + TTL))
    return dict(id=token, chunk_bytes=CHUNK_BYTES)


def progress(store, username):
    with store.connect() as db:
        c = uploads.c
        rows = db.execute(select(c.job_id.label('id'), c.name, c.size, c.received, c.processed, c.lines,
            c.files, c.duplicates, c.state, c.error).where(c.username == username, c.state != 'cancelled',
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
            values = dict(state='cancelled', expires_at=0)
        db.execute(uploads.update().where(uploads.c.id == row.id).values(**values, owner=None, lease_until=0))


def fingerprint(value):
    return hashlib.blake2b(value.encode(), digest_size=16).digest()


def existing(db, upload, candidates):
    found = set()
    values = sorted(candidates)
    step = 2000 if db.dialect.name == 'mysql' else 800
    for i in range(0, len(values), step):
        found.update(db.execute(select(keys.c.fingerprint).where(
            keys.c.import_id == upload.id, keys.c.fingerprint.in_(values[i:i + step]))).scalars())
    return found


def insert_batch(db, upload, entries):
    # 将地址和初始文件名合并查重，只对发生冲突的文件名再次查询。
    unique = {}
    for line, url, stem, ext in entries:
        unique.setdefault(fingerprint('u' + url), (line, url, stem, ext))
    names = {}
    reserved = set()
    pending = unique.copy()
    attempt = 0
    while pending:
        candidates = {}
        for key, (line, _, stem, ext) in pending.items():
            suffix = '' if not attempt else f'_{line}' if attempt == 1 else f'_{line}_{attempt}'
            name = stem + suffix + ext
            candidates[key] = (name, fingerprint('n' + name.casefold()))
        check = {digest for _, digest in candidates.values()} - reserved
        if not attempt:
            check.update(unique)
        taken = existing(db, upload, check)
        for key, (name, digest) in candidates.items():
            if not attempt and key in taken:
                del pending[key]
                continue
            if digest in reserved or digest in taken:
                continue
            names[key] = name
            reserved.add(digest)
            del pending[key]
        attempt += 1
    if not names:
        return 0
    db.execute(keys.insert(), [dict(import_id=upload.id, fingerprint=value)
                               for value in sorted(reserved | names.keys())])
    rows = []
    for key, (line, url, _, _) in unique.items():
        if key in names:
            name = names[key]
            rows.append(dict(job_id=upload.job_id, path_hash=hashlib.sha256(name.encode()).hexdigest(),
                path=name, content_hash='', source_meta=json.dumps(dict(line=line, size_estimated=True)),
                url=url, size=0))
    db.execute(objects.insert(), rows)
    return len(rows)


def claim_chunk(store):
    # 每次领取一个压缩块，超时后其他实例可从已提交字节继续，未处理的块始终保留。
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


def batch_limit(limits):
    # 大块仅用于传输。内存紧张或单核实例缩小事务，也缩短取消时等待上传行锁的时间。
    if limits['memory_available'] < 256 * 1024**2 or limits['cpu_cores'] < 1.5:
        return 128 * 1024
    return 512 * 1024


def process_next(store):
    claim = claim_chunk(store)
    if not claim:
        return False
    upload, owner = claim
    owned = (uploads.c.id == upload.id) & (uploads.c.owner == owner) & (uploads.c.state == 'importing')
    try:
        with store.connect() as db:
            chunk = db.execute(select(chunks).where(chunks.c.import_id == upload.id)
                               .order_by(chunks.c.start_byte).limit(1)).first()
        if not chunk:
            raise ValueError('缺少上传分块，请重新提交。')
        raw = unpack(chunk.payload)
        pos = upload.processed - chunk.start_byte
        if not 0 <= pos < len(raw):
            raise ValueError('导入进度与分块不一致，请重新提交。')
        lines = upload.lines
        limit = batch_limit(resource_limits())
        while pos < len(raw):
            end = min(pos + limit, len(raw))
            if end < len(raw):
                # 不切断多字节字符和 CRLF。异常超长行交由解析器给出行号。
                boundary = max(raw.rfind(b'\n', pos, end), raw.rfind(b'\r', pos, end))
                if boundary < pos:
                    raise ValueError(f'第 {lines + 1} 行过长，请检查换行和链接长度。')
                end = boundary + 1
                if raw[boundary:end + 1] == b'\r\n':
                    end += 1
            entries, lines = parse_chunk(raw[pos:end], chunk.start_byte + pos, lines)
            with transaction(store) as db:
                # 先锁上传行再写去重键和对象。取消或换主后旧线程不能提交，也不能发布。
                row = db.execute(select(uploads).where(owned).with_for_update()).first()
                if not row or row.processed != chunk.start_byte + pos or row.lease_until <= clock(db, store):
                    return True
                added = sum(insert_batch(db, row, entries[i:i + 4000]) for i in range(0, len(entries), 4000))
                processed = chunk.start_byte + end
                values = dict(processed=processed, lines=lines, files=row.files + added,
                              duplicates=row.duplicates + len(entries) - added, lease_until=clock(db, store) + LEASE)
                if end == len(raw):
                    db.execute(chunks.delete().where(chunks.c.import_id == row.id,
                                                     chunks.c.start_byte == chunk.start_byte))
                    values.update(owner=None, lease_until=0)
                if processed == row.size:
                    if not values['files']:
                        raise ValueError('TXT 文件中没有下载链接。')
                    create_job(db, store, row.job_id, json.loads(row.settings), values['files'])
                    values.update(state='published', expires_at=0)
                db.execute(uploads.update().where(owned).values(**values))
            pos = end
    except Exception as error:
        # 只向页面返回解析器生成的错误，不保存可能含签名地址的 SQL 异常文本。
        message = str(error) if isinstance(error, ValueError) else '导入异常，请检查数据库资源后重试。'
        LOGGER.warning('直链导入中断，记录 %s，异常类型 %s', upload.id, type(error).__name__)
        with transaction(store) as db:
            db.execute(uploads.update().where(owned).values(state='failed', owner=None, lease_until=0,
                error=message[:256], expires_at=clock(db, store) + TTL))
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
                uploads.c.state != 'importing')
                .order_by(uploads.c.expires_at, uploads.c.id).limit(1).with_for_update(skip_locked=True)).first()
            if not upload:
                return
            if upload.state != 'published':
                if upload.state != 'cancelled':
                    db.execute(uploads.update().where(uploads.c.id == upload.id).values(state='cancelled'))
                part = db.execute(select(chunks.c.start_byte).where(chunks.c.import_id == upload.id)
                                  .limit(1)).scalar()
                if part is not None:
                    db.execute(chunks.delete().where(chunks.c.import_id == upload.id, chunks.c.start_byte == part))
                    continue
                if db.execute(select(jobs.c.id).where(jobs.c.id == upload.job_id)).first():
                    raise RuntimeError('待回收清单已关联任务，停止回收。')
                ids = db.execute(select(objects.c.seq).where(objects.c.job_id == upload.job_id)
                                 .order_by(objects.c.state, objects.c.seq).limit(2000)).scalars().all()
                if ids:
                    db.execute(objects.delete().where(objects.c.seq.in_(ids), objects.c.job_id == upload.job_id))
                    continue
            match = keys.c.import_id == upload.id
            if store.db.mysql:
                removed = db.execute(keys.delete().where(match).with_dialect_options(mysql_limit=5000)).rowcount
            else:
                page = select(keys.c.fingerprint).where(match).limit(5000)
                removed = db.execute(keys.delete().where(match, keys.c.fingerprint.in_(page))).rowcount
            if not removed:
                db.execute(uploads.delete().where(uploads.c.id == upload.id))
