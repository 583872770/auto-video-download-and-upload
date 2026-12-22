"""数据集来源注册表。领取、租约和结算由共享执行器负责。"""
from webapp.tasks.datasets.sources.huggingface import HuggingFaceSource
from webapp.tasks.datasets.sources.nemoarchive import NemoSource
from webapp.tasks.datasets.sources.links import LinkSource


DATASET_SOURCES = {'huggingface': HuggingFaceSource(), 'nemo': NemoSource(), 'links': LinkSource()}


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
