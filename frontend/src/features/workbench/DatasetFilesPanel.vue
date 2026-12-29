<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { api } from '../../api';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import { useInstances } from '../../stores/instances';
import DatasetFileLog from '../jobs/datasets/DatasetFileLog.vue';
import DatasetFileLogDialog from '../jobs/datasets/DatasetFileLogDialog.vue';
import {
  datasetBytes,
  datasetFileSize,
  datasetFileTime,
  datasetTransferProgress,
  type DatasetFileLogEntry,
  type DatasetFileProgress,
  type DatasetSelection,
} from '../jobs/datasets/model';

const props = defineProps<{ job: DatasetSelection; online: boolean }>();
const instances = useInstances();
const labels = {
  claimed: '已领取',
  preparing: '准备中',
  downloading: '下载中',
  testing: '下载核验中',
  streaming: '下载并写入',
  saving: '保存中',
  settling: '登记结果中',
  disk_wait: '等待磁盘空间',
  stopping: '停止中',
};
interface ActiveFile extends DatasetFileProgress {
  seq: number;
  path: string;
  attempts: number;
  state: keyof typeof labels;
  download_bps: number | null;
  started_at: number | null;
  logs: DatasetFileLogEntry[];
}
const activity = useResource<{ job_id: string; files: ActiveFile[] }>();
const observing = computed(
  () =>
    props.online &&
    props.job.selected_here &&
    (props.job.in_flight ||
      (!props.job.paused && ['scanning', 'transferring', 'finalizing'].includes(props.job.state))),
);
const files = computed(() => activity.data.value?.files ?? []);
const selected = ref<ActiveFile>();

// 暂停时继续观察已领取的文件，直到收尾结束。切换任务或实例时组件会重新挂载。
watch(observing, (enabled) => {
  if (!enabled) activity.clear();
});

function load(signal: AbortSignal) {
  const scope = instances.scope();
  const params = new URLSearchParams({ job_id: props.job.id });
  return activity.load(
    (signal) =>
      api.request('/api/workbench/dataset-files?' + params, { scope, signal, timeoutMs: 5000 }),
    signal,
  );
}

const { refresh } = usePolling(observing, load, 3000);
</script>

<template>
  <section class="card dataset-files" aria-label="处理中的文件">
    <h2>
      处理中的文件<template v-if="activity.data.value && !activity.error.value"
        >（{{ files.length }}）</template
      >
    </h2>
    <p v-if="activity.error.value" class="form-error" role="alert">
      文件状态读取失败：{{ activity.error.value }} <button @click="refresh()">重试</button>
    </p>
    <ul v-else-if="files.length" class="file-list">
      <li v-for="file in files" :key="file.seq + ':' + file.attempts" class="file-row">
        <h3>{{ file.path }}</h3>
        <dl>
          <div>
            <dt>处理状态</dt>
            <dd>{{ labels[file.state] }}</dd>
          </div>
          <div>
            <dt>下载速度</dt>
            <dd>
              {{ file.download_bps === null ? '待上报' : datasetBytes(file.download_bps) + '/s' }}
            </dd>
          </div>
          <div>
            <dt>文件大小</dt>
            <dd>{{ datasetFileSize(file) }}</dd>
          </div>
          <div>
            <dt>下载进度</dt>
            <dd>{{ datasetTransferProgress(file) }}</dd>
          </div>
          <div>
            <dt>开始时间</dt>
            <dd>{{ datasetFileTime(file.started_at) }}</dd>
          </div>
        </dl>
        <DatasetFileLog :entries="file.logs" live />
        <button type="button" @click="selected = file">查看执行详情</button>
      </li>
    </ul>
    <p v-else class="muted">
      {{
        !online
          ? '当前实例离线。'
          : observing && !activity.data.value
            ? '正在读取文件状态…'
            : '当前实例没有正在处理的文件。'
      }}
    </p>
    <DatasetFileLogDialog
      v-if="selected"
      :key="selected.seq"
      :job-id="job.id"
      :seq="selected.seq"
      :path="selected.path"
      @close="selected = undefined"
    />
  </section>
</template>

<style scoped>
.file-list {
  list-style: none;
  padding: 0;
  margin: 0;
}
.file-row {
  padding: 0.9rem 0;
}
.file-row + .file-row {
  border-top: 1px solid var(--border, #dbe3ed);
}
.file-row h3 {
  margin: 0;
  font-size: 0.95rem;
  overflow-wrap: anywhere;
}
.file-row dl {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.5rem;
  margin: 0.5rem 0;
}
.file-row dl div {
  display: flex;
  gap: 0.5rem;
}
.file-row dt {
  color: var(--muted);
}
.file-row dd {
  margin: 0;
  font-variant-numeric: tabular-nums;
}
</style>
