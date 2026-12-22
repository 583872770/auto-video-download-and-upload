"""数据集来源的共用行为与扩展接口。"""
from webapp.tasks.storage import configuration
from webapp.tasks.storage.workspace import MIB


class DatasetSource:
    """来源定义清单与文件语义，执行器统一负责领取、续租和结算。"""

    cloud_modes = ()
    default_mode = 'local'
    concurrent_scan = False
    fixed_cloud_directory = ''
    manifest_modes = ()
    verify_local_digest = False
    legacy_error = ''
    concurrency_key = 'dataset_file_concurrency'
    network_probe = None

    @property
    def storage_modes(self):
        return ('local', *self.cloud_modes, 'test')

    def normalize_storage(self, value, previous=None):
        return configuration.normalize(value, previous, allowed_modes=self.storage_modes,
                                      fixed_prefix=bool(self.fixed_cloud_directory))

    def source_id(self, read):
        raise NotImplementedError

    def credentials(self, read, previous):
        return {}

    def transfer_credentials(self, secret):
        return secret

    def preview(self, read):
        return dict(files=None, bytes=None)

    def initial_objects(self, identity, read, secrets):
        """导入型来源在创建时一次写入清单，远程来源留到启动时分页扫描。"""
        return []

    def page(self, job, secret, *, guard=None):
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

    def download(self, job, item, token, path, guard, received, *, check_size=None):
        """写入执行器分配的暂存文件，传输时检查租约并上报实际接收字节。"""
        raise NotImplementedError

    def test_file(self, store, settings, job, item, token, guard, received):
        from webapp.tasks.datasets.cleanup import workspace_task
        from webapp.disk_budget import DiskBudget

        with DiskBudget(store.directory, settings()[0]).lease(
                'test', task=workspace_task(job['id']), reserve=max(MIB, item['size'])) as lease:
            return self.download(job, item, token, lease.path / 'payload', guard, received, check_size=lease.check)

    def publisher(self, mode):
        """使用对应保存器，需要特殊对象键或校验规则的来源可覆盖。"""
        from webapp.tasks.datasets.destinations import DATASET_DESTINATIONS

        return DATASET_DESTINATIONS[mode].publish

    def settlement_metadata(self, db, item, error):
        return None, error, 0

    def publish_manifest(self, store, settings, job, storage, guard, check_publication):
        raise NotImplementedError
