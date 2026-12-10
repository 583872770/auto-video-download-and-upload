"""Customer list billing survives pauses; totals are updated with file ledgers."""
from sqlalchemy import select

from webapp.database import batches, deliveries, download_lists, tasks, test_files
from webapp.statistics import pricing, stamp


class DownloadLists:
    def __init__(self, store):
        self.store = store

    def create(self, db, identity, data, name=''):
        customer, label = data.get('customer', ''), data.get('list_name') or name
        if any(not isinstance(value, str) or len(value) > 200 for value in (customer, label)):
            raise ValueError('客户和清单名称最多 200 个字符。')
        self.store.db.ensure(db, batches, dict(id=identity, seq=self.store.db.sequence(db, 'batch'),
                                             created_at=stamp(), name=label))
        db.execute(download_lists.insert().values(id=identity, customer=customer.strip(), name=label.strip(),
            released=0, tracking_since=stamp(), **pricing(data)))

    def record_file(self, db, task, size, test):
        if not task.get('batch_id'):
            return
        count, amount = ('test_file_count', 'test_file_bytes') if test else ('file_count', 'file_bytes')
        db.execute(download_lists.update().where(download_lists.c.id == task['batch_id']).values(
            {count: download_lists.c[count] + 1, amount: download_lists.c[amount] + size}))

    def outcome(self, db, row, outcome):
        if row.get('batch_id') and outcome in ('skipped', 'test_succeeded'):
            db.execute(download_lists.update().where(download_lists.c.id == row['batch_id']).values(
                {outcome: download_lists.c[outcome] + 1}))

    def files(self, identity, test=False, cursor=None, limit=1000):
        ledger = test_files if test else deliveries
        statement = select(ledger).select_from(ledger.join(tasks, tasks.c.id == ledger.c.task_id)).where(
            tasks.c.batch_id == identity).order_by(ledger.c.seq.desc()).limit(limit)
        if cursor:
            statement = statement.where(ledger.c.seq < cursor)
        with self.store.connect() as db:
            return [dict(row) for row in db.execute(statement).mappings()]
