"""各数据集来源的文件并发；直链严格使用实例保存的固定值。"""
from webapp.config.schema import DEFAULTS
from webapp.tasks.datasets.sources import dataset_source
from webapp.tasks.storage.workspace import MIB


MAX_FILE_CONCURRENCY = 2**31 - 1
MAX_AUTOMATIC_WORKERS = 16


def automatic_workers(resources):
    return min(MAX_AUTOMATIC_WORKERS, max(4, int(resources['cpu_cores'] * 2)))


def worker_capacity(resources):
    # 对象存储按两路分片传输估算，覆盖源站和 SDK 的缓冲。
    budget = min(resources['memory_available'] // 3, resources['memory_total'] // 4)
    return max(1, min(MAX_FILE_CONCURRENCY, int(budget // (80 * MIB)))), automatic_workers(resources)


def file_capacity_limits(resources, config, source_type):
    key = dataset_source(source_type).concurrency_key
    requested = config.get(key, DEFAULTS[key])
    if source_type == 'links':
        # 直链不采样资源、不爬升或退避容量。重试只影响对应文件的可领取时间。
        return requested, requested
    requested = requested or automatic_workers(resources)
    maximum, _ = worker_capacity(resources)
    return min(maximum, requested), requested
