from sqlalchemy import select

from webapp.database import download_instance_tasks as assignments


def selection(db, instance):
    return db.execute(select(assignments).where(assignments.c.instance_id == instance)).mappings().first()


def video_selection(instance):
    return select(assignments.c.job_id).where(assignments.c.instance_id == instance,
                                              assignments.c.task_type == 'youtube')


def assign(db, store, instance, job_id, task_type, *, dataset_state=None):
    db.execute(store.db.upsert(assignments, dict(instance_id=instance, job_id=job_id, task_type=task_type,
                                               dataset_state=dataset_state), ['instance_id']))
