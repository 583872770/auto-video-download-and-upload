"""保护目标目录，原子发布本地数据集文件并核验已有文件。"""
import errno
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path, PurePosixPath, PureWindowsPath

from Utils.config import video_directory
from webapp.disk_budget import DiskBudget, DiskPressure, file_lock
from webapp.tasks.datasets.cleanup import workspace_task
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources import dataset_source
from webapp.tasks.datasets.sources.base import MAX_PATH_CHARS
from webapp.tasks.storage.workspace import MIB


def local_root(job, storage, base):
    root = video_directory(storage, base).resolve()
    return root / dataset_source(job['source_type']).local_directory(job['id'])


@contextmanager
def shared_delivery_lock(root):
    # 锁文件放在交付目录之外。共用目录的复用、发布和清理用同一把锁。
    lock = root.parent / f'.{root.name}.frameflow.lock'
    if lock.resolve() != lock or lock.is_symlink():
        raise ValueError('组学交付锁的路径包含链接。')
    with file_lock(lock, blocking=True) as acquired:
        if not acquired:
            raise TransferError('组学交付目录暂时繁忙，请稍后重试。')
        yield


def link_local(source, target, publication_lock, guard):
    with publication_lock():
        guard()
        os.link(source, target)


def relative_parts(raw):
    if not isinstance(raw, str) or len(raw) > MAX_PATH_CHARS:
        raise ValueError('文件路径无效。')
    parts = raw.split('/')
    if ('\\' in raw or any(part in ('', '.', '..') or any(ord(c) < 32 for c in part) for part in parts)
            or PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).drive
            or os.name == 'nt' and any(PureWindowsPath(part).is_reserved() or ':' in part
                                      or part.endswith(('.', ' ')) for part in parts)):
        raise ValueError('文件路径无法安全保存在当前实例的文件系统。')
    return parts


def resolves_to_self(target):
    resolved = target.resolve()
    if resolved == target:
        return True
    # Windows 并发创建父目录时，首次解析可能仅多出扩展路径前缀。
    # 重新向系统解析一次，仍要求完整路径相等，不能直接剥掉前缀放行。
    return resolved.drive.startswith('\\\\?\\') and target.resolve() == target


def publish_local(store, settings, job, item, storage, token, guard, received, report):
    try:
        parts = relative_parts(item['path'])
    except ValueError as error:
        raise TransferError(str(error), retry=False) from error
    runtime, base = settings()
    root = local_root(job, storage, base)
    target = root.joinpath(*parts)
    if not resolves_to_self(target):
        raise TransferError('本地目标路径包含符号链接，请检查任务目录。', retry=False)
    target.parent.mkdir(parents=True, exist_ok=True)

    source = dataset_source(job['source_type'])
    verify_digest = source.verify_local_digest
    md5 = item['content_hash'] if verify_digest else ''
    meta = json.loads(item['source_meta']) if verify_digest else {}
    needs_source = meta.get('size_estimated') or meta.get('portal_candidate')
    publication_lock = (lambda: shared_delivery_lock(root)) if job['source_type'] == 'nemo' else nullcontext
    with publication_lock():
        already_saved = target.exists()
    if already_saved and not needs_source:
        # 领取记录已能保护复用中的文件，核验大文件不占用目录锁。
        validate_local(target, item, guard, md5, verify_digest=verify_digest)
        return
    # 使用实例共享的临时额度，同盘发布不复制内容。跨盘时在目标磁盘上完成副本后再发布。
    writer_lock = store.link_disk_writer if job['source_type'] == 'links' else None
    with DiskBudget(store.directory, runtime, writer_lock=writer_lock).lease(
            'downloads', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
        lease.check_media_space(target.parent)
        guard()
        temporary = lease.path / 'payload'
        report('downloading')
        source_url = source.download(job, item, token, temporary, guard, received, check_size=lease.check)
        md5 = item.get('verified_md5') or md5
        guard()
        report('saving')
        try:
            link_local(temporary, target, publication_lock, guard)
        except FileExistsError:
            # 旧执行者可能在失去租约前已经发布此清单对象。
            validate_local(target, item, guard, md5, verify_digest=verify_digest)
            return source_url
        except OSError as error:
            if error.errno != errno.EXDEV and getattr(error, 'winerror', None) != 17:
                raise
            retained = max(int(lease.budget.config.get('min_free_gb', 2)) * 2**30, lease.budget.watermarks[0])
            if shutil.disk_usage(target.parent).free < retained + item['size']:
                raise DiskPressure('本地目标磁盘空间不足，无法复制文件。') from None
            prefix = source.partial_prefix(job['id'])
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=prefix, suffix='.partial', delete=False) as output:
                staged = Path(output.name)
            try:
                shutil.copyfile(temporary, staged)
                try:
                    link_local(staged, target, publication_lock, guard)
                except FileExistsError:
                    validate_local(target, item, guard, md5, verify_digest=verify_digest)
                    return source_url
            finally:
                staged.unlink(missing_ok=True)
        validate_local(target, item)
        return source_url


def validate_local(target, item, guard=None, md5='', *, verify_digest=False):
    if target.is_symlink() or not target.is_file() or target.stat().st_size != item['size']:
        raise TransferError('本地目标已有同名文件，大小与清单不一致。', retry=False)
    if verify_digest:
        digest = hashlib.md5(usedforsecurity=False)
        with target.open('rb') as payload:
            while chunk := payload.read(MIB):
                guard()
                digest.update(chunk)
        actual = digest.hexdigest()
        if md5 and actual != md5:
            raise TransferError('本地目标已有同名文件，MD5 与清单不一致。', retry=False)
        item['verified_md5'] = actual
