"""Read models for dataset jobs and their assigned download instances."""
import json

from sqlalchemy import func, select

from webapp import task_storage
from webapp.database import (download_instance_tasks as assignments, dataset_jobs as jobs,
                             dataset_job_profiles as profiles, dataset_objects as objects)
from webapp.datasets.destination import storage_settings
from webapp.source_admission import DATASET_ACTIVE_STATES


def public(row, assigned):
    keys = ('id', 'customer', 'name', 'source', 'region', 'bucket', 'prefix', 'state', 'error',
            'total', 'total_bytes', 'completed', 'completed_bytes', 'failed', 'busy', 'paused',
            'storage_mode', 'transfer_started_at', 'finished_at')
    saved = row['display_storage']
    storage = json.loads(saved) if saved else task_storage.public(storage_settings(row, {}))
    if not saved and row['storage_mode'] == 'tos':
        storage.update(tos_access_key_id_configured=True, tos_access_key_secret_configured=True)
    kind = 'nemo' if row['source_type'] == 'nemo' else 'huggingface'
    unmapped = json.loads(row['cursor'] or '{}').get('unmapped', 0) if kind == 'nemo' else 0
    return {key: row[key] for key in keys} | dict(task_type=kind, storage=storage,
        unmapped_count=unmapped, paused=int(row['paused'] or 'running' not in assigned))


display_jobs = select(jobs, func.coalesce(profiles.c.customer, '').label('customer'),
                      profiles.c.storage.label('display_storage')).outerjoin(profiles, profiles.c.job_id == jobs.c.id)


def catalog_rows(db, ids):
    if not ids:
        return []
    assigned = {}
    for job_id, state in db.execute(select(assignments.c.job_id, assignments.c.dataset_state).where(
            assignments.c.task_type.in_(['huggingface', 'nemo']), assignments.c.job_id.in_(ids)).distinct()):
        assigned.setdefault(job_id, set()).add(state)
    return [public(row, assigned.get(row['id'], set())) for row in
            db.execute(display_jobs.where(jobs.c.id.in_(ids), jobs.c.state != 'deleted')).mappings()]


def instance_rows(db, now):
    running = dict(db.execute(select(objects.c.instance_id, func.count()).join(assignments,
        (objects.c.instance_id == assignments.c.instance_id) & (objects.c.job_id == assignments.c.job_id))
        .where(assignments.c.task_type.in_(['huggingface', 'nemo']), objects.c.state == 'running', objects.c.lease_until > now)
        .group_by(objects.c.instance_id)).all())
    rows = db.execute(select(assignments.c.instance_id, assignments.c.dataset_state.label('selection_state'), jobs.c.id,
        jobs.c.name, jobs.c.source_type, jobs.c.state, jobs.c.paused, jobs.c.error, jobs.c.scan_instance_id, jobs.c.scan_until,
        func.coalesce(profiles.c.customer, '').label('customer')).join(jobs, jobs.c.id == assignments.c.job_id)
        .outerjoin(profiles, profiles.c.job_id == jobs.c.id)
        .where(assignments.c.task_type.in_(['huggingface', 'nemo']))).mappings()
    result = {}
    for row in rows:
        identity = row['instance_id']
        files = running.get(identity, 0)
        scanning = row['scan_instance_id'] == identity and row['scan_until'] > now
        paused = bool(row['paused'] or row['selection_state'] != 'running' or row['state'] not in DATASET_ACTIVE_STATES)
        stopping = row['selection_state'] == 'stopping'
        result[identity] = dict(selected_job=dict(id=row['id'], name=row['name'], customer=row['customer'],
            task_type=('nemo' if row['source_type'] == 'nemo' else 'huggingface'), state=row['state']), paused=paused, running=files + int(scanning),
            scanning=scanning,
            transferring=files, stop_requested=stopping, cleaning_temporary=stopping and bool(files or scanning),
            error=row['error'] or '')
    return result


