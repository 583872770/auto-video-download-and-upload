"""Read models for dataset jobs and their assigned download instances."""
import json

from sqlalchemy import func, select

from webapp import task_storage
from webapp.database import dataset_instances as assignments, dataset_jobs as jobs, dataset_job_profiles as profiles
from webapp.datasets.destination import storage_settings


def public(row, assigned):
    keys = ('id', 'customer', 'name', 'source', 'region', 'bucket', 'prefix', 'state', 'error',
            'total', 'total_bytes', 'completed', 'completed_bytes', 'failed', 'busy', 'paused',
            'parallel', 'storage_mode', 'transfer_started_at', 'finished_at')
    saved = row['display_storage']
    storage = json.loads(saved) if saved else task_storage.public(storage_settings(row, {}))
    if not saved and row['storage_mode'] == 'tos':
        storage.update(tos_access_key_id_configured=True, tos_access_key_secret_configured=True)
    return {key: row[key] for key in keys} | {'task_type': 'huggingface', 'instances': assigned, 'storage': storage}


display_jobs = select(jobs, func.coalesce(profiles.c.customer, '').label('customer'),
                      profiles.c.storage.label('display_storage')).outerjoin(profiles, profiles.c.job_id == jobs.c.id)


def catalog_rows(db, ids):
    if not ids:
        return []
    assigned = {}
    for job_id, instance in db.execute(select(assignments).where(assignments.c.job_id.in_(ids))
                                       .order_by(assignments.c.instance_id)):
        assigned.setdefault(job_id, []).append(instance)
    return [public(row, assigned.get(row['id'], [])) for row in
            db.execute(display_jobs.where(jobs.c.id.in_(ids))).mappings()]


