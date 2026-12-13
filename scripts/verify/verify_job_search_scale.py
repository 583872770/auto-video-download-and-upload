"""Exercise the real ID candidate query on disposable million-row SQLite data.

This verifies bounded index reads, not production MySQL latency. Run MySQL plans
with VIDEO_TEST_MYSQL_URL and tests.test_job_videos_mysql separately.
"""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.schema import CreateIndex

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from webapp.tasks.video.videos import candidates
from webapp.database import tasks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=1_000_000)
    args = parser.parse_args()
    if not 1 <= args.rows <= 10_000_000:
        parser.error('--rows must be between 1 and 10000000')
    with sqlite3.connect(':memory:') as db:
        db.executescript('''
            CREATE TABLE tasks(id TEXT PRIMARY KEY, seq INTEGER UNIQUE,
                batch_id TEXT, action TEXT, status TEXT, video_id TEXT, title TEXT, finished_at TEXT);
            CREATE TABLE download_lists(id TEXT PRIMARY KEY);
            CREATE TABLE job_profiles(id TEXT PRIMARY KEY, deleted INTEGER);
            CREATE TABLE test_samples(task_id TEXT, job_id TEXT, state TEXT);
            INSERT INTO download_lists VALUES('job');
        ''')
        for start in range(0, args.rows, 10000):
            db.executemany('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?)',
                ((f'{i:032x}', i + 1, 'job', 'download', 'succeeded', f'V{i:010d}', 'Example title',
                  time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(i // 10)))
                 for i in range(start, min(start + 10000, args.rows))))
        for index in tasks.indexes:
            if index.name in {'ix_tasks_job_downloaded', 'ix_tasks_action_downloaded', 'ix_tasks_video', 'ix_tasks_job_video'}:
                db.execute(str(CreateIndex(index).compile(dialect=dialect())))
        db.execute('INSERT INTO test_samples VALUES(?,?,?)', (f'{args.rows - 1:032x}', 'job', 'ready'))
        for job, query, sample in [('job', f'V{args.rows - 1:010d}', False), ('job', 'Missing_ID0', False),
                (None, f'V{args.rows - 1:010d}', False), (None, '', True)]:
            sql = str(candidates(job, query=query, samples_only=sample).compile(dialect=dialect(),
                compile_kwargs={'literal_binds': True}))
            plan = [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + sql)]
            if query:
                index = 'ix_tasks_job_video' if job else 'ix_tasks_video'
                assert any(index in row and 'video_id=?' in row for row in plan), plan
            operations = 0
            def tick():
                nonlocal operations
                operations += 1
                # Abort instead of silently accepting a million-row scan.
                return int(operations > 1000)
            db.set_progress_handler(tick, 1)
            started = time.perf_counter()
            found = db.execute(sql).fetchall()
            elapsed = (time.perf_counter() - started) * 1000
            db.set_progress_handler(None, 0)
            assert len(found) == (0 if query == 'Missing_ID0' else 1)
            print(json.dumps(dict(engine='isolated SQLite, not MySQL', rows=args.rows,
                query=query, all_jobs=job is None, samples_only=sample, matches=len(found), milliseconds=round(elapsed, 3),
                vm_operations=operations, plan=plan)))
        if args.rows >= 100:
            for job, index in [('job', 'ix_tasks_job_downloaded'), (None, 'ix_tasks_action_downloaded')]:
                for cursor in (None, (args.rows // 20, args.rows // 2 + 1)):
                    sql = str(candidates(job, cursor=cursor).compile(dialect=dialect(),
                        compile_kwargs={'literal_binds': True}))
                    plan = [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + sql)]
                    assert any(index in row for row in plan) and not any('ORDER BY' in row for row in plan), plan
                    operations = 0
                    db.set_progress_handler(tick, 10)
                    try:
                        assert len(db.execute(sql).fetchall()) >= min(49, args.rows // 2)
                    finally:
                        db.set_progress_handler(None, 0)
                    print(json.dumps(dict(rows=args.rows, cursor=cursor, plan=plan,
                        vm_operations=10 * operations)))


if __name__ == '__main__':
    main()
