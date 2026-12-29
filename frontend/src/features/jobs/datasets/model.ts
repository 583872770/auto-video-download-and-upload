import type { TaskStorage } from '../../../generated/config';
import type { StorageMode } from '../storage/modes';
import type { taskSources } from '../contracts';
import { bootstrap } from '../../../bootstrap';

export type DatasetSource = Exclude<keyof typeof taskSources, 'youtube'>;

export const datasetEndpoint = '/api/jobs/datasets';

export interface DatasetFileLogEntry {
  time: number;
  message: string;
  level?: 'info' | 'error';
  details?: string;
}

const fileClock = new Intl.DateTimeFormat('zh-CN', {
  dateStyle: 'short',
  timeStyle: 'medium',
  hourCycle: 'h23',
});

export function datasetFileTime(value: number | null) {
  return value == null ? '—' : fileClock.format(value * 1000);
}

export interface DatasetFileStatus {
  state: string;
  error: string | null;
  retry_at: number | null;
}

export function datasetFileStatus(file: DatasetFileStatus) {
  if (file.state === 'queued' && file.retry_at) return '待自动重试';
  return ({ queued: '待领取', running: '处理中', failed: '失败', complete: '已完成' })[file.state] || file.state;
}

export function datasetFileNotice(file: DatasetFileStatus) {
  if (file.state === 'queued' && file.retry_at) {
    return `${file.error} 最早可于 ${datasetFileTime(file.retry_at)} 重新领取。`;
  }
  return file.error;
}

export interface DatasetInstance {
  id: string;
  name: string;
  online: boolean;
}

export interface DatasetJob {
  id: string;
  task_type: DatasetSource;
  customer: string;
  name: string;
  source: string;
  region: string;
  bucket: string;
  prefix: string;
  state: string;
  error: string | null;
  scan_retry_at?: number | null;
  unmapped_count?: number;
  total: number;
  total_bytes: number;
  completed: number;
  completed_bytes: number;
  busy: number;
  failed: number;
  paused: number;
  storage_mode: StorageMode;
  storage: TaskStorage;
  transfer_started_at: number | null;
  finished_at: number | null;
}

export interface DatasetSelection extends DatasetJob {
  selected_here: boolean;
  in_flight: boolean;
  stopping: boolean;
  scan_only?: boolean;
}

export function datasetInstanceStatus(job: DatasetSelection) {
  if (job.stopping) return '清理临时文件中';
  if (['scanning', 'transferring', 'finalizing'].includes(job.state)) {
    if (!job.selected_here) return '未加入';
    if (job.paused) return job.in_flight ? '暂停领取 · 正在收尾' : '已暂停领取';
    if (job.scan_only && job.state !== 'scanning')
      return job.in_flight ? '目录扫描完成 · 在途文件收尾' : '目录扫描完成 · 下载已关闭';
    if (job.scan_only && !job.scan_retry_at) return '仅扫描目录';
  }
  return datasetStatus(job);
}

export function datasetStatus(job: DatasetJob) {
  if (job.paused && ['scanning', 'transferring', 'finalizing'].includes(job.state)) {
    return job.busy ? '暂停领取 · 文件仍在处理' : '已暂停领取';
  }
  return (
    {
      draft: '待启动',
      scanning: job.scan_retry_at
        ? '清单等待自动重试'
        : job.total > 0 && bootstrap().datasetSources[job.task_type].concurrentScan
          ? '扫描目录并处理已发现文件'
          : '生成文件清单',
      scan_failed: '清单生成失败',
      transferring: job.storage_mode === 'test' ? '测试处理中' : '传输中',
      finalizing: job.error ? '交付清单待重试' : '生成交付清单',
      complete: job.unmapped_count ? '部分源文件无交付路径' : job.storage_mode === 'test' ? '测试完成' : '交付完成',
      failed: '部分文件失败',
    }[job.state] || job.state
  );
}

export function datasetJobNotice(job: DatasetJob) {
  if (job.state !== 'scanning' || !job.scan_retry_at || !job.error || job.paused) return job.error;
  return `${job.error} 系统最早可于 ${datasetFileTime(job.scan_retry_at)} 继续扫描。`;
}

export function datasetBytes(bytes: number | null, estimated = false) {
  if (bytes === null || (estimated && bytes === 0)) return '未知';
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let unit = 0;
  while (bytes >= 1000 && unit < units.length - 1) {
    bytes /= 1000;
    unit++;
  }
  return (estimated ? '约 ' : '') + bytes.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + ' ' + units[unit];
}

export interface DatasetFileProgress {
  size: number;
  size_estimated?: boolean;
  downloaded_bytes?: number | null;
}

export function datasetFileSize(file: DatasetFileProgress) {
  return file.size_estimated && file.size === 0 ? '总大小未知' : datasetBytes(file.size, file.size_estimated);
}

export function datasetTransferProgress(file: DatasetFileProgress) {
  return file.downloaded_bytes == null
    ? '待上报'
    : `已下载 ${datasetBytes(file.downloaded_bytes)} / ${datasetFileSize(file)}`;
}
