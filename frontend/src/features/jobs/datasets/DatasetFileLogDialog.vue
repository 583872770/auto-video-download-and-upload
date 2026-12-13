<script setup lang="ts">
import { computed } from 'vue';
import { api } from '../../../api';
import WorkspaceDialog from '../../../components/WorkspaceDialog.vue';
import { usePolling } from '../../../composables/polling';
import { useResource } from '../../../composables/resource';
import ExecutionSummary from '../../logs/ExecutionSummary.vue';
import DatasetFileLog from './DatasetFileLog.vue';
import { datasetEndpoint, type DatasetFileLogEntry } from './model';

const props = defineProps<{ jobId: string; seq: number; path: string }>();
defineEmits<{ close: [] }>();
const activity = useResource<{
  started_at: number | null;
  finished_at: number | null;
  instance_id: string | null;
  state: string;
  error: string | null;
  logs: DatasetFileLogEntry[];
  live: boolean;
}>();
const result = activity.data;
const states: Record<string, string> = { queued: '待领取', running: '处理中', failed: '失败', complete: '已完成' };
const following = computed(() => !result.value || result.value.live);

function load(signal?: AbortSignal) {
  const endpoint = `${datasetEndpoint}/${props.jobId}/objects/${props.seq}/log`;
  return activity.load((signal) => api.request(endpoint, { signal, timeoutMs: 5000 }), signal);
}

// 展开后跟随文件的实时执行，结算记录出现后停止轮询。
usePolling(following, load, 3000);
</script>

<template>
  <WorkspaceDialog open title="执行详情" @close="$emit('close')">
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
        :status="states[result.state] || result.state"
        :started-at="result.started_at"
        :finished-at="result.finished_at"
      />
      <p v-if="result.error" class="form-error">{{ result.error }}</p>
      <DatasetFileLog :entries="result.logs" :live="result.live" expanded />
    </template>
    <p v-else-if="activity.loading.value" role="status">正在读取日志…</p>
  </WorkspaceDialog>
</template>
