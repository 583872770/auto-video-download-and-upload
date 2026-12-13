<script setup lang="ts">
import { computed } from 'vue';
import { api } from '../../api';
import WorkspaceDialog from '../../components/WorkspaceDialog.vue';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import DatasetFileLog from './DatasetFileLog.vue';
import { datasetEndpoint, datasetFileTime, type DatasetFileLogEntry } from './datasets';

const props = defineProps<{ jobId: string; seq: number; path: string }>();
defineEmits<{ close: [] }>();
const activity = useResource<{
  started_at: number | null;
  finished_at: number | null;
  logs: DatasetFileLogEntry[];
  live: boolean;
}>();
const result = activity.data;
const following = computed(() => !result.value || result.value.live);

function load(signal?: AbortSignal) {
  const endpoint = `${datasetEndpoint}/${props.jobId}/objects/${props.seq}/log`;
  return activity.load((signal) => api.request(endpoint, { signal, timeoutMs: 5000 }), signal);
}

// 展开后跟随文件的实时执行，结算记录出现后停止轮询。
usePolling(following, load, 3000);
</script>

<template>
  <WorkspaceDialog open title="文件处理日志" @close="$emit('close')">
    <p class="file-name">{{ path }}</p>
    <p v-if="activity.error.value" class="form-error" role="alert">
      {{ activity.error.value }} <button @click="load()">重新读取</button>
    </p>
    <template v-if="result">
      <dl>
        <dt>开始时间</dt>
        <dd>{{ datasetFileTime(result.started_at) }}</dd>
        <dt>结束时间</dt>
        <dd>{{ datasetFileTime(result.finished_at) }}</dd>
      </dl>
      <DatasetFileLog :entries="result.logs" :live="result.live" expanded />
    </template>
    <p v-else-if="activity.loading.value" role="status">正在读取日志…</p>
  </WorkspaceDialog>
</template>

<style scoped>
.file-name {
  overflow-wrap: anywhere;
}
dl {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 0.5rem 0.9rem;
}
dd {
  margin: 0;
}
</style>
