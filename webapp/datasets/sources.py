"""数据集来源扩展点。任务领取、租约和文件结算由同一个执行器负责。"""
import json

from webapp.datasets import io, nemo


class DatasetSource:
    cloud_modes = ()
    default_mode = 'local'
    concurrent_scan = False
    fixed_cloud_directory = ''
    manifest_modes = ()
    verify_local_digest = False
    legacy_error = ''
    concurrency_key = 'dataset_file_concurrency'

    @property
    def storage_modes(self):
        return ('local', *self.cloud_modes, 'test')

    def normalize_storage(self, value, previous=None):
        from webapp import task_storage

        return task_storage.normalize(value, previous, allowed_modes=self.storage_modes,
                                      fixed_prefix=bool(self.fixed_cloud_directory))

    def source_id(self, read):
        raise NotImplementedError

    def credentials(self, read, previous):
        return {}

    def transfer_credentials(self, secret):
        return secret

    def preview(self, read):
        return dict(files=None, bytes=None)

    def page(self, job, secret):
        raise NotImplementedError

    def scan_result(self, cursor):
        return not cursor, cursor

    def scan_warnings(self, cursor):
        return 0

    def merge_entry(self, previous, entry):
        return None

    def obsolete_entry(self, metadata):
        return False

    def prepare_file(self, item, guard):
        pass

    def local_directory(self, identity):
        raise NotImplementedError

    def partial_prefix(self, identity):
        return '.frameflow-'

    def download(self, job, item, token, path, guard, received):
        raise NotImplementedError

    def test_file(self, store, settings, job, item, token, guard, received):
        from webapp.datasets.cleanup import workspace_task
        from webapp.disk_budget import DiskBudget

        with DiskBudget(store.directory, settings()[0]).lease(
                'test', task=workspace_task(job['id']), reserve=max(io.MIB, item['size'])) as lease:
            self.download(job, item, token, lease.path / 'payload', guard, received)

    def publisher(self, mode):
        from webapp.datasets.destination import DATASET_DESTINATIONS

        return DATASET_DESTINATIONS[mode].publish

    def settlement_metadata(self, db, item, error):
        return None, error

    def publish_manifest(self, store, settings, job, storage, guard, check_publication):
        raise NotImplementedError


class HuggingFaceSource(DatasetSource):
    cloud_modes = ('oss', 'tos', 'ks3')

    def source_id(self, read):
        return io.source_id(read('source', 400, required=True))

    def credentials(self, read, previous):
        return dict(hf_token=read('hf_token', 2048) or previous.get('hf_token', ''))

    def transfer_credentials(self, secret):
        return secret.get('hf_token')

    def preview(self, read):
        return io.bucket_info(self.source_id(read), read('hf_token', 2048))

    def page(self, job, secret):
        return io.source_page(job, secret.get('hf_token'))

    def local_directory(self, identity):
        return 'huggingface/' + identity

    def download(self, job, item, token, path, guard, received):
        from webapp.datasets.destination import download

        return download(job, item, token, path, received=received)

    def test_file(self, store, settings, job, item, token, guard, received):
        from webapp.datasets.transfer import verify_source

        verify_source(store, settings, job, item, token, guard, received)


class NemoSource(DatasetSource):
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

    def page(self, job, secret):
        return nemo.page(job)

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

    def download(self, job, item, token, path, guard, received):
        return nemo.download(item, path, guard, received)

    def publisher(self, mode):
        if mode == 'ks3':
            from webapp.datasets.destination import publish_nemo_to_ks3

            return publish_nemo_to_ks3
        return super().publisher(mode)

    def settlement_metadata(self, db, item, error):
        from sqlalchemy import select
        from webapp.database import dataset_objects as objects

        # 扫描和传输可以同时推进，结算持任务锁并以清单最新的 MD5 为准。
        current = db.execute(select(objects.c.content_hash, objects.c.source_meta)
            .where(objects.c.seq == item['seq'])).one()
        meta = json.loads(current.source_meta)
        runtime_meta = json.loads(item['source_meta'])
        if not runtime_meta.get('portal_candidate'):
            meta['portal_candidate'] = False
            meta['last_modified'] = meta.get('last_modified') or runtime_meta.get('last_modified', '')
        actual = item.get('verified_md5')
        if error is None and not actual and current.content_hash and current.content_hash != item['content_hash']:
            error = io.TransferError('NeMO 扫描期间补充了 MD5，将重新核验已保存的文件。')
        if actual:
            if error is None and current.content_hash and actual != current.content_hash:
                error = io.TransferError('NeMO 扫描期间发现同一路径的 MD5 与已下载文件不一致。', retry=False)
            meta['verified_md5'] = actual
        return meta, error

    def publish_manifest(self, store, settings, job, storage, guard, check_publication):
        from webapp.datasets.manifest import publish

        publish(store, settings, job, storage, guard, check_publication)


DATASET_SOURCES = {'huggingface': HuggingFaceSource(), 'nemo': NemoSource()}


def dataset_source(kind):
    if not isinstance(kind, str) or kind not in DATASET_SOURCES:
        raise ValueError('不支持的任务类型。')
    return DATASET_SOURCES[kind]


def source_capabilities():
    return {kind: dict(storageModes=source.storage_modes, defaultMode=source.default_mode,
                       localDirectory=source.local_directory('{任务ID}'),
                       fixedCloudDirectory=source.fixed_cloud_directory, concurrentScan=source.concurrent_scan,
                       concurrencyKey=source.concurrency_key)
            for kind, source in DATASET_SOURCES.items()}
