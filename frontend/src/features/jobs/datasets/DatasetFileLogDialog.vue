<script setup lang="ts">
import { computed } from 'vue';
import { api } from '../../../api';
import WorkspaceDialog from '../../../components/WorkspaceDialog.vue';
import { usePolling } from '../../../composables/polling';
import { useResource } from '../../../composables/resource';
import ExecutionSummary from '../../logs/ExecutionSummary.vue';
import DatasetFileLog from './DatasetFileLog.vue';
import { datasetEndpoint, datasetFileNotice, datasetFileSize, datasetFileStatus, datasetTransferProgress,
  type DatasetFileLogEntry, type DatasetFileProgress, type DatasetFileStatus } from './model';

const props = defineProps<{ jobId: string; seq: number; path: string }>();
defineEmits<{ close: [] }>();
const activity = useResource<DatasetFileStatus & DatasetFileProgress & {
  started_at: number | null;
  finished_at: number | null;
  instance_id: string | null;
  logs: DatasetFileLogEntry[];
  live: boolean;
}>();
const result = activity.data;
const following = computed(() => !result.value || result.value.live ||
  (result.value.state === 'queued' && !!result.value.error));

function load(signal?: AbortSignal) {
  const endpoint = `${datasetEndpoint}/${props.jobId}/objects/${props.seq}/log`;
  return activity.load((signal) => api.request(endpoint, { signal, timeoutMs: 5000 }), signal);
}

// 跟随当前执行和待自动重试的文件，终态后停止轮询。
usePolling(following, load, 3000);
</script>

<template>
  <WorkspaceDialog open title="文件执行日志" @close="$emit('close')">
    <div class="actions">
      <button :disabled="activity.loading.value" @click="load()">
        {{ activity.loading.value ? '正在读取…' : '刷新日志' }}
      </button>
    </div>
    <p v-if="activity.error.value" class="form-error" role="alert">
      {{ activity.error.value }}
    </p>
    <template v-if="result">
      <ExecutionSummary
        :name="path"
        :instance="result.instance_id"
        :status="datasetFileStatus(result)"
        :started-at="result.started_at"
        :finished-at="result.finished_at"
      />
      <p>文件大小：{{ datasetFileSize(result) }}</p>
      <p v-if="result.live">下载进度：{{ datasetTransferProgress(result) }}</p>
      <p v-if="result.error" :class="result.retry_at ? 'muted' : 'form-error'" :role="result.retry_at ? 'status' : 'alert'">
        {{ datasetFileNotice(result) }}
      </p>
      <p v-if="result.logs.length" class="muted">请求详情会隐藏签名、凭据和未公开的参数值。</p>
      <DatasetFileLog :entries="result.logs" :live="result.live" expanded />
    </template>
    <p v-else-if="activity.loading.value" role="status">正在读取日志…</p>
  </WorkspaceDialog>
</template>
