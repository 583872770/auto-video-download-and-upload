<script setup lang="ts">
import { computed, ref } from 'vue';
import { api } from '../../api';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import { forget, resume, transfers, importsEndpoint } from './datasets/linkUploads';

interface ImportProgress {
  id: string;
  name: string;
  size: number;
  received: number;
  processed: number;
  lines: number;
  files: number;
  duplicates: number;
  state: string;
  error?: string;
}
const resource = useResource<{ items: ImportProgress[] }>();
const active = ref(true);
function refresh(signal?: AbortSignal) {
  return resource.load(
    (requestSignal) => api.request(importsEndpoint, { signal: requestSignal }),
    signal,
  );
}
usePolling(active, (signal) => refresh(signal), 2500);
const items = computed(() => resource.data.value?.items ?? []);
const activeTransfers = computed(() => [...transfers.values()]);
const error = ref('');
async function control(id: string, action: 'retry' | 'cancel') {
  error.value = '';
  try {
    await api.request(importsEndpoint + '/' + id + (action === 'retry' ? '/retry' : ''), {
      method: action === 'retry' ? 'POST' : 'DELETE',
    });
    if (action === 'cancel') forget(id);
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause);
  }
  await refresh();
}
</script>
<template>
  <section
    v-if="items.length || activeTransfers.length || error || resource.error.value"
    class="card"
    aria-label="链接导入进度"
  >
    <h2>链接导入进度</h2>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="resource.error.value" role="alert">进度读取失败，将自动重试。</p>
    <div v-for="item in activeTransfers" :key="'local-' + item.id" class="fields">
      <strong>{{ item.name }}</strong>
      <span v-if="item.error" role="alert">{{ item.error }}</span>
      <span v-else
        >上传中
        {{ Math.floor((item.received * 100) / item.file.size) }}%，请保持此标签页打开。</span
      >
      <progress :value="item.received" :max="item.file.size" />
      <button v-if="item.error" type="button" @click="resume(item.id)">继续上传</button>
      <button type="button" @click="control(item.id, 'cancel')">取消</button>
    </div>
    <div
      v-for="item in items.filter((item) => !activeTransfers.some((local) => local.id === item.id))"
      :key="item.id"
      class="fields"
    >
      <strong>{{ item.name }}</strong>
      <span v-if="item.state === 'uploading'"
        >浏览器上传 {{ Math.floor((item.received * 100) / item.size) }}%。请保持页面打开。</span
      >

      <span v-else-if="item.state === 'importing'"
        >导入中 {{ Math.floor((item.processed * 100) / item.size) }}%，可关闭浏览器。已检查
        {{ item.lines.toLocaleString() }} 行，已导入 {{ item.files.toLocaleString() }} 条，去重
        {{ item.duplicates.toLocaleString() }} 条。</span
      >
      <span v-else-if="item.state === 'published'"
        >导入完成，共 {{ item.files.toLocaleString() }} 条。请从下载工作台选择实例并启动。</span
      >
      <span v-else-if="item.state === 'failed'" role="alert">{{ item.error || '导入中断' }}</span>
      <span v-else>已取消</span>
      <progress v-if="item.state === 'uploading'" :value="item.received" :max="item.size" />
      <progress v-else-if="item.state === 'importing'" :value="item.processed" :max="item.size" />
      <button v-if="item.state === 'failed'" type="button" @click="control(item.id, 'retry')">
        重试
      </button>
      <button
        v-if="['uploading', 'importing', 'failed'].includes(item.state)"
        type="button"
        @click="control(item.id, 'cancel')"
      >
        取消
      </button>
    </div>
  </section>
</template>
