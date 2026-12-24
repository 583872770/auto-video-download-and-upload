"""数据集对象序号分配。"""
from sqlalchemy import func, select, text

from webapp.database import dataset_delivery_receipts as receipts, dataset_file_runs as runs
from webapp.database import dataset_objects as objects, sequences


def allocate(db, store, count):
    # 每次都在序号行上执行原子加法。清单预留后序号不会与其他来源的对象冲突。
    # 旧记录可能来自自增列。首次转用序号表时先跨过对象、回执、执行日志和自增高水位，
    # 后续所有生产对象写入都用同一序号表，避免活动队列和清单序号重叠。
    if count <= 0:
        raise ValueError('预留数量必须为正数。')
    first = store.db.sequence(db, 'dataset_object', count)
    if first == 1:
        highest = max(
            db.execute(select(func.coalesce(func.max(objects.c.seq), 0))).scalar_one(),
            db.execute(select(func.coalesce(func.max(receipts.c.object_seq), 0))).scalar_one(),
            db.execute(select(func.coalesce(func.max(runs.c.object_seq), 0))).scalar_one(),
        )
        if store.db.mysql:
            next_auto = db.execute(text(
                "SELECT COALESCE(AUTO_INCREMENT, 1) FROM information_schema.tables "
                "WHERE table_schema = COALESCE(:schema, DATABASE()) AND table_name = 'dataset_objects'"
            ), {'schema': objects.schema}).scalar_one_or_none() or 1
            # MySQL 对无符号自增值执行 COALESCE 后可返回 Decimal。
            # 序号还要写进 JSON 清单，首次预留也必须与后续读取一样使用整数。
            highest = max(highest, int(next_auto) - 1)
        if highest:
            db.execute(sequences.update().where(sequences.c.key == 'dataset_object').values(value=highest + count))
            first += highest
    return first
