"""数据集保存注册表。发布、探测和未完成分片回收按保存方式配对。"""
from dataclasses import dataclass
from typing import Callable

from webapp.tasks.datasets.destinations import ks3, local, oss, tos
from webapp.tasks.storage import configuration


def storage_settings(job, secret):
    if 'storage' in secret:
        return secret['storage']
    return {**configuration.defaults(), 'storage_mode': job['storage_mode'], 'tos_region': job['region'],
            'tos_bucket': job['bucket'], 'tos_prefix': job['prefix'],
            'tos_access_key_id': secret.get('access_key', ''), 'tos_access_key_secret': secret.get('secret_key', ''),
            'tos_security_token': secret.get('security_token', '')}


@dataclass(frozen=True)
class DatasetDestination:
    publish: Callable
    abort: Callable | None = None
    probe: Callable | None = None


DATASET_DESTINATIONS = {
    'local': DatasetDestination(local.publish_local),
    'oss': DatasetDestination(oss.publish_to_oss, oss.abort_oss),
    'tos': DatasetDestination(tos.publish_to_tos, tos.abort_tos, tos.probe_tos),
    'ks3': DatasetDestination(ks3.publish_to_ks3, ks3.abort_ks3),
}
