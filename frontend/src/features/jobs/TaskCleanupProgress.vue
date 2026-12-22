<script setup lang="ts">
import { taskSources } from './contracts';
import { datasetFileTime } from './datasets/model';
import type { CleanupProgress } from './store';

defineProps<{ rows: CleanupProgress[]; stale: boolean }>();

function stage(row: CleanupProgress) {
  if (row.pending) return '实例清理';
  if (row.files_removed < row.total) return '清理文件清单和日志';
  if (row.scans_removed < row.scans_total) return '清理扫描记录';
  return '正在收尾';
}

function counts(removed: number, total: number) {
  const percent = Math.floor((removed * 1000) / total) / 10;
  return (
    removed.toLocaleString('zh-CN') +
    ' / ' +
    total.toLocaleString('zh-CN') +
    ' 条（' +
    percent +
    '%）'
  );
}
</script>

<template>
  <section class="card cleanup" aria-label="后台清理进度">
    <div class="section-heading">
      <h2>后台清理（{{ rows.length }}）</h2>
      <small :class="stale ? 'form-error' : 'muted'">{{
        stale ? '更新失败，显示上次读取的进度' : '每 5 秒自动更新'
      }}</small>
    </div>
    <article v-for="row in rows" :key="row.id">
      <div class="section-heading">
        <strong
          >{{ row.name }}
          <small class="muted"
            >{{ taskSources[row.task_type] }} · {{ row.id.slice(0, 8) }}</small
          ></strong
        >
        <span class="badge">{{ stage(row) }}</span>
      </div>
      <template v-if="row.pending">
        <p>还有 {{ row.pending }} 项实例清理工作，完成后将清理任务记录。</p>
        <p v-if="row.offline.length">等待实例上线（{{ row.offline.join('、') }}）</p>
        <p v-if="row.retry_at">
          部分清理未成功，最早于 {{ datasetFileTime(row.retry_at) }} 自动重试。
        </p>
      </template>
      <template v-else>
        <label v-if="row.total">
          文件清单已清理 {{ counts(row.files_removed, row.total) }}
          <progress :max="row.total" :value="row.files_removed" />
        </label>
        <label v-if="row.scans_total">
          扫描记录已清理 {{ counts(row.scans_removed, row.scans_total) }}
          <progress :max="row.scans_total" :value="row.scans_removed" />
        </label>
      </template>
    </article>
    <small class="muted">任务已从列表移除。离开页面后清理会继续，历史交付回执保留。</small>
  </section>
</template>

<style scoped>
.cleanup {
  margin-bottom: 1rem;
}
article {
  padding: 0.75rem 0;
  overflow-wrap: anywhere;
}
article + article {
  border-top: 1px solid var(--border);
}
label {
  display: grid;
  gap: 0.35rem;
  margin-top: 0.6rem;
}
progress {
  width: 100%;
}
</style>
