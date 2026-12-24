"""直链清单的磁盘归并与分片编码。"""
import gzip
import heapq
import json
import shutil
from contextlib import ExitStack


def encoded(record):
    return json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'


def decoded_chunk(payload):
    for line in gzip.decompress(payload).splitlines():
        yield json.loads(line)


def checked_rows(shard):
    # gzip 校验 CRC 和原始长度，另外检查范围，避免错块导致序号复用。
    rows = list(decoded_chunk(shard.payload))
    if (len(rows) != shard.row_count or shard.last_seq + 1 != shard.first_seq + len(rows)
            or any(item['seq'] != shard.first_seq + index for index, item in enumerate(rows))):
        raise ValueError('清单分片序号不连续。')
    return rows


def space_guard(root):
    if shutil.disk_usage(root).free < 256 * 1024**2:
        raise ValueError('清单暂存空间不足，释放空间后可重试。')


def checkpoint(path, entries, end, lines):
    # 校验后的 URL 和文件名均不含制表符、换行。按完整 URL、定长行号排序，
    # 归并比较原始字节即可精确去重，不用逐行解析 JSON，也不依赖散列碰撞概率。
    rows = [f'{url}\t{number:016d}\t{stem}\t{ext}\n'.encode() for number, url, stem, ext in entries]
    rows.sort()
    part = path.with_suffix('.part')
    with gzip.open(part, 'wb', compresslevel=1) as stream:
        stream.write(f'{end} {lines} {len(rows)}\n'.encode())
        stream.writelines(rows)
    part.replace(path)


def merge(group, source=False):
    with ExitStack() as stack:
        streams = [stack.enter_context(gzip.open(path, 'rb') if source else path.open('rb'))
                   for path in group]
        if source:
            for stream in streams:
                stream.readline()
        yield from heapq.merge(*streams)


def merged(paths, root, guard, *, source=False):
    # 控制单轮打开的文件数。源检查点保留到发布，其余中间文件消费后即释放。
    level = 0
    while len(paths) > 48:
        next_paths = []
        for index in range(0, len(paths), 48):
            group = paths[index:index + 48]
            path = root / f'merge-{level}-{index}'
            with path.open('wb') as out:
                for i, row in enumerate(merge(group, source)):
                    if not i % 32768:
                        guard()
                    out.write(row)
            next_paths.append(path)
            if not source:
                for part in group:
                    part.unlink()
        paths, source = next_paths, False
        level += 1
    try:
        yield from merge(paths, source)
    finally:
        if not source:
            for path in paths:
                path.unlink(missing_ok=True)


def sort_rows(rows, root, guard, memory):
    root.mkdir()
    paths, pending, used = [], [], 0

    def flush():
        guard()
        path = root / str(len(paths))
        pending.sort()
        with path.open('wb') as stream:
            stream.writelines(pending)
        paths.append(path)
        pending.clear()

    for raw in rows:
        pending.append(raw)
        used += len(raw) + 56
        if used >= memory:
            flush()
            used = 0
    if pending:
        flush()
    yield from merged(paths, root, guard)


def path_row(url, number, stem, ext, attempt=0):
    marker = b'' if not attempt else b'_' + str(int(number)).encode()
    if attempt > 1:
        marker += b'_' + str(attempt).encode()
    name = stem + marker + ext
    return b'\t'.join((name.decode().casefold().encode(), number, url, stem, ext,
                         str(attempt).encode(), name)) + b'\n'


def unique_urls(paths, root, guard):
    previous = None
    for i, raw in enumerate(merged(paths, root, guard, source=True)):
        if not i % 32768:
            guard()
        url, number, stem, ext = raw[:-1].split(b'\t')
        if url != previous:
            yield path_row(url, number, stem, ext)
            previous = url


def build(paths, root, guard, memory, final):
    # 重名时保留最早的行。后缀也可能与原名冲突，每条记录自己携带尝试次数。
    rows = unique_urls(paths, root, guard)
    round_no = 0
    while True:
        changed, previous = False, None
        output = root / f'paths-{round_no}'
        with output.open('wb') as stream:
            for i, raw in enumerate(sort_rows(rows, root / f'sort-{round_no}', guard, memory)):
                if not i % 32768:
                    guard()
                key = raw.partition(b'\t')[0]
                if key == previous:
                    _, number, url, stem, ext, attempt, _ = raw.split(b'\t')
                    raw = path_row(url, number, stem, ext, int(attempt) + 1)
                    changed = True
                stream.write(raw)
                previous = key
        if round_no:
            (root / f'paths-{round_no - 1}').unlink()
        if not changed:
            break
        rows = read_rows(output)
        round_no += 1

    def ordered():
        for raw in read_rows(output):
            _, number, url, _, _, _, name = raw.split(b'\t')
            yield b'\t'.join((number, url, name))

    total = 0
    with final.open('wb') as stream:
        for total, raw in enumerate(sort_rows(ordered(), root / 'ordered', guard, memory), 1):
            if not total % 32768:
                guard()
            stream.write(raw)
    return total


def read_rows(path):
    with path.open('rb') as stream:
        yield from stream
