"""Configuration metadata shared by validation, persistence and fleet projections.

Keep this module dependency-free apart from the standard library: storage and
download helpers import it too. Classifications describe existing consumers;
they do not imply that a value can be hot-applied to an already running task.
Domain and cross-field validation remains with the relevant service.
"""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable


@dataclass(frozen=True)
class Setting:
    # Defaults are immutable scalars; mutable collections use a fresh factory.
    default: str | int | bool | None = ''
    factory: Callable[[], list] | None = None
    limits: tuple[int, int] | None = None
    scope: str = 'local'
    download: bool = True
    resource_override: bool = False
    persist_runtime: bool = False
    pipeline_key: bool = False
    family: str = ''
    custom: bool = False
    secret: bool = False

    def __post_init__(self):
        if type(self.default) not in (str, int, bool, type(None)):
            raise ValueError('Use a factory for mutable configuration defaults.')
        if self.scope not in ('local', 'policy', 'task'):
            raise ValueError('A setting must have exactly one fleet scope.')
        if self.limits is not None:
            low, high = self.limits
            if type(self.default) is not int or not low <= self.default <= high:
                raise ValueError('Integer defaults must be within their validation range.')
        if self.resource_override and self.limits is None:
            raise ValueError('Resource overrides need an integer validation range.')

    @property
    def value_type(self):
        return list if self.factory is not None else type(self.default)

    def default_value(self):
        return self.factory() if self.factory is not None else self.default


# A setting's default, range and consumer memberships are declared together.
# Preserve order: it is also the order used when saving config.yaml.
SETTINGS = MappingProxyType({
    'path': Setting('videos', scope='task'),
    'dir': Setting(scope='task'),
    'proxy': Setting(),
    'proxy_mode': Setting('manual'),
    'browser_executable': Setting(download=False),
    'js_runtimes': Setting(None, download=False, custom=True),
    'download_attempts': Setting(3, limits=(1, 10), scope='policy'),
    'min_free_gb': Setting(2, limits=(0, 10000), resource_override=True, persist_runtime=True),
    'log_retention_days': Setting(0, limits=(0, 3650), persist_runtime=True),
    'max_log_mb': Setting(10, limits=(1, 1000), persist_runtime=True),
    'workbench_log_lines': Setting(500, limits=(1, 2000)),
    'shard_downloads': Setting(True, scope='task'),
    'storage_mode': Setting('local', scope='task'),
    'fragment_concurrency': Setting(8, limits=(1, 16), scope='policy', persist_runtime=True, pipeline_key=True),
    'youtube_source_address': Setting(),
    'youtube_start_interval': Setting(50, limits=(0, 600)),
    'youtube_task_rest_interval': Setting(10, limits=(0, 3600), persist_runtime=True, pipeline_key=True),
    'youtube_throttle_cooldown': Setting(300, limits=(30, 3600)),
    'youtube_sleep_preset': Setting(True),
    'youtube_cookie_pool': Setting(factory=list, persist_runtime=True, pipeline_key=True, custom=True),
    'youtube_cookie_session_limit': Setting(1, limits=(1, 64), resource_override=True,
                                          persist_runtime=True, pipeline_key=True),
    'youtube_cookie_pool_start_interval': Setting(0, limits=(0, 600), resource_override=True,
                                                persist_runtime=True, pipeline_key=True),
    'download_task_limit': Setting(0, limits=(0, 64), resource_override=True,
                                              persist_runtime=True, pipeline_key=True),
    'download_auto_reduce': Setting(False, persist_runtime=True, pipeline_key=True),
    'dataset_file_concurrency': Setting(64, limits=(0, 2**31 - 1)),
    'links_file_concurrency': Setting(0, limits=(0, 2**31 - 1)),
    'nemo_file_concurrency': Setting(64, limits=(0, 2**31 - 1)),
    'nemo_download_enabled': Setting(True),
    'nemo_request_interval_enabled': Setting(True),
    'nemo_request_interval_min_ms': Setting(500, limits=(0, 600_000)),
    'nemo_request_interval_max_ms': Setting(1000, limits=(0, 600_000)),
    'nemo_retry_after_enabled': Setting(True),
    'youtube_hourly_start_limit': Setting(0, limits=(0, 5000), family='pacing'),
    'youtube_daily_start_limit': Setting(0, limits=(0, 5000), family='pacing'),
    'postprocess_limit': Setting(8, limits=(1, 8), persist_runtime=True),
    'disk_budget_gb': Setting(120, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_test_budget_gb': Setting(120, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_sample_budget_mb': Setting(3072, limits=(0, 102400), family='disk', persist_runtime=True),
    'disk_browser_budget_mb': Setting(1023, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_log_budget_mb': Setting(64, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_import_budget_mb': Setting(1024, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_cache_budget_mb': Setting(256, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_min_free_gb': Setting(10, limits=(0, 100000), family='disk', persist_runtime=True),
    'disk_resume_free_gb': Setting(15, limits=(0, 100000), family='disk', persist_runtime=True),
    'disk_upload_limit_mb': Setting(256, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_success_log_hours': Setting(24, limits=(1, 100000), family='disk', persist_runtime=True),
    'disk_failure_log_days': Setting(7, limits=(1, 100000), family='disk', persist_runtime=True),
    'oss_endpoint': Setting(family='oss', scope='task'),
    'oss_bucket': Setting(family='oss', scope='task'),
    'oss_prefix': Setting('videos', family='oss', scope='task'),
    'oss_access_key_id': Setting(family='oss', scope='task'),
    'oss_access_key_secret': Setting(family='oss', secret=True, scope='task'),
    'oss_security_token': Setting(family='oss', secret=True, scope='task'),
    'oss_upload_threads': Setting(2, limits=(1, 8), family='oss', scope='task'),
    'oss_part_size_mb': Setting(8, limits=(4, 64), family='oss', scope='task'),
    'oss_upload_limit': Setting(2, limits=(1, 8), family='oss', scope='task'),
    'tos_region': Setting(scope='task'),
    'tos_bucket': Setting(scope='task'),
    'tos_prefix': Setting(scope='task'),
    'tos_access_key_id': Setting(scope='task', secret=True),
    'tos_access_key_secret': Setting(scope='task', secret=True),
    'tos_security_token': Setting(scope='task', secret=True),
    'ks3_endpoint': Setting(scope='task'),
    'ks3_region': Setting(scope='task'),
    'ks3_bucket': Setting(scope='task'),
    'ks3_prefix': Setting(scope='task'),
    'ks3_access_key_id': Setting(scope='task', secret=True),
    'ks3_access_key_secret': Setting(scope='task', secret=True),
})


def default_settings(*, family=None):
    """Return fresh defaults without sharing a mutable account selection."""
    return {key: spec.default_value() for key, spec in SETTINGS.items()
            if family is None or spec.family == family}


# Consumer projections from the shared setting definitions.
DEFAULTS = default_settings()
DOWNLOAD_FIELDS = {key for key, spec in SETTINGS.items() if spec.download}
INTEGER_FIELDS = {key: spec.limits for key, spec in SETTINGS.items() if spec.limits is not None}
TEXT_FIELDS = {key for key, spec in SETTINGS.items() if spec.value_type is str and not spec.custom}
POLICY_FIELDS = {key for key, spec in SETTINGS.items() if spec.scope == 'policy'}
TASK_FIELDS = {key for key, spec in SETTINGS.items() if spec.scope == 'task'}
LOCAL_FIELDS = {key for key, spec in SETTINGS.items() if spec.scope == 'local'}
RESOURCE_LIMITS = {key: spec.limits for key, spec in SETTINGS.items() if spec.resource_override}
RUNTIME_FIELDS = tuple(key for key, spec in SETTINGS.items() if spec.persist_runtime)
PIPELINE_KEY_FIELDS = tuple(key for key, spec in SETTINGS.items() if spec.pipeline_key)
DISK_DEFAULTS = default_settings(family='disk')
DISK_FIELDS = set(DISK_DEFAULTS)
OSS_DEFAULTS = default_settings(family='oss')
OSS_FIELDS = set(OSS_DEFAULTS)
OSS_INTEGER_FIELDS = {key: INTEGER_FIELDS[key] for key in OSS_DEFAULTS if key in INTEGER_FIELDS}
OSS_SECRETS = {key for key in OSS_FIELDS if SETTINGS[key].secret}
PACING_FIELDS = {key for key, spec in SETTINGS.items() if spec.family == 'pacing'}
