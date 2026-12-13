"""浏览执行实例上的数据集任务目录。"""

from heapq import nsmallest
import os
import re
import stat

from webapp.tasks.datasets.destinations.local import local_root, relative_parts
from webapp.tasks.datasets.destinations.placeholders import checked_path, test_root


PAGE_SIZE = 100
PARTIAL = re.compile(r'\.frameflow-(?:[a-f0-9]{32}-)?[a-z0-9_]{8}\.partial')


def saved_root(job, storage, base):
    return (test_root if job['storage_mode'] == 'test' else local_root)(job, storage, base)


def file_kind(info):
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return 'link'
    if stat.S_ISDIR(info.st_mode):
        return 'directory'
    if stat.S_ISREG(info.st_mode):
        return 'file'
    return 'special'


def entry_action(name, kind):
    try:
        relative_parts(name)
    except ValueError:
        return False
    return kind == 'directory' or kind == 'file' and not PARTIAL.fullmatch(name)


def list_directory(root, directory, after, search):
    try:
        entries = os.scandir(checked_path(root, directory))
    except FileNotFoundError:
        if directory:
            raise
        return dict(items=[], next_cursor=None, directories=0, files=0)
    directories = files = 0
    search = search.casefold()
    with entries:
        # 只扫描当前层，目录排在文件前，内存最多保留一页结果。
        def visible_entries():
            nonlocal directories, files
            for entry in entries:
                if search not in entry.name.casefold():
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                kind = file_kind(info)
                directories += kind == 'directory'
                files += kind != 'directory'
                cursor = ('0:' if kind == 'directory' else '1:') + entry.name
                if cursor > after:
                    yield cursor, dict(name=entry.name, kind=kind, size=info.st_size if kind == 'file' else None,
                                       modified_at=info.st_mtime, actionable=entry_action(entry.name, kind))

        selected = nsmallest(PAGE_SIZE + 1, visible_entries(), key=lambda entry: entry[0])
    rows = selected[:PAGE_SIZE]
    return dict(items=[row for _, row in rows], next_cursor=rows[-1][0] if len(selected) > PAGE_SIZE else None,
                directories=directories, files=files)
