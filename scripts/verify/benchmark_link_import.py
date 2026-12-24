"""隔离 MySQL 合成清单，验证导入、队列及首尾记录。"""
import argparse
import resource
import threading
import time

from sqlalchemy import func, select

from tests.test_link_downloads import LinkMySQLTests, start_dataset
from webapp.tasks.datasets import link_imports as links
from webapp.tasks.datasets.transfer import claim


def benchmark(count):
    case = LinkMySQLTests('test_batch_import_draft_and_concurrent_claims')
    case.setUpClass()
    start = time.monotonic()
    stop = threading.Event()

    def status():
        while not stop.wait(10):
            with case.store.connect() as db:
                row = db.execute(select(links.uploads.c.phase, links.uploads.c.lines,
                                        links.uploads.c.written)).first()
            print(round(time.monotonic() - start, 1), row, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  flush=True)

    def line(i):
        return f'https://example.org/files/database/1.0.0/p{i:09d}/sample-{i:09d}.dat\n'.encode()

    try:
        case.setUp()
        token = case.begin(count * len(line(0)))
        monitor = threading.Thread(target=status, daemon=True)
        monitor.start()
        offset = 0
        batch = links.CHUNK_BYTES // len(line(0))
        for first in range(0, count, batch):
            raw = b''.join(map(line, range(first, min(count, first + batch))))
            response = case.send(token, offset, raw)
            case.assertEqual(response.status_code, 200, response.json)
            offset += len(raw)
        print('uploaded', offset, time.monotonic() - start, flush=True)
        result = case.publish(token)
        case.assertEqual(result.status_code, 201, result.json)
        with case.store.connect() as db:
            m = links.manifests.c
            metrics = db.execute(select(func.count(), func.sum(m.row_count), func.sum(func.length(m.payload)),
                                        func.min(m.first_seq), func.max(m.last_seq))).one()
            case.assertEqual(metrics[1], count)
            case.assertEqual(db.execute(select(func.count()).select_from(links.objects)).scalar(), 0)
            sample = links.manifest_records(db, token, [metrics[3], metrics[4]])
            case.assertEqual(sample[metrics[4]]['url'], line(count - 1).decode().strip())
        print('published', metrics, time.monotonic() - start, flush=True)
        case.assertEqual(start_dataset(case, token, case.headers).status_code, 200)
        case.assertIsNotNone(claim(case.store, token))
        with case.store.connect() as db:
            active = db.execute(select(func.count()).select_from(links.objects)).scalar()
        case.assertTrue(0 < active <= links.QUEUE_HIGH_WATER)
        print('active', active, 'maxrss_kib', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, flush=True)
    finally:
        stop.set()
        case.doCleanups()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('count', type=int)
    benchmark(parser.parse_args().count)
