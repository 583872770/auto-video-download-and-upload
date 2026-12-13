"""Bounded job video reads; ID lookups never fall back to a title scan."""
import json
import re
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.dialects.mysql import match
from werkzeug.exceptions import NotFound

from webapp.database import DownloadedAt, NO_DOWNLOAD_TIME, delivery_runs, delivery_artifacts, test_samples, download_lists, job_profiles, tasks
from webapp.tasks.video.delivery.artifacts import task_details
from webapp.repositories.task_codec import LIST_FIELDS
from webapp.store_utils import source_identity


PAGE_SIZE = 50


def parse_cursor(value):
    try:
        timestamp, seq = json.loads(value) if len(value) <= 48 and value.startswith('[') else ()
        if timestamp is not None and (type(timestamp) is not int or not -(2**63) <= timestamp < 2**63):
            raise ValueError()
        if type(seq) is not int or not 0 < seq < 2**63:
            raise ValueError()
    except ValueError:
        raise ValueError('无效的视频清单分页游标。') from None
    return timestamp, seq


def search_value(query, search):
    if search not in ('video_id', 'title'):
        raise ValueError('请选择视频 ID / 链接或标题关键词查询。')
    query = query.strip()
    if not query:
        return ''
    if search == 'title':
        if not 2 <= len(query) <= 200:
            raise ValueError('标题关键词请输入 2 到 200 个字符。')
        return query
    if len(query) > 2048:
        raise ValueError('视频链接过长。')
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', query):
        return query
    try:
        parsed = urlsplit(query)
        video_id, _ = source_identity(query)
        if (parsed.hostname or '').lower() in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
            if parsed.path.startswith('/embed/'):
                video_id = parsed.path.split('/')[2]
        if parsed.scheme in ('http', 'https') and re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id or ''):
            return video_id
    except ValueError:
        pass
    raise ValueError('请输入完整的 11 位视频 ID 或有效的 YouTube 视频链接。')


def candidates(identity, *, query='', search='video_id', status=None, delivery_status=None,
               cursor=None, mysql=False, samples_only=False):
    query = search_value(query, search)
    if status not in (None, 'queued', 'running', 'succeeded', 'failed', 'interrupted', 'removed'):
        raise ValueError('不支持的视频状态。')
    if delivery_status not in (None, '', 'pending', 'partial', 'review', 'complete', 'accepted'):
        raise ValueError('不支持的交付状态。')
    download_order = DownloadedAt()
    dated = status in (None, 'succeeded')
    # SQLite 的样本筛选从小表定位任务，避免优化器改走下载动作索引。
    action = tasks.c.action.concat('') if samples_only and not mysql else tasks.c.action
    statement = select(tasks.c.id, tasks.c.seq, download_order.label('download_order')).where(
        action == 'download',
        tasks.c.status == status if status else tasks.c.status != 'removed')
    if identity:
        statement = statement.where(tasks.c.batch_id == identity)
    else:
        statement = statement.join(download_lists, download_lists.c.id == tasks.c.batch_id).outerjoin(
            job_profiles, job_profiles.c.id == tasks.c.batch_id).where(
                (job_profiles.c.deleted == 0) | job_profiles.c.id.is_(None))
    if not query and not samples_only:
        # 默认读索引前端的一页。无下载时间的状态筛选复用现有状态索引。
        if identity:
            index = 'ix_tasks_job_downloaded' if dated else 'ix_tasks_batch_ready'
        else:
            index = 'ix_tasks_action_downloaded' if dated else 'ix_tasks_status_seq'
            statement = statement.prefix_with('STRAIGHT_JOIN', dialect='mysql')
        statement = statement.with_hint(tasks, 'FORCE INDEX (' + index + ')', dialect_name='mysql')
    if samples_only:
        # Drive this bounded view from the small retained-sample table; no
        # per-row correlated file lookup through millions of queued tasks.
        kept = select(test_samples.c.task_id).where(test_samples.c.state == 'ready')
        if identity:
            kept = kept.where(test_samples.c.job_id == identity)
        statement = statement.where(tasks.c.id.in_(kept))
    if query:
        if search == 'video_id':
            statement = statement.where(tasks.c.video_id == query).with_hint(
                tasks, 'FORCE INDEX (' + ('ix_tasks_job_video' if identity else 'ix_tasks_video') + ')', dialect_name='mysql')
        elif mysql:
            # ngram supports Chinese titles as well as Latin text. This is keyword
            # search, deliberately separate from exact, case-sensitive IDs.
            statement = statement.where(match(tasks.c.title, against=query).in_natural_language_mode())
        else:
            # SQLite is the isolated test backend; production uses MySQL FULLTEXT.
            statement = statement.where(tasks.c.title.contains(query, autoescape=True))
    if delivery_status:
        statement = statement.where(select(delivery_runs.c.task_id).where(
            delivery_runs.c.task_id == tasks.c.id,
            delivery_runs.c.status == delivery_status).exists())
    if cursor is not None:
        timestamp, seq = cursor
        if not dated:
            statement = statement.where(tasks.c.seq < seq)
        elif timestamp is None:
            # 空时间共享同一个排序键，直接按序号定位，避免深页反复读取前面的待下载记录。
            statement = statement.where(download_order == NO_DOWNLOAD_TIME, tasks.c.seq < seq)
        elif mysql:
            # MySQL 为两段范围分别使用时间键以及同秒内的序号键。
            statement = statement.where(or_(download_order < timestamp,
                (download_order == timestamp) & (tasks.c.seq < seq)))
        else:
            # 按复合索引定位游标。同一秒按序号续页，空时间也在同一个索引范围内。
            statement = statement.where(download_order <= timestamp,
                or_(download_order < timestamp, tasks.c.seq < seq))
    if not mysql and (samples_only or query):
        # 搜索先按命中条件缩小范围，再排序，防止 SQLite 为满足顺序扫描整张清单。
        download_order = download_order + 0
    ordering = (download_order.desc(), tasks.c.seq.desc()) if dated else (tasks.c.seq.desc(),)
    return statement.order_by(*ordering).limit(PAGE_SIZE + 1)


def page(store, identity=None, *, query='', search='video_id', status=None, delivery_status=None, cursor=None, samples_only=False):
    statement = candidates(identity, query=query, search=search, status=status,
        delivery_status=delivery_status, cursor=parse_cursor(cursor) if cursor is not None else None,
        mysql=store.db.mysql, samples_only=samples_only)
    with store.connect() as db:
        # A list read only needs existence/deletion checks, never the job's live
        # execution summary, import history or row locks used by editing APIs.
        exists = not identity or db.execute(select(download_lists.c.id).outerjoin(
            job_profiles, job_profiles.c.id == download_lists.c.id).where(
                download_lists.c.id == identity,
                (job_profiles.c.deleted == 0) | job_profiles.c.id.is_(None))).first()
        if not exists:
            raise NotFound('任务不存在或已删除。')
        found = db.execute(statement).all()
        times = {row.id: public_download_time(row.download_order) for row in found[:PAGE_SIZE]}
        ids = list(times)
        rows = {row['id']: row for row in db.execute(
            select(*LIST_FIELDS).where(tasks.c.id.in_(ids))).mappings()} if ids else {}
        delivery = task_details(db, ids)
        job_ids = {row['batch_id'] for row in rows.values()}
        job_names = {row.id: f'{row.customer} / {row.name}' for row in db.execute(select(
            download_lists.c.id, download_lists.c.customer, download_lists.c.name).where(download_lists.c.id.in_(job_ids)))} if job_ids else {}
        kept = {row[0] for row in db.execute(select(test_samples.c.task_id).where(
            test_samples.c.task_id.in_(ids), test_samples.c.state == 'ready'))} if ids else set()
        artifact_ids = {r['artifact_id'] for d in delivery.values() for r in d['requirements'] if r.get('artifact_id')}
        available = {row[0] for row in db.execute(select(delivery_artifacts.c.task_id).where(
            delivery_artifacts.c.id.in_(artifact_ids), delivery_artifacts.c.available == 1,
            delivery_artifacts.c.test_mode == 0))} if artifact_ids else set()
    items = store.decode_many(rows[key] for key in ids if key in rows)
    last = found[PAGE_SIZE - 1] if len(found) > PAGE_SIZE else None
    return dict(items=[{**item, 'downloaded_at': times[item['id']],
        'delivery': delivery[item['id']], 'job_name': job_names.get(item['batch_id'], ''),
        'file_state': ('sample' if item['id'] in kept else 'stored' if item['id'] in available else
            'cleaned' if delivery[item['id']].get('test_mode') and any(r['status'] == 'done' for r in delivery[item['id']]['requirements']) else 'none')}
        for item in items],
        next_cursor=json.dumps([public_download_time(last.download_order), last.seq], separators=(',', ':')) if last else None)


def public_download_time(value):
    return None if value == NO_DOWNLOAD_TIME else value
