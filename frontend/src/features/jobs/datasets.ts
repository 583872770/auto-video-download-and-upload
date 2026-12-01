import type { TaskStorage } from '../../generated/config';

export const datasetEndpoint = '/api/jobs/datasets';

export interface DatasetInstance {
  id: string;
  name: string;
  online: boolean;
}

export interface DatasetJob {
  id: string;
  task_type: 'huggingface';
  customer: string;
  name: string;
  source: string;
  region: string;
  bucket: string;
  prefix: string;
  state: string;
  error: string | null;
  total: number;
  total_bytes: number;
  completed: number;
  completed_bytes: number;
  busy: number;
  failed: number;
  paused: number;
  parallel: number;
  storage_mode: 'local' | 'oss' | 'tos' | 'test';
  storage: TaskStorage;
  transfer_started_at: number | null;
  finished_at: number | null;
  instances: string[];
}

export function datasetStatus(job: DatasetJob) {
  if (job.paused && ['scanning', 'transferring'].includes(job.state)) {
    return job.busy ? '暂停领取 · 文件仍在处理' : '已暂停领取';
  }
  return (
    {
      draft: '待启动',
      scanning: '生成文件清单',
      scan_failed: '清单生成失败',
      transferring: job.storage_mode === 'test' ? '测试处理中' : '传输中',
      complete: job.storage_mode === 'test' ? '测试完成' : '交付完成',
      failed: '部分文件失败',
    }[job.state] || job.state
  );
}

export function datasetBytes(bytes: number | null) {
  if (bytes === null) return '未知';
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let unit = 0;
  while (bytes >= 1000 && unit < units.length - 1) {
    bytes /= 1000;
    unit++;
  }
  return bytes.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + ' ' + units[unit];
}
