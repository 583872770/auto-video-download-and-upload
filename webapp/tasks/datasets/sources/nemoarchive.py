"""NeMOArchive 的清单合并、方案二路径和交付规则。"""
import json

from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.sources import nemo_http as nemo
from webapp.tasks.datasets.sources.base import DatasetSource


class NemoSource(DatasetSource):
    network_probe = ('NeMOArchive', nemo.DIRECTORY + 'nemo_release/')
    concurrent_scan = True
    cloud_modes = ('ks3',)
    default_mode = 'ks3'
    fixed_cloud_directory = nemo.DELIVERY_DIRECTORY
    manifest_modes = ('local', 'ks3')
    verify_local_digest = True
    legacy_error = nemo.LEGACY_LAYOUT_ERROR
    concurrency_key = 'nemo_file_concurrency'

    def source_id(self, read):
        return 'directory'

    def page(self, job, secret, *, guard=None):
        return nemo.page(job, guard=guard)

    def scan_result(self, cursor):
        progress = json.loads(cursor or '{}')
        complete = not cursor or bool(progress.get('done'))
        if complete:
            unmapped = progress.get('unmapped')
            cursor = json.dumps({'unmapped': unmapped}) if unmapped else None
        return complete, cursor

    def scan_warnings(self, cursor):
        return json.loads(cursor or '{}').get('unmapped', 0)

    def merge_entry(self, previous, entry):
        return nemo.merge_sources(previous, entry)

    def obsolete_entry(self, metadata):
        return nemo.legacy_layout(metadata)

    def prepare_file(self, item, guard):
        nemo.confirm_portal_path(item, guard)

    def local_directory(self, identity):
        return nemo.DELIVERY_DIRECTORY

    def partial_prefix(self, identity):
        # 多个任务共用站点目录，清理时凭任务编号定位本任务的暂存文件。
        return f'.frameflow-{identity}-'

    def download(self, job, item, token, path, guard, received, *, check_size=None):
        return nemo.download(item, path, guard, received, check_size=check_size)

    def publisher(self, mode):
        if mode == 'ks3':
            from webapp.tasks.datasets.destinations.ks3 import publish_nemo_to_ks3

            return publish_nemo_to_ks3
        return super().publisher(mode)

    def settlement_metadata(self, db, item, error):
        from sqlalchemy import select
        from webapp.database import dataset_objects as objects

        # 扫描和传输可以同时推进，结算持任务锁并以清单最新的 MD5 为准。
        current = db.execute(select(objects.c.content_hash, objects.c.source_meta, objects.c.size)
            .where(objects.c.seq == item['seq'])).one()
        meta = json.loads(current.source_meta)
        runtime_meta = json.loads(item['source_meta'])
        if not runtime_meta.get('portal_candidate'):
            meta['portal_candidate'] = False
            meta['last_modified'] = meta.get('last_modified') or runtime_meta.get('last_modified', '')
        actual = item.get('verified_md5')
        verified_size = item.get('verified_size')
        if error is None and not actual and current.content_hash and current.content_hash != item['content_hash']:
            error = TransferError('NeMO 扫描期间补充了 MD5，将重新核验已保存的文件。')
        if actual:
            if error is None and current.content_hash and actual != current.content_hash:
                error = TransferError('NeMO 扫描期间发现同一路径的 MD5 与已下载文件不一致。', retry=False)
            meta['verified_md5'] = actual
        size_change = 0
        if error is None and verified_size is not None:
            if meta.get('size_estimated'):
                # 以任务锁内的原值计算差额，避免与并行扫描重复修正任务总量。
                size_change = verified_size - current.size
            elif verified_size != current.size:
                error = TransferError('NeMO 扫描期间补充的精确大小与已下载文件不一致。', retry=False)
        return meta, error, size_change

    def publish_manifest(self, store, settings, job, storage, guard, check_publication):
        from webapp.tasks.datasets.sources.nemo_manifest import publish

        publish(store, settings, job, storage, guard, check_publication)
