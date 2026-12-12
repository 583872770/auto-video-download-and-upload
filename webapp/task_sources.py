"""下载来源的任务目录适配器。来源各自维护任务记录和执行模型。"""
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import and_, literal, or_, select, union_all

from webapp.database import (batches, dataset_delivery_receipts, dataset_jobs, dataset_job_profiles,
                             deliveries, download_lists, job_profiles, test_files)


@dataclass(frozen=True)
class TaskSource:
    table: object
    profile: object
    profile_key: object
    customer: object
    visible: Callable
    list_details: Callable
    detail: Callable
    delivery_receipts: Callable

    def page_query(self, source, lifecycle, query, cursor):
        table = self.table
        statement = select(batches.c.id, batches.c.seq, literal(source).label('source')).select_from(
            batches.join(table, table.c.id == batches.c.id)
            .outerjoin(self.profile, self.profile_key == table.c.id)).where(self.visible(lifecycle))
        if query:
            statement = statement.where(or_(table.c.id.startswith(query, autoescape=True),
                self.customer.contains(query, autoescape=True), table.c.name.contains(query, autoescape=True)))
        if cursor is not None:
            statement = statement.where(batches.c.seq < cursor)
        return statement


def video_details(jobs, db, identities):
    return jobs.list_details(db, identities)


def dataset_details(jobs, db, identities):
    from webapp.datasets.catalog import catalog_rows
    return catalog_rows(db, identities)


def dataset_details_for(kind, jobs, db, identities):
    return [row for row in dataset_details(jobs, db, identities) if row['task_type'] == kind]


def video_detail(jobs, identity):
    value = jobs.detail(identity)
    return value if value and not value['deleted'] else None


def dataset_detail(jobs, identity):
    with jobs.store.connect() as db:
        values = dataset_details(jobs, db, [identity])
    return values[0] if values else None


def dataset_detail_for(kind, jobs, identity):
    value = dataset_detail(jobs, identity)
    return value if value and value['task_type'] == kind else None


def video_receipts(statistics, db, scope, start, end):
    identities = statistics._delivery_sessions(db, scope, start, end)
    return [(ledger.c.size, ledger.c.created_epoch, ledger.c.session_id.in_(identities))
            for ledger in (deliveries, test_files)] if identities else []


def dataset_receipts(statistics, db, scope, start, end):
    ledger = dataset_delivery_receipts
    return [(ledger.c.size, ledger.c.completed_at, ledger.c.instance_id == scope)]


SOURCES = {
    'youtube': TaskSource(download_lists, job_profiles, job_profiles.c.id, download_lists.c.customer,
                         lambda lifecycle: and_(job_profiles.c.deleted == 0,
                                               job_profiles.c.archived == int(lifecycle == 'archived')),
                         video_details, video_detail, video_receipts),
    'huggingface': TaskSource(dataset_jobs, dataset_job_profiles, dataset_job_profiles.c.job_id,
                             dataset_job_profiles.c.customer,
                             lambda lifecycle: and_(lifecycle == 'active', dataset_jobs.c.state != 'deleted',
                                                     dataset_jobs.c.source_type == 'huggingface'),
                             lambda jobs, db, ids: dataset_details_for('huggingface', jobs, db, ids),
                             lambda jobs, identity: dataset_detail_for('huggingface', jobs, identity),
                             dataset_receipts),
    'nemo': TaskSource(dataset_jobs, dataset_job_profiles, dataset_job_profiles.c.job_id,
                       dataset_job_profiles.c.customer,
                       lambda lifecycle: and_(lifecycle == 'active', dataset_jobs.c.state != 'deleted',
                                               dataset_jobs.c.source_type == 'nemo'),
                       lambda jobs, db, ids: dataset_details_for('nemo', jobs, db, ids),
                       lambda jobs, identity: dataset_detail_for('nemo', jobs, identity),
                       dataset_receipts),
}


def detail(jobs, identity):
    for source, adapter in SOURCES.items():
        value = adapter.detail(jobs, identity)
        if value is not None:
            return {**value, 'task_type': source}
    return None


def catalog(jobs, query, cursor, lifecycle, limit=20):
    # 合并前先取各来源的前一页，避免对全部历史任务执行跨来源排序。
    branches = (adapter.page_query(source, lifecycle, query, cursor)
                .order_by(batches.c.seq.desc()).limit(limit + 1).subquery()
                for source, adapter in SOURCES.items())
    candidates = union_all(*(select(branch) for branch in branches)).subquery()
    with jobs.store.connect() as db:
        rows = db.execute(select(candidates).order_by(candidates.c.seq.desc()).limit(limit + 1)).all()
        visible = rows[:limit]
        details = {}
        # 每个来源只批量读取本页匹配的任务，结果按共享任务序号合并。
        for source, adapter in SOURCES.items():
            identities = [row.id for row in visible if row.source == source]
            if identities:
                details.update((row['id'], row) for row in adapter.list_details(jobs, db, identities))
    return dict(items=[details[row.id] for row in visible if row.id in details],
                next_cursor=str(visible[-1].seq) if len(rows) > limit else None)
