"""组学目录台账。所有状态变更沿用扫描租约，调用方须先锁定任务行。"""
import hashlib
import json

from sqlalchemy import func, select
from werkzeug.exceptions import Conflict, NotFound

from webapp.database import (dataset_jobs as jobs, dataset_objects as objects, nemo_scan_rounds as rounds,
                             nemo_scan_directories as directories, nemo_scan_matches as matches)
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources.nemo_http import DIRECTORY


def latest(db, identity):
    return db.execute(select(rounds).where(rounds.c.job_id == identity)
                      .order_by(rounds.c.id.desc()).limit(1)).mappings().first()


def enqueue(db, round_id, urls):
    # 分批核对索引，避免大目录超过 SQL 参数上限。唯一键同时约束重复链接与租约重放。
    ordered = list(dict.fromkeys(urls))
    count = 0
    for offset in range(0, len(ordered), 500):
        batch = {hashlib.sha256(url.encode()).hexdigest(): url for url in ordered[offset:offset + 500]}
        for digest, url in db.execute(select(directories.c.url_hash, directories.c.url).where(
                directories.c.round_id == round_id, directories.c.url_hash.in_(batch))):
            if batch.pop(digest) != url:
                raise TransferError('目录地址去重键冲突，已停止扫描。', retry=False)
        if batch:
            db.execute(directories.insert(), [dict(round_id=round_id, url_hash=digest, url=url, state='queued')
                                              for digest, url in batch.items()])
            count += len(batch)
    return count


def begin(db, job, stamp, kind, urls):
    # 任务锁内冻结旧清单的序号上界，复核期间新发现的文件不会被误计为原有文件。
    last_seq = db.execute(select(func.max(objects.c.seq))).scalar() or 0
    round_id = db.execute(rounds.insert().values(job_id=job['id'], kind=kind, started_at=stamp,
        baseline=job['total'], last_seq=last_seq)).inserted_primary_key[0]
    count = enqueue(db, round_id, urls)
    if not count:
        raise Conflict('缺少待扫描目录，无法创建扫描轮次。')
    db.execute(rounds.update().where(rounds.c.id == round_id).values(directories=count))
    return latest(db, job['id'])


def review(db, job, stamp):
    from webapp.tasks.datasets.control import require_current_layout
    if job['source_type'] == 'nemo' and job['state'] == 'scanning':
        current = latest(db, job['id'])
        if current and current['kind'] == 'resume' and not current['finished_at']:
            db.execute(rounds.update().where(rounds.c.id == current['id']).values(review_requested=1))
            return
    if job['source_type'] != 'nemo' or job['state'] not in ('transferring', 'complete', 'failed'):
        raise Conflict('请在目录扫描结束后发起组学数据全量复核。')
    if job['scan_owner'] or job['scan_until'] > stamp:
        raise Conflict('仍有扫描或清单交付在执行，请稍后重试。')
    require_current_layout(db, job)
    begin(db, job, stamp, 'review', [DIRECTORY])
    # 保留下载租约、交付回执和实例的暂停状态。启动与恢复仍由下载工作台控制。
    db.execute(jobs.update().where(jobs.c.id == job['id']).values(state='scanning', cursor=None,
        finished_at=None, scan_until=0, error=None))


def claim_directory(db, job, stamp):
    progress = json.loads(job['cursor'] or '{}')
    if progress.get('source') == 'portal':
        return job
    current = latest(db, job['id'])
    if current is None:
        # 上线前已经扫完的目录没有台账。只导入尚待扫描的队列，不能把续扫报告标为全量复核。
        current = begin(db, job, stamp, 'resume' if progress or job['total'] else 'initial',
                        progress.get('queue', [DIRECTORY]))
    scope = directories.c.round_id == current['id']
    # 调用方已确认原任务租约过期。先接管被中断的目录，再处理下一页。
    row = db.execute(select(directories).where(scope, directories.c.state.in_(['running', 'retry', 'failed']))
                     .order_by(directories.c.seq).limit(1)).mappings().first()
    if not row:
        row = db.execute(select(directories).where(scope, directories.c.state == 'queued')
                         .order_by(directories.c.seq).limit(1)).mappings().one()
    db.execute(directories.update().where(directories.c.seq == row['seq']).values(
        state='running', started_at=stamp, finished_at=None, attempts=row['attempts'] + 1))
    # 网络层每次只解析当前目录，避免反复序列化整个待扫队列。
    cursor = None if row['url'] == DIRECTORY else json.dumps({'queue': [row['url']]})
    return {**job, 'cursor': cursor, 'scan_round': current, 'directory_seq': row['seq']}


def interrupt(db, job, error, stopped, stamp):
    if 'directory_seq' not in job:
        return
    state = 'queued' if stopped else 'retry' if error.retry else 'failed'
    values = dict(state=state, finished_at=stamp)
    if not stopped:
        values['error'] = str(error)
    db.execute(directories.update().where(directories.c.seq == job['directory_seq']).values(**values))


def record_matches(db, current, sequences):
    # 只记录旧清单里重新出现的序号。重复文件和目录别名不重复计数。
    if current['kind'] != 'review':
        return 0
    prior = {seq for seq in sequences if seq <= current['last_seq']}
    if not prior:
        return 0
    prior.difference_update(db.execute(select(matches.c.object_seq).where(
        matches.c.round_id == current['id'], matches.c.object_seq.in_(prior))).scalars())
    if prior:
        db.execute(matches.insert(), [dict(round_id=current['id'], object_seq=seq) for seq in sorted(prior)])
    return len(prior)


def commit_directory(db, job, cursor, file_count, added, matched, stamp):
    current = job['scan_round']
    children = json.loads(cursor)['queue'] if cursor else []
    discovered = enqueue(db, current['id'], children)
    db.execute(directories.update().where(directories.c.seq == job['directory_seq']).values(
        state='success', finished_at=stamp, files=file_count, children=len(children)))
    total = current['directories'] + discovered
    done = current['succeeded'] + 1
    scope = directories.c.round_id == current['id']
    next_url = db.execute(select(directories.c.url).where(scope, directories.c.state == 'queued')
                          .order_by(directories.c.seq).limit(1)).scalar()
    if not next_url:
        # 文件和目录在同一事务内提交。队列为空仍需确认没有失败、重试或未结算的目录。
        pending = db.execute(select(directories.c.seq).where(scope, directories.c.state != 'success').limit(1)).first()
        if pending or done != total:
            raise TransferError('目录台账仍有未完成记录，无法结束扫描。', retry=False)
    db.execute(rounds.update().where(rounds.c.id == current['id']).values(
        directories=total, succeeded=done, added=current['added'] + added, matched=current['matched'] + matched,
        finished_at=None if next_url else stamp))
    # 预约可能发生在最后一次网络请求期间，须在任务锁内重新读取，不能使用领取时的快照。
    if not next_url and current['kind'] == 'resume' and latest(db, job['id'])['review_requested']:
        begin(db, {**job, 'total': job['total'] + added}, stamp, 'review', [DIRECTORY])
        next_url = DIRECTORY
    return json.dumps({'queue': [next_url]}) if next_url else None


def report(db, identity, args):
    state = db.execute(select(jobs.c.state).where(jobs.c.id == identity, jobs.c.source_type == 'nemo',
                                                   jobs.c.state != 'deleted')).scalar()
    if not state:
        raise NotFound('组学任务不存在。')
    current = latest(db, identity)
    if not current:
        return dict(state=state, summary=None, items=[], total=0, page=1, total_pages=0)
    scope = directories.c.round_id == current['id']
    counts = dict(db.execute(select(directories.c.state, func.count()).where(scope,
        directories.c.state.in_(['running', 'retry', 'failed'])).group_by(directories.c.state)).all())
    queued = current['directories'] - current['succeeded'] - sum(counts.values())
    # 旧文件必须等整轮走完才能判断是否缺失，续扫和未完成的复核不展示推测值。
    missing = None
    if current['kind'] == 'review' and current['finished_at']:
        missing = current['baseline'] - current['matched']
    summary = dict(current, queued=queued, missing=missing,
                   **{key: counts.get(key, 0) for key in ('running', 'retry', 'failed')})
    view = args.get('view', 'success')
    if view in ('queued', 'running', 'retry', 'failed', 'success'):
        total = summary['succeeded' if view == 'success' else view]
        order = directories.c.seq.desc() if view == 'success' else directories.c.seq
        query = select(directories.c.seq, directories.c.url, directories.c.state, directories.c.attempts,
            directories.c.files, directories.c.children, directories.c.error, directories.c.started_at,
            directories.c.finished_at).where(scope, directories.c.state == view).order_by(order)
    elif view in ('added', 'missing'):
        # 只在用户主动查看差异时访问文件大表，轮询摘要不做全量反连接。
        total = summary[view] or 0
        query = select(objects.c.seq, objects.c.path).where(objects.c.job_id == identity).order_by(objects.c.seq)
        if view == 'added':
            query = query.where(objects.c.seq > current['last_seq'])
        else:
            seen = select(matches.c.object_seq).where(matches.c.round_id == current['id'],
                                                      matches.c.object_seq == objects.c.seq).exists()
            query = query.where(objects.c.seq <= current['last_seq'], ~seen)
    else:
        raise ValueError('无效的目录筛选条件。')
    pages = (total + 49) // 50
    page = max(1, min(pages, args.get('page', default=1, type=int)))
    rows = db.execute(query.offset((page - 1) * 50).limit(50)).mappings() if total else []
    return dict(state=state, summary=summary, items=[dict(row) for row in rows], total=total,
                page=page, total_pages=pages)


def cleanup_size(db, identity):
    # 轮次计数和目录、复核记录在同一事务内更新，删除时只需汇总小表。
    return int(db.execute(select(func.sum(rounds.c.directories + rounds.c.matched + 1))
                          .where(rounds.c.job_id == identity)).scalar() or 0)


def purge(db, identity, limit):
    current = latest(db, identity)
    if not current:
        return True, 0
    removed = 0
    for table, key in ((matches, matches.c.object_seq), (directories, directories.c.seq)):
        scope = table.c.round_id == current['id']
        keys = db.execute(select(key).where(scope).limit(limit)).scalars().all()
        if keys:
            db.execute(table.delete().where(scope, key.in_(keys)))
            removed += len(keys)
            if len(keys) == limit:
                return False, removed
    db.execute(rounds.delete().where(rounds.c.id == current['id']))
    return latest(db, identity) is None, removed + 1
