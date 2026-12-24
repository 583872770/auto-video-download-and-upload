"""Shared schema and transactional SQL for MySQL (with SQLite test support)."""
import hashlib
import json
import os
import re
from pathlib import Path
import threading
from datetime import datetime

from sqlalchemy import (BigInteger, CheckConstraint, Column, Float as SAFloat, Index, Integer, LargeBinary, MetaData, String,
                        Table, Text, create_engine, event, func, inspect, select, text)
from sqlalchemy.dialects.mysql import DOUBLE, MEDIUMBLOB, MEDIUMTEXT, insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.pool import NullPool
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import ColumnElement
from webapp.tasks.datasets.sources import DATASET_SOURCES
from webapp.tasks.datasets.sources.base import MAX_LINK_CHARS, MAX_PATH_CHARS
from webapp.schema_comments import apply_schema_comments

ROOT = Path(__file__).resolve().parents[1]


def schema_token(url):
    """Only a supervisor using these exact schema sources can skip child DDL."""
    digest = hashlib.sha256(url.encode('utf-8'))
    digest.update(Path(__file__).read_bytes())
    return digest.hexdigest()


# 租约与时间游标要求双精度。普通文本用 TEXT，仅对可能超过 65535 字节的载荷单独扩容。
Float = SAFloat().with_variant(DOUBLE(asdecimal=False), 'mysql')
MediumText = Text().with_variant(MEDIUMTEXT(), 'mysql')
# 空时间使用小于所有合法日期的排序键，接口再显示为空。
NO_DOWNLOAD_TIME = -62135596801


class DownloadedAt(ColumnElement):
    inherit_cache = True
    type = BigInteger()


@compiles(DownloadedAt, 'sqlite')
def sqlite_downloaded_at(element, compiler, **kwargs):
    return ("(COALESCE(CASE WHEN action = 'download' AND status = 'succeeded' "
            f"THEN CAST(strftime('%s', finished_at) AS INTEGER) END, {NO_DOWNLOAD_TIME}))")


@compiles(DownloadedAt, 'mysql')
def mysql_downloaded_at(element, compiler, **kwargs):
    # 按 ISO 时间自带的偏移换算为 UTC，避免实例时区和数据库连接时区影响排序。
    return f"""(CAST(COALESCE(CASE WHEN action = 'download' AND status = 'succeeded' THEN
        TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00',
            CAST(REPLACE(LEFT(finished_at, 19), 'T', ' ') AS DATETIME)) -
        CASE SUBSTRING(finished_at, 20, 1)
            WHEN '+' THEN 1 WHEN '-' THEN -1 ELSE 0
        END * (CAST(COALESCE(NULLIF(SUBSTRING(finished_at, 21, 2), ''), '0') AS SIGNED) * 3600 +
               CAST(COALESCE(NULLIF(SUBSTRING(finished_at, 24, 2), ''), '0') AS SIGNED) * 60)
        END, {NO_DOWNLOAD_TIME}) AS SIGNED))"""


metadata = MetaData()
tasks = Table('tasks', metadata,
    Column('id', String(32), primary_key=True), Column('seq', BigInteger, nullable=False, unique=True),
    Column('action', String(32), nullable=False), Column('status', String(24), nullable=False),
    Column('created_at', String(40), nullable=False), Column('started_at', String(40)), Column('finished_at', String(40)),
    Column('payload', MediumText, nullable=False), Column('result', MediumText),
    Column('error', Text), Column('progress', MediumText),
    Column('batch_id', String(32)), Column('video_id', String(256)), Column('source_key', String(128)),
    Column('url', Text), Column('title', Text, nullable=False, default='', server_default=text("('')")),
    Column('worker_id', String(128)), Column('lease_until', Float),
    Column('instance_id', String(64)), Column('target_instance_id', String(64)), Column('policy_version', BigInteger),
    Column('attempts', Integer, nullable=False, server_default='0'),
    Column('max_attempts', Integer, nullable=False, server_default='3'),
    Column('logs_pruned', Integer, nullable=False, server_default='0'),
    Column('available_at', Float, nullable=False, server_default='0'))
Index('ix_tasks_queue', tasks.c.status, tasks.c.available_at, tasks.c.seq)
Index('ix_tasks_dispatch', tasks.c.action, tasks.c.status, tasks.c.available_at)
Index('ix_tasks_action_seq', tasks.c.action, tasks.c.seq)
Index('ix_tasks_status_seq', tasks.c.status, tasks.c.seq)
Index('ix_tasks_finished_time', tasks.c.finished_at, tasks.c.seq)
Index('ix_tasks_history_order', tasks.c.status, tasks.c.finished_at, tasks.c.seq)
Index('ix_tasks_batch_seq', tasks.c.batch_id, tasks.c.seq)
Index('ix_tasks_batch_ready', tasks.c.batch_id, tasks.c.status, tasks.c.seq)
Index('ix_tasks_video', tasks.c.video_id)
Index('ix_tasks_job_video', tasks.c.batch_id, tasks.c.action, tasks.c.video_id, tasks.c.seq)
# 函数索引复用当前任务字段，多个实例可继续读写同一张表。
Index('ix_tasks_job_downloaded', tasks.c.batch_id, tasks.c.action, DownloadedAt(), tasks.c.seq)
# Production title search is independent of ID lookup. SQLite only hosts tests.
Index('ft_tasks_title', tasks.c.title, mysql_prefix='FULLTEXT',
      mysql_with_parser='ngram').ddl_if(dialect='mysql')
Index('ix_tasks_url_prefix', tasks.c.batch_id, tasks.c.url, mysql_length={'url': 128})
Index('ix_tasks_title_prefix', tasks.c.title, mysql_length=191)
Index('ix_tasks_lease', tasks.c.status, tasks.c.lease_until)
Index('ix_tasks_instance_status', tasks.c.instance_id, tasks.c.status, tasks.c.action)
Index('ix_tasks_instance_lease', tasks.c.instance_id, tasks.c.status, tasks.c.lease_until)
Index('ix_tasks_target_queue', tasks.c.target_instance_id, tasks.c.status, tasks.c.available_at)
Index('ix_tasks_log_retention', tasks.c.logs_pruned, tasks.c.finished_at)

# Event-maintained incident groups. Reading global notifications never scans tasks.
notifications = Table('download_notifications', metadata,
    Column('id', String(64), primary_key=True), Column('instance_id', String(64), nullable=False),
    Column('job_id', String(32)), Column('code', String(64), nullable=False),
    Column('status', String(16), nullable=False),
    Column('active_count', BigInteger, nullable=False), Column('action_count', BigInteger, nullable=False),
    Column('first_seen', Float, nullable=False), Column('updated_at', Float, nullable=False),
    Column('resolved_at', Float), Column('detail', Text, nullable=False))
Index('ix_notifications_status_recent', notifications.c.status, notifications.c.updated_at, notifications.c.id)
Index('ix_notifications_instance_status', notifications.c.instance_id, notifications.c.status, notifications.c.updated_at)
Index('ix_notifications_job', notifications.c.job_id, notifications.c.status)
notification_tasks = Table('download_notification_tasks', metadata,
    Column('task_id', String(32), primary_key=True), Column('group_id', String(64), nullable=False),
    Column('state', String(16), nullable=False), Column('first_seen', Float, nullable=False),
    Column('updated_at', Float, nullable=False), Column('retry_at', Float), Column('escalate_at', Float),
    Column('detail', Text, nullable=False))
Index('ix_notification_tasks_group', notification_tasks.c.group_id, notification_tasks.c.updated_at, notification_tasks.c.task_id)
Index('ix_notification_tasks_escalation', notification_tasks.c.escalate_at, notification_tasks.c.task_id)
snapshots = Table('task_snapshots', metadata, Column('id', String(64), primary_key=True), Column('payload', MediumText, nullable=False))
counters = Table('task_counters', metadata, Column('scope', String(80), primary_key=True),
                 Column('status', String(24), primary_key=True), Column('value', BigInteger, nullable=False))
rotations = Table('rotation_counters', metadata, Column('id', String(128), primary_key=True),
                  Column('succeeded', BigInteger, nullable=False, server_default='0'),
                  Column('failed', BigInteger, nullable=False, server_default='0'))
sequences = Table('sequence_counters', metadata, Column('key', String(32), primary_key=True),
                  Column('value', BigInteger, nullable=False))
settings = Table('schema_settings', metadata, Column('key', String(128), primary_key=True), Column('value', MediumText))
# None denotes the timestamp at database initialization, not a stored NULL.
# Database copy admission distinguishes bootstrap from application data.
BOOTSTRAP_SETTINGS = {
    'downloads_paused': 'false',
    'download_statistics_active:local': '',
    'download_statistics_since': None,
    'download_test_statistics_since': None,
}
cookie_profiles = Table('youtube_cookie_profiles', metadata,
    Column('scope', String(64), primary_key=True), Column('id', String(32), primary_key=True),
    Column('name', String(80), nullable=False), Column('content', MediumText, nullable=False),
    Column('created_at', String(40), nullable=False),
    Column('deleted', Integer, nullable=False, server_default='0'))
cookie_bindings = Table('youtube_cookie_bindings', metadata,
    Column('credential', String(64), primary_key=True),
    Column('scope', String(64), nullable=False))

# Global account metadata is independent of executor-local credentials. Secrets
# are authenticated ciphertext; ordinary queries never need the encryption key.
youtube_accounts = Table('youtube_accounts', metadata,
    Column('id', String(32), primary_key=True),
    Column('email', String(254), nullable=False),
    Column('normalized_email', String(254), nullable=False, unique=True),
    Column('secrets_ciphertext', Text, nullable=False), Column('key_id', String(32), nullable=False),
    Column('note', Text, nullable=False), Column('instance_id', String(64)),
    Column('version', Integer, nullable=False),
    Column('disabled_at', BigInteger),
    Column('created_at', Float, nullable=False), Column('updated_at', Float, nullable=False))
Index('ix_youtube_accounts_instance', youtube_accounts.c.instance_id)
youtube_account_owners = Table('youtube_account_owners', metadata,
    Column('normalized_email', String(254), primary_key=True), Column('instance_id', String(64), nullable=False))
youtube_account_cookies = Table('youtube_account_cookies', metadata,
    Column('instance_id', String(64), primary_key=True), Column('profile_id', String(32), primary_key=True),
    Column('account_id', String(32), nullable=False), Column('confirmed_by', String(64), nullable=False),
    Column('created_at', Float, nullable=False))
Index('uq_youtube_account_cookie', youtube_account_cookies.c.account_id, unique=True)
youtube_account_audit = Table('youtube_account_audit', metadata,
    Column('id', String(32), primary_key=True), Column('account_id', String(32), nullable=False),
    Column('actor', String(64), nullable=False), Column('action', String(32), nullable=False),
    Column('occurred_at', Float, nullable=False))
youtube_profile_auth = Table('youtube_profile_auth', metadata,
    Column('instance_id', String(64), primary_key=True), Column('profile_id', String(32), primary_key=True),
    Column('fingerprint', String(64), nullable=False), Column('context', String(64), nullable=False),
    Column('auth', Text, nullable=False), Column('last_valid_at', Float, nullable=False))

# Updated in the existing fenced settlement transaction, without extra commits.
runtime_hours = Table('download_runtime_hours', metadata,
    Column('scope', String(64), primary_key=True), Column('hour', BigInteger, primary_key=True),
    Column('outcome', String(24), primary_key=True), Column('reason', String(64), primary_key=True),
    Column('task_count', BigInteger, nullable=False), Column('file_count', BigInteger, nullable=False),
    Column('file_bytes', BigInteger, nullable=False), Column('elapsed_seconds', Float, nullable=False))

# Durable, secret-free audit trail for Cookie authentication, cooldown and
# adaptive pacing decisions.  Cookie values are never stored here.
youtube_cookie_events = Table('youtube_cookie_events', metadata,
    Column('id', String(32), primary_key=True), Column('seq', BigInteger, nullable=False, unique=True),
    Column('scope', String(128), nullable=False), Column('profile_id', String(32)),
    Column('profile_name', String(80)), Column('incident_id', String(32)),
    Column('event_type', String(32), nullable=False), Column('phase', String(32)),
    Column('kind', String(64)), Column('message', Text, nullable=False),
    Column('http_status', Integer), Column('retry_after', Float),
    Column('occurred_at', Float, nullable=False), Column('previous_interval', Integer),
    Column('new_interval', Integer), Column('previous_state', String(32)),
    Column('new_state', String(32)), Column('cooldown_until', Float),
    Column('task_id', String(32)), Column('metadata', Text, nullable=False))
Index('ix_youtube_cookie_events_profile_time', youtube_cookie_events.c.profile_id,
      youtube_cookie_events.c.occurred_at)
Index('ix_youtube_cookie_events_incident', youtube_cookie_events.c.incident_id)

download_resources = Table('download_resources', metadata,
    Column('key', String(64), primary_key=True), Column('state', Text, nullable=False))
download_permits = Table('download_permits', metadata,
    Column('token', String(32), primary_key=True), Column('resource', String(64), primary_key=True),
    Column('task_id', String(32), nullable=False), Column('owner', String(128), nullable=False),
    Column('units', Integer, nullable=False))
Index('ix_download_permits_resource', download_permits.c.resource)
batches = Table('batches', metadata, Column('id', String(32), primary_key=True),
                Column('seq', BigInteger, nullable=False, unique=True), Column('created_at', String(40), nullable=False),
                Column('name', Text, nullable=False, default='', server_default=text("('')")))
download_lists = Table('download_lists', metadata,
    Column('id', String(32), primary_key=True), Column('customer', String(200), nullable=False),
    Column('name', String(200), nullable=False), Column('price', String(32), nullable=False),
    Column('unit', String(8), nullable=False), Column('released', Integer, nullable=False, server_default='0'),
    *(Column(name, BigInteger, nullable=False, server_default='0') for name in
      ('file_count', 'file_bytes', 'test_file_count', 'test_file_bytes', 'test_succeeded', 'skipped')))
Index('ix_download_lists_released', download_lists.c.released, download_lists.c.id)
reservations = Table('download_reservations', metadata, Column('key', String(128), primary_key=True),
                     Column('task_id', String(32), nullable=False))
job_profiles = Table('job_profiles', metadata,
    Column('id', String(32), primary_key=True), Column('note', Text, nullable=False),
    Column('revision', Integer, nullable=False),
    Column('archived', Integer, nullable=False), Column('deleted', Integer, nullable=False),
    Column('price_set', Integer, nullable=False), Column('updated_at', String(40), nullable=False),
    Column('edit_version', BigInteger, nullable=False, server_default='1'))
Index('ix_job_profiles_lifecycle', job_profiles.c.deleted, job_profiles.c.archived, job_profiles.c.id)
console_users = Table('console_users', metadata,
    Column('username', String(64), primary_key=True), Column('password_hash', String(512), nullable=False),
    Column('role', String(16), nullable=False), Column('enabled', Integer, nullable=False, server_default='1'),
    Column('revision', BigInteger, nullable=False, server_default='1'))
job_imports = Table('job_imports', metadata, Column('id', String(32), primary_key=True),
    Column('job_id', String(32), nullable=False), Column('revision', Integer, nullable=False), Column('task_id', String(32)))
Index('ix_job_imports_job', job_imports.c.job_id)
job_removed = Table('job_removed', metadata, Column('task_id', String(32), primary_key=True),
    Column('previous_status', String(24), nullable=False))
job_events = Table('job_events', metadata, Column('id', String(32), primary_key=True),
    Column('seq', BigInteger, nullable=False, unique=True), Column('job_id', String(32), nullable=False),
    Column('created_at', String(40), nullable=False), Column('message', Text, nullable=False))
Index('ix_job_events_page', job_events.c.job_id, job_events.c.seq)
# 数据集任务可以使用同一 MySQL 服务上的专用库，视频实例用各自的默认库。
dataset_schema = os.environ.get('VIDEO_DATASET_MYSQL_SCHEMA', '').strip() or None
if dataset_schema and not re.fullmatch(r'[A-Za-z0-9_]{1,64}', dataset_schema):
    raise ValueError('VIDEO_DATASET_MYSQL_SCHEMA 必须是有效的 MySQL 数据库名。')

dataset_jobs = Table('dataset_jobs', metadata,
    Column('id', String(32), primary_key=True),
    Column('name', String(100), nullable=False),
    Column('source', String(256), nullable=False),
    Column('source_type', String(16), nullable=False, server_default='huggingface'),
    Column('region', String(64), nullable=False),
    Column('bucket', String(63), nullable=False),
    Column('prefix', Text, nullable=False),
    Column('key_id', String(24), nullable=False),
    Column('secrets_ciphertext', Text, nullable=False),
    Column('state', String(24), nullable=False),
    Column('paused', Integer, nullable=False, server_default='0'),
    Column('busy', Integer, nullable=False, server_default='0'),
    Column('created_at', Float, nullable=False),
    Column('cursor', MediumText),
    Column('storage_mode', String(8), nullable=False, server_default='tos'),
    Column('transfer_started_at', Float),
    Column('finished_at', Float),
    Column('scan_owner', String(32)),
    Column('scan_instance_id', String(64)),
    Column('scan_until', Float, nullable=False, server_default='0'),
    Column('error', Text),
    *(Column(key, BigInteger, nullable=False, server_default='0') for key in
      ('total', 'total_bytes', 'completed', 'completed_bytes', 'failed')), schema=dataset_schema)
Index('ix_dataset_jobs_created', dataset_jobs.c.created_at, dataset_jobs.c.id)
dataset_job_profiles = Table('dataset_job_profiles', metadata,
    Column('job_id', String(32), primary_key=True),
    Column('customer', String(200), nullable=False),
    Column('storage', Text, nullable=False), schema=dataset_schema)
download_instance_tasks = Table('download_instance_tasks', metadata,
    Column('job_id', String(32), nullable=False),
    Column('instance_id', String(64), primary_key=True),
    Column('task_type', String(16), nullable=False),
    Column('dataset_state', String(16)),
    CheckConstraint("(task_type = 'youtube' AND dataset_state IS NULL) OR "
                    f"(task_type IN ({', '.join(map(repr, DATASET_SOURCES))}) AND dataset_state IS NOT NULL AND "
                    "dataset_state IN ('paused', 'running', 'stopping'))", name='ck_download_instance_task_source_v3'))
Index('ix_download_instance_tasks_job', download_instance_tasks.c.job_id, download_instance_tasks.c.task_type)
dataset_objects = Table('dataset_objects', metadata,
    Column('seq', BigInteger().with_variant(Integer, 'sqlite'), primary_key=True, autoincrement=True),
    Column('job_id', String(32), nullable=False),
    Column('path_hash', String(64), nullable=False),
    Column('path', String(MAX_PATH_CHARS), nullable=False),
    Column('content_hash', String(64), nullable=False),
    # NeMO 可合并多条编码后的来源地址。直链只在此保留行号、大小和核验信息。
    Column('source_meta', MediumText, nullable=False, server_default=text("('{}')")),
    Column('url', String(MAX_LINK_CHARS)),
    Column('size', BigInteger, nullable=False),
    Column('content_type', String(255)),
    Column('state', String(16), nullable=False, server_default='queued'),
    Column('available_at', Float, nullable=False, server_default='0'),
    Column('lease_until', Float, nullable=False, server_default='0'),
    Column('owner', String(32)),
    Column('instance_id', String(64)),
    Column('attempts', Integer, nullable=False, server_default='0'),
    Column('error', Text), schema=dataset_schema, sqlite_autoincrement=True)
Index('uq_dataset_objects_path', dataset_objects.c.job_id, dataset_objects.c.path_hash, unique=True)
Index('ix_dataset_objects_claim', dataset_objects.c.job_id, dataset_objects.c.state,
      dataset_objects.c.available_at, dataset_objects.c.seq)
Index('ix_dataset_objects_page', dataset_objects.c.job_id, dataset_objects.c.state, dataset_objects.c.seq)
Index('ix_dataset_objects_lease', dataset_objects.c.job_id, dataset_objects.c.state, dataset_objects.c.lease_until)
Index('ix_dataset_objects_instance', dataset_objects.c.instance_id, dataset_objects.c.state, dataset_objects.c.lease_until)

link_imports = Table('link_imports', metadata,
    Column('id', BigInteger().with_variant(Integer, 'sqlite'), primary_key=True, autoincrement=True),
    Column('job_id', String(32), nullable=False),
    Column('username', String(64), nullable=False),
    Column('size', BigInteger, nullable=False),
    *(Column(key, BigInteger, nullable=False, server_default='0') for key in
      ('received', 'lines', 'files', 'duplicates', 'first_seq', 'written', 'file_offset', 'next_chunk')),
    Column('last_digest', String(64)),
    Column('processed', BigInteger, nullable=False, server_default='0'),
    Column('name', String(100), nullable=False),
    Column('settings', Text, nullable=False),
    Column('state', String(16), nullable=False),
    Column('phase', String(24), nullable=False, server_default='uploading'),
    Column('error', String(256)),
    Column('owner', String(32)),
    Column('lease_until', Float, nullable=False, server_default='0'),
    Column('expires_at', Float, nullable=False), schema=dataset_schema)
Index('uq_link_import_job', link_imports.c.job_id, unique=True)
Index('ix_link_import_expiry', link_imports.c.expires_at)
Index('ix_link_import_work', link_imports.c.state, link_imports.c.lease_until, link_imports.c.id)
link_import_chunks = Table('link_import_chunks', metadata,
    Column('import_id', BigInteger, primary_key=True),
    Column('start_byte', BigInteger, primary_key=True),
    Column('payload', LargeBinary().with_variant(MEDIUMBLOB(), 'mysql'), nullable=False),
    schema=dataset_schema, sqlite_with_rowid=False)
link_manifest_chunks = Table('link_manifest_chunks', metadata,
    Column('job_id', String(32), primary_key=True),
    Column('chunk_no', BigInteger, primary_key=True),
    Column('first_seq', BigInteger, nullable=False),
    Column('last_seq', BigInteger, nullable=False),
    Column('row_count', Integer, nullable=False),
    Column('queued_offset', Integer, nullable=False, server_default='0'),
    Column('queued', Integer, nullable=False, server_default='0'),
    Column('payload', LargeBinary().with_variant(MEDIUMBLOB(), 'mysql'), nullable=False), schema=dataset_schema)
Index('ix_link_manifest_queue', link_manifest_chunks.c.job_id, link_manifest_chunks.c.queued,
      link_manifest_chunks.c.chunk_no)
Index('ix_link_manifest_seq', link_manifest_chunks.c.job_id, link_manifest_chunks.c.first_seq,
      link_manifest_chunks.c.last_seq)
link_failures = Table('link_failures', metadata,
    Column('job_id', String(32), primary_key=True),
    Column('object_seq', BigInteger, primary_key=True),
    Column('attempts', Integer, nullable=False),
    Column('instance_id', String(64)),
    Column('error', String(128), nullable=False),
    Column('generation', BigInteger, nullable=False, server_default='0'),
    Column('failed_at', Float, nullable=False), schema=dataset_schema)
Index('ix_link_failure_generation', link_failures.c.job_id, link_failures.c.generation, link_failures.c.object_seq)

nemo_scan_rounds = Table('nemo_scan_rounds', metadata,
    Column('id', BigInteger().with_variant(Integer, 'sqlite'), primary_key=True, autoincrement=True),
    Column('job_id', String(32), nullable=False), Column('kind', String(16), nullable=False),
    Column('started_at', Float, nullable=False), Column('finished_at', Float),
    Column('baseline', BigInteger, nullable=False), Column('last_seq', BigInteger, nullable=False),
    Column('review_requested', Integer, nullable=False, server_default='0'),
    *(Column(key, BigInteger, nullable=False, server_default='0') for key in
      ('directories', 'succeeded', 'added', 'matched')), schema=dataset_schema)
Index('ix_nemo_round_job', nemo_scan_rounds.c.job_id, nemo_scan_rounds.c.id)

nemo_scan_directories = Table('nemo_scan_directories', metadata,
    Column('seq', BigInteger().with_variant(Integer, 'sqlite'), primary_key=True, autoincrement=True),
    Column('round_id', BigInteger, nullable=False), Column('url_hash', String(64), nullable=False),
    Column('url', Text, nullable=False), Column('state', String(16), nullable=False),
    Column('attempts', Integer, nullable=False, server_default='0'), Column('error', Text),
    Column('started_at', Float), Column('finished_at', Float),
    Column('files', BigInteger), Column('children', BigInteger), schema=dataset_schema)
Index('uq_nemo_directory_url', nemo_scan_directories.c.round_id, nemo_scan_directories.c.url_hash, unique=True)
Index('ix_nemo_directory_queue', nemo_scan_directories.c.round_id, nemo_scan_directories.c.state, nemo_scan_directories.c.seq)

nemo_scan_matches = Table('nemo_scan_matches', metadata,
    Column('round_id', BigInteger, primary_key=True), Column('object_seq', BigInteger, primary_key=True),
    schema=dataset_schema)

dataset_file_runs = Table('dataset_file_runs', metadata,
    Column('object_seq', BigInteger, primary_key=True, autoincrement=False),
    Column('started_at', Float, nullable=False),
    Column('finished_at', Float, nullable=False),
    Column('logs', Text, nullable=False), schema=dataset_schema)

dataset_cleanup = Table('dataset_cleanup', metadata,
    Column('id', String(32), primary_key=True),
    Column('job_id', String(32), nullable=False),
    Column('instance_id', String(64), nullable=False),
    Column('object_key', Text),
    Column('upload_id', Text),
    Column('retry_at', Float, nullable=False, server_default='0'), schema=dataset_schema)
Index('ix_dataset_cleanup_job', dataset_cleanup.c.job_id)
Index('ix_dataset_cleanup_instance', dataset_cleanup.c.instance_id, dataset_cleanup.c.retry_at)

# 每个对象成功结算一次。交付图按执行实例和完成时间读取，独立于文件清单。
dataset_delivery_receipts = Table('dataset_delivery_receipts', metadata,
    Column('object_seq', BigInteger, primary_key=True, autoincrement=False),
    Column('instance_id', String(64), nullable=False),
    Column('completed_at', Float, nullable=False),
    Column('size', BigInteger, nullable=False), schema=dataset_schema)
Index('ix_dataset_delivery_receipts_window', dataset_delivery_receipts.c.instance_id,
      dataset_delivery_receipts.c.completed_at, dataset_delivery_receipts.c.size)


workers = Table('workers', metadata, Column('id', String(128), primary_key=True), Column('slot', String(64)),
                Column('pid', Integer), Column('heartbeat', Float), Column('task_id', String(32)),
                Column('state', String(24)), Column('message', Text))
instances = Table('download_instances', metadata,
    Column('id', String(64), primary_key=True), Column('name', String(100), nullable=False),
    Column('role', String(16), nullable=False), Column('host', String(200), nullable=False),
    Column('pid', Integer, nullable=False), Column('boot_id', String(32), nullable=False),
    Column('heartbeat', Float, nullable=False), Column('url', Text, nullable=False), Column('token', Text, nullable=False),
    Column('config', MediumText, nullable=False), Column('limits', Text, nullable=False),
    Column('paused', Integer, nullable=False, server_default='0'),
    Column('stop_requested', Integer, nullable=False, server_default='0'),
    Column('error', Text, nullable=False))
imports = Table('imports', metadata, Column('id', String(32), primary_key=True),
                Column('path', Text, nullable=False), Column('name', Text), Column('kind', String(8)),
                Column('offset', BigInteger, nullable=False, server_default='0'),
                Column('column_index', Integer, nullable=False, server_default='0'),
                Column('processed', BigInteger, nullable=False, server_default='0'),
                Column('added', BigInteger, nullable=False, server_default='0'),
                Column('duplicates', BigInteger, nullable=False, server_default='0'),
                Column('invalid', BigInteger, nullable=False, server_default='0'),
                Column('samples', Text, nullable=False, default='[]', server_default=text("('[]')")),
                Column('finished', Integer, nullable=False, server_default='0'))
download_sessions = Table('download_sessions', metadata,
    Column('id', String(32), primary_key=True), Column('status', String(24), nullable=False),
    Column('started_at', String(40), nullable=False), Column('ended_at', String(40)),
    *(Column(name, BigInteger, nullable=False, server_default='0') for name in
      ('attempted', 'running', 'succeeded', 'failed', 'skipped', 'test_succeeded', 'file_count', 'file_bytes')))
# 会话内按任务去重计数，视频标识、批次和错误详情统一从任务记录读取。
session_tasks = Table('download_session_tasks', metadata,
    Column('session_id', String(32), primary_key=True), Column('task_id', String(32), primary_key=True),
    Column('status', String(24), nullable=False), Column('started_at', String(40), nullable=False),
    Column('finished_at', String(40)))
deliveries = Table('download_deliveries', metadata,
    Column('id', String(64), primary_key=True), Column('seq', BigInteger, nullable=False, unique=True),
    Column('session_id', String(32), nullable=False), Column('task_id', String(32), nullable=False),
    Column('video_id', String(256)), Column('title', Text, nullable=False), Column('path', Text, nullable=False),
    Column('size', BigInteger, nullable=False), Column('created_at', String(40), nullable=False),
    Column('created_epoch', Float))
Index('ix_deliveries_session', deliveries.c.session_id, deliveries.c.seq)
Index('ix_deliveries_task_seq', deliveries.c.task_id, deliveries.c.seq)
Index('ix_deliveries_time', deliveries.c.session_id, deliveries.c.created_epoch)

# Multi-output requirements and immutable delivery artifacts.
delivery_contracts = Table('job_delivery_contracts', metadata,
    Column('job_id', String(32), primary_key=True), Column('version', Integer, primary_key=True),
    Column('spec', Text, nullable=False), Column('created_at', String(40), nullable=False))
delivery_runs = Table('delivery_runs', metadata,
    Column('task_id', String(32), primary_key=True), Column('job_id', String(32), nullable=False),
    Column('version', Integer, nullable=False), Column('spec', Text, nullable=False),
    Column('status', String(24), nullable=False), Column('test_mode', Integer, nullable=False, server_default='0'))
Index('ix_delivery_runs_job_status', delivery_runs.c.job_id, delivery_runs.c.status, delivery_runs.c.task_id)
delivery_requirements = Table('delivery_requirements', metadata,
    Column('task_id', String(32), primary_key=True), Column('key', String(64), primary_key=True),
    Column('kind', String(24), nullable=False), Column('language', String(32), nullable=False),
    Column('variant', String(64), nullable=False), Column('status', String(24), nullable=False),
    Column('error', Text), Column('artifact_id', String(64)), Column('waived_by', String(64)),
    Column('waived_reason', Text), Column('updated_at', String(40), nullable=False))
delivery_work = Table('delivery_work', metadata,
    Column('task_id', String(32), primary_key=True),
    Column('instance_id', String(64), nullable=False),
    Column('workspace', Text, nullable=False), Column('disk_lease', String(32), nullable=False),
    Column('plan', MediumText, nullable=False), Column('created_at', Float, nullable=False),
    Column('attempts', Integer, nullable=False, server_default='0'),
    Column('source_attempts', Integer, nullable=False))
Index('ix_delivery_work_instance', delivery_work.c.instance_id, delivery_work.c.created_at)
delivery_artifacts = Table('delivery_artifacts', metadata,
    Column('id', String(64), primary_key=True), Column('seq', BigInteger, nullable=False, unique=True),
    Column('job_id', String(32), nullable=False), Column('task_id', String(32), nullable=False),
    Column('contract_version', Integer, nullable=False),
    Column('video_id', String(256)), Column('title', Text, nullable=False),
    Column('kind', String(24), nullable=False), Column('language', String(32), nullable=False),
    Column('subtitle_source', String(24), nullable=False, server_default=''),
    Column('variant', String(64), nullable=False), Column('path', Text, nullable=False),
    Column('size', BigInteger, nullable=False), Column('instance_id', String(64), nullable=False),
    Column('storage', String(16), nullable=False), Column('object_key', Text),
    Column('available', Integer, nullable=False), Column('test_mode', Integer, nullable=False),
    Column('created_at', String(40), nullable=False))
Index('ix_delivery_artifacts_job_seq', delivery_artifacts.c.job_id, delivery_artifacts.c.seq)
Index('ix_delivery_artifacts_instance_seq', delivery_artifacts.c.instance_id, delivery_artifacts.c.seq)
Index('ix_delivery_artifacts_task', delivery_artifacts.c.task_id)
delivery_totals = Table('delivery_totals', metadata,
    Column('job_id', String(32), primary_key=True), Column('kind', String(24), primary_key=True),
    Column('test_mode', Integer, primary_key=True),
    Column('file_count', BigInteger, nullable=False), Column('file_bytes', BigInteger, nullable=False))

# Separate ledgers keep deleted test files out of delivery billing and avoid
# mixing test receipts with billable production deliveries.
test_files = Table('download_test_files', metadata,
    Column('id', String(64), primary_key=True), Column('seq', BigInteger, nullable=False, unique=True),
    Column('session_id', String(32), nullable=False), Column('task_id', String(32), nullable=False),
    Column('video_id', String(256)), Column('title', Text, nullable=False), Column('path', Text, nullable=False),
    Column('size', BigInteger, nullable=False), Column('created_at', String(40), nullable=False),
    Column('created_epoch', Float))
Index('ix_test_files_session', test_files.c.session_id, test_files.c.seq)
Index('ix_test_files_task_seq', test_files.c.task_id, test_files.c.seq)
Index('ix_test_files_time', test_files.c.session_id, test_files.c.created_epoch)
test_totals = Table('download_test_totals', metadata,
    Column('session_id', String(32), primary_key=True),
    Column('test_file_count', BigInteger, nullable=False, server_default='0'),
    Column('test_file_bytes', BigInteger, nullable=False, server_default='0'))

test_sample_policies = Table('test_sample_policies', metadata,
    Column('job_id', String(32), primary_key=True), Column('enabled', Integer, nullable=False),
    Column('maximum', Integer, nullable=False), Column('budget_mb', Integer, nullable=False),
    Column('hours', Integer, nullable=False), Column('failure_hours', Integer, nullable=False),
    Column('revision', Integer, nullable=False))
test_samples = Table('test_samples', metadata,
    Column('id', String(32), primary_key=True), Column('job_id', String(32), nullable=False),
    Column('task_id', String(32), nullable=False), Column('instance_id', String(64), nullable=False),
    Column('video_id', String(256)), Column('title', Text, nullable=False),
    Column('workspace', Text, nullable=False), Column('files', MediumText, nullable=False),
    Column('size', BigInteger, nullable=False), Column('state', String(16), nullable=False),
    Column('created', Float, nullable=False), Column('expires', Float, nullable=False),
    Column('view_until', Float, nullable=False), Column('review', String(16), nullable=False),
    Column('requested', Integer, nullable=False, server_default='0'),
    Column('reviewed_by', String(64)), Column('reviewed_at', Float), Column('revision', Integer, nullable=False))
Index('ix_test_samples_instance', test_samples.c.instance_id, test_samples.c.created)
Index('ix_test_samples_job', test_samples.c.job_id, test_samples.c.created)
Index('ix_test_samples_task', test_samples.c.task_id)
test_observation_hours = Table('test_observation_hours', metadata,
    Column('job_id', String(32), primary_key=True), Column('instance_id', String(64), primary_key=True),
    Column('account_id', String(64), primary_key=True), Column('hour', BigInteger, primary_key=True),
    Column('event', String(32), primary_key=True), Column('reason', String(64), primary_key=True),
    Column('count', BigInteger, nullable=False), Column('size', BigInteger, nullable=False),
    Column('seconds', Float, nullable=False))
Index('ix_test_observation_job_time', test_observation_hours.c.job_id, test_observation_hours.c.hour)
Index('ix_test_observation_instance_time', test_observation_hours.c.instance_id, test_observation_hours.c.hour)
test_observation_events = Table('test_observation_events', metadata,
    Column('id', String(64), primary_key=True), Column('job_id', String(32), nullable=False),
    Column('instance_id', String(64), nullable=False), Column('account_id', String(64), nullable=False),
    Column('created', Float, nullable=False), Column('task_id', String(32), nullable=False),
    Column('video_id', String(256)), Column('event', String(32), nullable=False),
    Column('reason', String(64), nullable=False), Column('message', Text, nullable=False))
Index('ix_test_events_job_time', test_observation_events.c.job_id, test_observation_events.c.created)
Index('ix_test_events_instance_time', test_observation_events.c.instance_id, test_observation_events.c.created)

# Keep schema documentation beside the schema declarations.  SQLAlchemy uses
# these comments for new MySQL databases; the comment migration applies them
# to an existing database without changing data or indexes.
apply_schema_comments(metadata)

for table in metadata.tables.values():
    # YouTube IDs and file paths are case sensitive. InnoDB supplies row locks;
    # the NO PAD binary collation also preserves distinct trailing characters.
    table.dialect_options['mysql'].update(
        engine='InnoDB', charset='utf8mb4', collate='utf8mb4_0900_bin')

_lock = threading.Lock()
_engines = {}


class SchemaInitializationBusy(RuntimeError):
    """Another initializer holds the schema advisory lock."""


class SchemaMismatch(ValueError):
    """An existing database does not implement the current schema."""


class Database:
    def __init__(self, directory, url=None, *, startup_report=None):
        self.startup_report = startup_report or (lambda message: None)
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        config = self.directory / 'database.json'
        if url is None and self.directory == ROOT / '.cache' / 'web':
            url = os.environ.get('VIDEO_DATABASE_URL')
        if url is None and config.is_file():
            url = json.loads(config.read_text(encoding='utf-8'))['url']
        self.url = url or 'sqlite:///' + (self.directory / 'tasks.sqlite3').as_posix()
        if self.url.startswith('mysql://'):
            self.url = self.url.replace('mysql://', 'mysql+pymysql://', 1)
        if not self.url.startswith(('sqlite:///', 'mysql+pymysql://')):
            raise ValueError('数据库仅支持 MySQL。请检查 VIDEO_DATABASE_URL 或 .cache/web/database.json 中的旧连接；本地启动可在项目 .env 中配置 MYSQL_HOST、MYSQL_DATABASE、MYSQL_USER、MYSQL_PASSWORD。')
        with _lock:
            if self.url not in _engines:
                options = {'connect_args': {'timeout': 30}} if self.url.startswith('sqlite:') else {}
                if self.url.startswith('mysql:') or self.url.startswith('mysql+pymysql:'):
                    options.update(isolation_level='READ COMMITTED', connect_args={
                        'charset': 'utf8mb4', 'binary_prefix': True, 'connect_timeout': 10, 'read_timeout': 60, 'write_timeout': 60})
                if self.url.startswith('sqlite:'):
                    options['poolclass'] = NullPool
                else:
                    # Engines are process-local: bound both idle and busy connections.
                    # Dynamic pool sizing based on role (main vs worker) and total budget
                    from webapp.db_pool_calculator import calculate_pool_size
                    is_worker = os.environ.get('VIDEO_WORKER_PROCESS') == 'true'
                    pool_size, max_overflow = calculate_pool_size(is_worker=is_worker)
                    options.update(pool_size=pool_size, max_overflow=max_overflow,
                                   pool_timeout=15, pool_pre_ping=True, pool_recycle=300)
                engine = create_engine(self.url, hide_parameters=True, **options)
                if engine.dialect.name == 'sqlite':
                    @event.listens_for(engine, 'connect')
                    def configure(dbapi, _):
                        dbapi.execute('PRAGMA busy_timeout=30000')
                        dbapi.execute('PRAGMA journal_mode=WAL')
                self.engine = engine
                try:
                    if self.mysql:
                        with engine.connect():
                            if engine.dialect.is_mariadb or engine.dialect.server_version_info < (8, 4):
                                raise ValueError('请使用 MySQL 8.4 或更新版本，不支持 MariaDB。')
                    if not self.mysql or os.environ.get('VIDEO_WORKER_SCHEMA_READY') != schema_token(self.url):
                        self.initialize()
                except Exception:
                    engine.dispose()
                    raise
                _engines[self.url] = engine
            self.engine = _engines[self.url]

    @property
    def mysql(self):
        return self.engine.dialect.name == 'mysql'

    @property
    def sqlite(self):
        return self.engine.dialect.name == 'sqlite'

    @property
    def supports_skip_locked(self):
        return self.mysql

    def schema(self):
        return metadata

    def insert(self, table):
        return (mysql_insert if self.mysql else sqlite_insert)(table)

    def ignore(self, table, values):
        statement = self.insert(table).values(values)
        if self.mysql:
            # Do not use INSERT IGNORE: it also hides invalid/oversized data.
            column = next(iter(table.primary_key))
            return statement.on_duplicate_key_update({column.name: column})
        return statement.on_conflict_do_nothing()

    def upsert(self, table, values, keys, updates=None):
        statement = self.insert(table).values(values)
        if updates is None:
            incoming = statement.inserted if self.mysql else statement.excluded
            updates = {column.name: incoming[column.name] for column in table.c
                       if column.name not in keys and column.computed is None}
        if self.mysql:
            return statement.on_duplicate_key_update(updates)
        return statement.on_conflict_do_update(index_elements=keys, set_=updates)

    def ensure(self, db, table, values):
        return db.execute(self.ignore(table, values))

    def reserve_downloads(self, db, rows):
        statement = self.ignore(reservations, rows)
        if not self.mysql:
            return set(db.execute(statement.returning(reservations.c.task_id)).scalars())
        db.execute(statement)
        # MySQL has no INSERT RETURNING, and FOUND_ROWS makes a duplicate no-op
        # report rowcount=1. Compare UUID ownership inside the same transaction.
        return set(db.execute(select(reservations.c.task_id).where(
            reservations.c.key.in_([row['key'] for row in rows]),
            reservations.c.task_id.in_([row['task_id'] for row in rows]))).scalars())

    def sequence(self, db, key, count=1):
        if self.mysql:
            # LAST_INSERT_ID(expr) is connection-local, and the OK packet
            # exposes its value as lastrowid without a separate SELECT.
            statement = self.insert(sequences).values(key=key, value=func.last_insert_id(count))
            result = db.execute(statement.on_duplicate_key_update(
                value=func.last_insert_id(sequences.c.value + count)))
            return result.lastrowid - count + 1
        self.ensure(db, sequences, {'key': key, 'value': 0})
        statement = sequences.update().where(sequences.c.key == key).values(value=sequences.c.value + count)
        end = db.execute(statement.returning(sequences.c.value)).scalar_one()
        return end - count + 1

    def initialize(self):
        if not self.mysql:
            return self._initialize_schema(self.engine)
        # Serialize first-time table creation across instances.
        engine = create_engine(self.url, poolclass=NullPool, hide_parameters=True,
            isolation_level='READ COMMITTED', connect_args={
                'charset': 'utf8mb4', 'connect_timeout': 10, 'read_timeout': 1800, 'write_timeout': 60})
        lock_name = 'video_schema_' + hashlib.sha256(engine.url.database.encode('utf-8')).hexdigest()[:40]
        try:
            with engine.connect() as guard:
                self.startup_report('正在检查数据库初始化状态…')
                acquired = guard.execute(text('SELECT GET_LOCK(:name, 10)'), {'name': lock_name}).scalar_one()
                if acquired != 1:
                    raise SchemaInitializationBusy('另一个实例正在初始化数据库。')
                try:
                    self._initialize_schema(engine)
                finally:
                    try:
                        guard.execute(text('SELECT RELEASE_LOCK(:name)'), {'name': lock_name})
                    except SQLAlchemyError:
                        # A disconnected guard releases the named lock itself.
                        pass
        finally:
            engine.dispose()

    def validate_schema(self, engine):
        """Reject incompatible structures before any DDL or application writes.

        Development databases must use the current schema. Initialization never
        repairs old tables, backfills history, or deletes existing application data.
        """
        if not hasattr(engine, 'exec_driver_sql'):
            with engine.connect() as connection:
                return self.validate_schema(connection)
        inspector = inspect(engine)
        tables = {}
        for table in metadata.tables.values():
            tables.setdefault(table.schema, set()).add(table.name)
        existing = {schema: set(inspector.get_table_names(schema=schema)) for schema in tables}
        problems = []
        for schema, expected in tables.items():
            # 主库中的 NeMO Manifest 由外部导入工具维护，应用不创建、升级或清理这张表。
            external = {'nemo_file_urls'} if schema is None else set()
            for name in sorted(existing[schema] - expected - external):
                problems.append(f'{name}：不属于当前结构的表')
        for table in metadata.tables.values():
            if table.name not in existing[table.schema]:
                continue
            columns = {column['name']: column for column in inspector.get_columns(table.name, schema=table.schema)}
            if columns.keys() != set(table.c.keys()):
                problems.append(f'{table.name}：字段集合不匹配')
                continue
            for column in table.c:
                actual = columns[column.name]
                expected = column.type.dialect_impl(engine.dialect)
                actual_type = actual['type'].copy()
                # MySQL reflection attaches the table's charset/collation to
                # text types; compare storage independently of those options.
                for option in ('charset', 'collation'):
                    if hasattr(actual_type, option):
                        setattr(actual_type, option, None)
                if (actual_type.compile(dialect=engine.dialect) != expected.compile(dialect=engine.dialect)
                        or (engine.dialect.name == 'mysql' and
                            getattr(actual['type'], 'collation', None) not in (None, 'utf8mb4_0900_bin'))
                        or bool(actual.get('computed')) != bool(column.computed)
                        or actual['nullable'] != column.nullable):
                    problems.append(f'{table.name}.{column.name}：类型或约束不匹配')
            if inspector.get_pk_constraint(table.name, schema=table.schema)['constrained_columns'] != [c.name for c in table.primary_key]:
                problems.append(f'{table.name}：主键不匹配')
            indexes = {index['name']: index for index in inspector.get_indexes(table.name, schema=table.schema)}
            for index in table.indexes:
                if any(isinstance(expression, DownloadedAt) for expression in index.expressions):
                    if not self._has_download_index(inspector.bind, table.name, index):
                        problems.append(f'{table.name}.{index.name}：索引不匹配')
                    continue
                fulltext = index.dialect_options['mysql']['prefix'] == 'FULLTEXT'
                if fulltext and engine.dialect.name != 'mysql':
                    continue
                actual = indexes.get(index.name)
                prefix = index.dialect_options['mysql']['length'] or {}
                if isinstance(prefix, int):
                    prefix = {c.name: prefix for c in index.columns}
                if (not actual or actual['column_names'] != [c.name for c in index.columns]
                        or bool(actual['unique']) != bool(index.unique)
                        or (engine.dialect.name == 'mysql' and
                            (actual.get('dialect_options', {}).get('mysql_length', {}) != prefix
                             or actual.get('dialect_options', {}).get('mysql_prefix') !=
                                index.dialect_options['mysql']['prefix']
                             or actual.get('dialect_options', {}).get('mysql_with_parser') !=
                                index.dialect_options['mysql']['with_parser']))):
                    problems.append(f'{table.name}.{index.name}：索引不匹配')
            if engine.dialect.name == 'mysql':
                options = inspector.get_table_options(table.name, schema=table.schema)
                if (options.get('mysql_engine', '').lower() != 'innodb'
                        or options.get('mysql_collate') != 'utf8mb4_0900_bin'):
                    problems.append(f'{table.name}：需要 InnoDB 和 utf8mb4_0900_bin 排序规则')
            unique = {tuple(item['column_names']) for item in inspector.get_unique_constraints(table.name, schema=table.schema)}
            unique.update(tuple(item['column_names']) for item in indexes.values() if item['unique'])
            for constraint in table.constraints:
                if isinstance(constraint, CheckConstraint) and constraint.name and constraint.name not in {
                        entry['name'] for entry in inspector.get_check_constraints(table.name, schema=table.schema)}:
                    problems.append(f'{table.name}.{constraint.name}：检查约束不匹配')
                if constraint.__class__.__name__ == 'UniqueConstraint' and tuple(c.name for c in constraint.columns) not in unique:
                    problems.append(f'{table.name}：唯一约束不匹配')
        if problems:
            raise SchemaMismatch('数据库结构与当前代码不一致；开发阶段不执行历史升级。'
                '请备份后使用当前结构重新初始化测试数据库。现有数据未被修改。详情：' + '；'.join(problems[:12]))

    @staticmethod
    def _has_download_index(connection, table, index):
        # SQLAlchemy 的普通索引反射无法完整返回函数索引的列序。
        expected = [(None if isinstance(expression, DownloadedAt) else expression.name, False)
                    for expression in index.expressions]
        if connection.dialect.name == 'mysql':
            rows = connection.execute(text('''
                SELECT COLUMN_NAME, NON_UNIQUE, EXPRESSION, COLLATION, IS_VISIBLE
                FROM information_schema.statistics
                WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:table AND INDEX_NAME=:index
                ORDER BY SEQ_IN_INDEX
            '''), {'table': table, 'index': index.name})
            actual = [(name, not non_unique or direction != 'A' or visible != 'YES'
                       or (name is None and not expression))
                      for name, non_unique, expression, direction, visible in rows]
        else:
            actual = [(name, bool(descending)) for _, _, name, descending, _, key in
                      connection.exec_driver_sql(f'PRAGMA index_xinfo({index.name})') if key]
        return actual == expected

    def _initialize_schema(self, engine):
        self.startup_report('正在检查当前数据库表和索引…')
        # Startup uses NullPool on MySQL; reuse one connection for reflection
        # instead of paying a remote handshake for every table inspection.
        with engine.connect() as connection:
            self.validate_schema(connection)
        metadata.create_all(engine)
        with engine.begin() as db:
            stamp = datetime.now().astimezone().isoformat(timespec='seconds')
            for key, value in BOOTSTRAP_SETTINGS.items():
                self.ensure(db, settings, {'key': key, 'value': stamp if value is None else value})
