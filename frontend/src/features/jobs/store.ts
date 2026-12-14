import { ref } from 'vue';
import { defineStore } from 'pinia';
import type { DatasetSource } from './datasets/model';

export interface CleanupProgress {
  id: string;
  name: string;
  task_type: DatasetSource;
  pending: number;
  offline: string[];
  retry_at: number | null;
  total: number;
  files_removed: number;
  scans_total: number;
  scans_removed: number;
}

// Returning from a task detail must keep the customer's search and archived view.
export const useJobList = defineStore('job-list', () => {
  const query = ref(''),
    lifecycle = ref('active');
  const cursor = ref<string | null>(null),
    history = ref<Array<string | null>>([]);
  const pendingDeletes = ref<Record<string, string>>({});
  const cleanupNotice = ref('');
  let awaitingProgress = false;

  function deleted(id: string, name: string, pending: boolean) {
    if (pending) pendingDeletes.value[id] = name;
    awaitingProgress = pending;
    cleanupNotice.value = pending
      ? '已提交删除「' + name + '」，正在读取清理进度。'
      : '「' + name + '」已删除。';
  }

  // 列表和详情使用同一份删除回执。只有成功读到完整清理列表，才能确认后台已经收尾。
  function updateCleanup(rows: CleanupProgress[]) {
    const next = Object.fromEntries(rows.map((row) => [row.id, row.name]));
    const done = Object.entries(pendingDeletes.value).filter(([id]) => !(id in next));
    if (done.length) {
      cleanupNotice.value =
        done.length === 1
          ? '「' + done[0]![1] + '」后台清理完成。'
          : done.length + ' 个任务后台清理完成。';
    } else if (awaitingProgress) {
      cleanupNotice.value = '';
    }
    awaitingProgress = false;
    pendingDeletes.value = next;
  }
  return { query, lifecycle, cursor, history, cleanupNotice, deleted, updateCleanup };
});
