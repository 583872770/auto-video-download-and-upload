import type { ConfigKey } from '../../generated/config';
import type { DatasetSource } from '../jobs/datasets/model';

export type Section = 'youtube' | DatasetSource | 'maintenance';
export interface Field {
  key: ConfigKey;
  label: string;
  section: Section;
  help?: string;
  placeholder?: string;
  options?: Array<[string | boolean, string]>;
  password?: boolean;
}
const field = (key: ConfigKey, label: string, section: Section, help?: string): Field => ({
  key,
  label,
  section,
  help,
});
export const groups = {
  retry: [
    field(
      'download_attempts',
      '单个视频最多尝试',
      'youtube',
      '临时网络错误退避重试，账号失效与视频不存在直接报告。',
    ),
  ],
  performance: [
    field(
      'download_task_limit',
      '下载进程上限',
      'youtube',
      '0 表示按账号容量自动确定；实际还受内存容量预估与数据库连接容量限制。',
    ),
    field(
      'download_auto_reduce',
      '自动降低下载进程上限',
      'youtube',
      '开启后，CPU、可用内存或 I/O 压力升高会自动缩容，恢复后逐步增加。关闭后恢复常规上限；账号、数据库连接和磁盘空间限制仍生效。保存后通常 5 秒内生效，无需重启。',
    ),
    field(
      'fragment_concurrency',
      '单文件分片并发上限',
      'youtube',
      '只对支持分片的媒体生效，不随任务数量平均分配。资源保护会计入分片缓冲内存。',
    ),
    field(
      'postprocess_limit',
      '本地处理并发',
      'youtube',
      '转换、校验和文件交付使用独立队列，网络下载完成后即释放账号。',
    ),
  ],
  disk: [
    field(
      'disk_min_free_gb',
      '可用低于多少时保护（GiB）',
      'maintenance',
      '磁盘实际可用低于此值时限制新下载。不是磁盘使用率百分比。',
    ),
    field(
      'disk_resume_free_gb',
      '可用恢复到多少时继续（GiB）',
      'maintenance',
      '触发保护后，实际可用空间需恢复到此值；人工暂停仍需手动开启。',
    ),
    field(
      'disk_budget_gb',
      '全部临时文件总额度（GiB）',
      'maintenance',
      '所有分类合计的实际上盘文件加另行预留不能超过此值。额度用满时，即使磁盘有空闲也可能等待。',
    ),
    field('disk_upload_limit_mb', '单次清单上传上限（MiB）', 'maintenance'),
  ],
  budgets: [
    field(
      'disk_test_budget_gb',
      '测试下载临时额度（GiB）',
      'maintenance',
      '所有视频的测试文件及预留共用此额度，同时受全部临时文件总额度限制。',
    ),
    field(
      'disk_sample_budget_mb',
      '全部测试样本容量上限（MiB）',
      'maintenance',
      '当前实例的所有任务共用；包含在测试临时额度内，不另占一份预留。0 表示不保留新样本。',
    ),
    field('disk_browser_budget_mb', '浏览器缓存额度（MiB）', 'maintenance'),
    field('disk_import_budget_mb', '导入及上传临时额度（MiB）', 'maintenance'),
    field('disk_cache_budget_mb', '诊断及其他缓存额度（MiB）', 'maintenance'),
    field(
      'min_free_gb',
      '下载器最低可用空间（GiB）',
      'maintenance',
      '额外空间门槛，与实例暂停水位同时生效。',
    ),
  ],
  logs: [
    field('workbench_log_lines', '工作台日志滚动行数', 'maintenance'),
    field('disk_success_log_hours', '成功任务日志保留（小时）', 'maintenance'),
    field('disk_failure_log_days', '失败任务日志保留（天）', 'maintenance'),
    field(
      'disk_log_budget_mb',
      '全部日志容量上限（MiB）',
      'maintenance',
      '超过后按保留策略清理旧技术日志，任务记录与统计继续保留。',
    ),
    field('max_log_mb', '单条日志上限（MB）', 'maintenance'),
    field(
      'log_retention_days',
      '历史日志保留天数',
      'maintenance',
      '0 表示使用分类保留期限；容量预算始终生效。',
    ),
  ],
} satisfies Record<string, Field[]>;
export const nemoDownloadEnabled = field(
  'nemo_download_enabled',
  '下载文件',
  'nemo',
  '开启后边扫描边下载。关闭后仅扫描目录，保留文件清单，在途文件继续处理。',
);
export const nemoRequestIntervalMin = field(
  'nemo_request_interval_min_ms',
  '源站请求间隔下限（毫秒）',
  'nemo',
  '下限和上限都填 0 时，请求直接发出。',
);
export const nemoRequestIntervalMax = field(
  'nemo_request_interval_max_ms',
  '源站请求间隔上限（毫秒）',
  'nemo',
  '上限至少等于下限。',
);
export const nemoRequestIntervalEnabled = field(
  'nemo_request_interval_enabled',
  '请求前随机等待',
  'nemo',
  '开启后，每次发出请求前从区间抽取等待时间。同一域名的目录扫描和文件下载共用请求节奏。',
);
export const nemoRetryAfterEnabled = field(
  'nemo_retry_after_enabled',
  '429 按源站返回时间等待',
  'nemo',
  '开启时按 Retry-After 冷却。关闭或源站未提供有效等待时间时，新一轮冷却使用 45 秒。',
);
export const allFields = [
  ...Object.values(groups).flat(),
  nemoDownloadEnabled,
  nemoRequestIntervalEnabled,
  nemoRequestIntervalMin,
  nemoRequestIntervalMax,
  nemoRetryAfterEnabled,
];
