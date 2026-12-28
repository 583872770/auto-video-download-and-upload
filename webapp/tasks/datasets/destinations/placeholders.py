"""数据集测试文件按任务隔离，保存源目录和已核验文件的空副本。"""

import re
import stat

from Utils.config import video_directory
from webapp.tasks.datasets.destinations.local import relative_parts, resolves_to_self
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources import dataset_source


def task_directory(job, storage, base):
    identity = job['id']
    if not re.fullmatch(r'[a-f0-9]{32}', identity):
        raise ValueError('任务编号无效。')
    return video_directory(storage, base) / 'test-datasets' / identity


def test_root(job, storage, base):
    return task_directory(job, storage, base) / dataset_source(job['source_type']).local_directory(job['id'])


def checked_path(root, relative=''):
    target = root.joinpath(*relative_parts(relative)) if relative else root
    # 根目录和子路径都要检查，避免借用符号链接或目录联接访问任务外文件。
    if not resolves_to_self(target) or target.is_symlink():
        raise ValueError('文件路径包含链接。')
    return target


def verify_test(store, settings, job, item, storage, token, guard, received):
    try:
        relative_parts(item['path'])
        target = checked_path(test_root(job, storage, settings()[1]), item['path'])
    except ValueError as error:
        raise TransferError(str(error), retry=False) from error
    source_url = dataset_source(job['source_type']).test_file(store, settings, job, item, token, guard, received)
    return source_url, target


def save_placeholder(target):
    try:
        checked_path(target)
    except ValueError as error:
        raise TransferError(str(error), retry=False) from error
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 独占创建。重试校验真实内容，曾经写入的空文件则可以直接复用。
        with target.open('xb'):
            pass
    except FileExistsError:
        if not is_placeholder(target):
            raise TransferError('测试目录中已有同名内容，无法安全创建空文件。', retry=False) from None


def is_placeholder(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_size == 0
