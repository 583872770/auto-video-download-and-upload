import { beforeEach, expect, it } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { useJobList, type CleanupProgress } from './store';

const row: CleanupProgress = {
  id: 'one',
  name: '清单一',
  task_type: 'nemo',
  total: 8,
  files_removed: 8,
  scans_total: 3,
  scans_removed: 2,
  pending: 0,
  offline: [],
  retry_at: null,
};
beforeEach(() => {
  setActivePinia(createPinia());
});

it('文件清空后仍等待扫描记录和任务资料清理完成', () => {
  const store = useJobList();
  store.deleted(row.id, row.name, true);
  expect(store.cleanupNotice).toContain('已提交');
  store.updateCleanup([row]);
  expect(store.cleanupNotice).toBe('');
  store.updateCleanup([{ ...row, scans_removed: 3 }]);
  expect(store.cleanupNotice).toBe('');
  store.updateCleanup([]);
  expect(store.cleanupNotice).toContain('「清单一」后台清理完成');
});

it('删除后首次轮询前已清理结束，也能收到完成提示', () => {
  const store = useJobList();
  store.deleted(row.id, row.name, true);
  store.updateCleanup([]);
  expect(store.cleanupNotice).toContain('后台清理完成');
});

it('多个任务独立完成，直接删除的空任务无需等待', () => {
  const store = useJobList();
  store.updateCleanup([row, { ...row, id: 'two', name: '清单二' }]);
  store.updateCleanup([row]);
  expect(store.cleanupNotice).toContain('「清单二」后台清理完成');
  store.deleted('three', '清单三', false);
  store.updateCleanup([row]);
  expect(store.cleanupNotice).toContain('「清单三」已删除');
});
