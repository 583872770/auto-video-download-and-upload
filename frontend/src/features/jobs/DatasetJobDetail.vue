<script setup lang="ts">
import { isCloudStorage, nemoDeliveryDirectory, storageNames } from './storageChoices';
import { computed, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../../api';
import { bootstrap } from '../../bootstrap';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import TaskDetailLayout from './TaskDetailLayout.vue';
import TaskConfirmation from './TaskConfirmation.vue';
import { jobEndpoint, type CustomerTask } from './contracts';
import DatasetJobForm from './DatasetJobForm.vue';
import NemoJobForm from './NemoJobForm.vue';
import {
  datasetBytes,
  datasetEndpoint,
  datasetStatus,
  type DatasetInstance,
  type DatasetJob,
} from './datasets';

interface DatasetFile {
  seq: number;
  path: string;
  size: number;
  attempts: number;
  instance_id: string | null;
  error: string | null;
}
const route = useRoute();
const props = defineProps<{ initialJob: CustomerTask }>();
const router = useRouter();
const deleting = ref(false);
const admin = !bootstrap().role || bootstrap().role === 'admin';
const endpoint = computed(() => datasetEndpoint + '/' + route.params.id);
const detail = useResource<DatasetJob>();
if (props.initialJob.task_type === 'huggingface' || props.initialJob.task_type === 'nemo')
  detail.data.value = props.initialJob;
const instances = useResource<{ items: DatasetInstance[] }>();
const files = useResource<{ items: DatasetFile[]; next_cursor: number | null }>();
const tabs = {
  overview: '任务概览',
  files: '文件清单',
  ...(admin ? { settings: '任务设置' } : {}),
};
const tab = computed(() =>
  typeof route.query.tab === 'string' && Object.hasOwn(tabs, route.query.tab)
    ? route.query.tab
    : 'overview',
);
function switchTab(value: string) {
  if (Object.hasOwn(tabs, value)) return router.replace({ query: { ...route.query, tab: value } });
}
const filter = ref('failed');
const job = computed(() => detail.data.value);
const active = computed(() => tab.value !== 'settings');

function refresh(signal?: AbortSignal) {
  return detail.load(
    (requestSignal) => api.request(jobEndpoint(String(route.params.id)), { signal: requestSignal }),
    signal,
  );
}
function loadFiles(after?: number | null) {
  const params = new URLSearchParams({ state: filter.value });
  if (after != null) params.set('after', String(after));
  return files.load((signal) => api.request(endpoint.value + '/objects?' + params, { signal }));
}
function instanceName(id: string) {
  return instances.data.value?.items.find((item) => item.id === id)?.name ?? id;
}
onMounted(() => {
  void instances.load((signal) => api.request(datasetEndpoint + '/instances', { signal }));
});
watch(
  [endpoint, tab],
  () => {
    if (tab.value === 'files') void loadFiles();
  },
  { immediate: true },
);
let initialPoll = true;
usePolling(
  active,
  async (signal) => {
    if (initialPoll) {
      initialPoll = false;
      return true;
    }
    return refresh(signal);
  },
  5000,
);
async function saved() {
  await refresh();
  await switchTab('overview');
}
const rate = computed(() => {
  const item = job.value;
  if (
    !item?.transfer_started_at ||
    !item.finished_at ||
    item.finished_at <= item.transfer_started_at
  )
    return '';
  return (
    (
      (item.completed_bytes * 8) /
      (item.finished_at - item.transfer_started_at) /
      1e6
    ).toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + ' Mbps'
  );
});
</script>

<template>
  <TaskDetailLayout
    :source="job?.task_type || 'huggingface'"
    :task="job"
    :status="job && datasetStatus(job)"
    :error="detail.error.value"
    :tab="tab"
    :tabs="tabs"
    @reload="refresh()"
    @tab="switchTab"
  >
    <template v-if="job">
      <section v-if="tab === 'overview'" class="card">
        <h2>处理结果</h2>
        <p>{{ datasetStatus(job) }} · {{ storageNames[job.storage_mode] }}</p>
        <dl>
          <dt>数据来源</dt>
          <dd>{{ job.task_type === 'nemo' ? 'data.nemoarchive.org（优先）' : job.source }}</dd>
          <template v-if="isCloudStorage(job.storage_mode)"
            ><dt>目标位置</dt>
            <dd>
              {{
                [
                  job.region,
                  job.bucket,
                  job.task_type === 'nemo' ? nemoDeliveryDirectory : job.prefix,
                ]
                  .filter(Boolean)
                  .join(' / ')
              }}
            </dd></template
          >
          <template v-else-if="job.storage_mode === 'local'">
            <dt>本地目录</dt>
            <dd>
              {{
                [
                  job.storage.path.replace(/[\\/]+$/, ''),
                  job.storage.dir,
                  job.task_type === 'nemo' ? nemoDeliveryDirectory : 'huggingface/' + job.id,
                ]
                  .filter(Boolean)
                  .join('/')
              }}
            </dd>
          </template>
          <dt>文件进度</dt>
          <dd>
            {{ job.completed.toLocaleString() }} / {{ job.total.toLocaleString() }} 个已处理 ·
            {{ job.busy }} 个处理中 · {{ job.failed }} 个失败
          </dd>
          <dt>{{ job.storage_mode === 'test' ? '已验证' : '已交付' }}</dt>
          <dd>
            {{ datasetBytes(job.completed_bytes) }} / {{ datasetBytes(job.total_bytes)
            }}<template v-if="rate"> · 平均 {{ rate }}</template>
          </dd>
        </dl>
        <progress
          v-if="job.total"
          :value="job.completed"
          :max="job.total"
          aria-label="文件处理进度"
        />
        <p v-if="job.error" class="form-error" role="alert">{{ job.error }}</p>
        <p v-if="job.unmapped_count" class="form-error" role="status">
          Portal 有 {{ job.unmapped_count.toLocaleString('zh-CN') }} 条记录缺少可映射到方案二的路径，未列入交付。
        </p>
      </section>
      <section v-if="tab === 'files'" class="card">
        <div class="section-heading">
          <h2>文件清单</h2>
          <div class="toolbar">
            <label
              >文件状态
              <select v-model="filter" @change="loadFiles()">
                <option value="failed">失败</option>
                <option value="running">执行中</option>
                <option value="queued">待领取</option>
                <option value="complete">
                  {{ job.storage_mode === 'test' ? '已验证' : '已交付' }}
                </option>
              </select></label
            >
            <button :disabled="files.loading.value" @click="loadFiles()">刷新</button>
            <button
              :disabled="files.data.value?.next_cursor == null || files.loading.value"
              @click="loadFiles(files.data.value?.next_cursor)"
            >
              下一页
            </button>
          </div>
        </div>
        <p v-if="files.error.value" class="form-error" role="alert">{{ files.error.value }}</p>
        <p v-if="files.loading.value" role="status">正在读取文件…</p>
        <div v-else-if="files.data.value?.items.length" class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>文件路径</th>
                <th>大小</th>
                <th>执行实例</th>
                <th>尝试次数</th>
                <th>原因</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="file in files.data.value.items" :key="file.seq">
                <td class="file-path">{{ file.path }}</td>
                <td>{{ datasetBytes(file.size) }}</td>
                <td>{{ file.instance_id ? instanceName(file.instance_id) : '未领取' }}</td>
                <td>{{ file.attempts }}</td>
                <td>{{ file.error || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else-if="files.data.value">当前状态没有文件。</p>
      </section>
      <section v-if="tab === 'settings'" class="card">
        <h2>任务信息与保存设置</h2>
        <DatasetJobForm v-if="job.task_type === 'huggingface'" :job="job" @saved="saved" />
        <NemoJobForm v-else :job="job" @saved="saved" />
        <button class="danger" @click="deleting = true">删除任务</button>
      </section>
      <TaskConfirmation
        v-if="deleting"
        :job="job"
        action="delete"
        @close="deleting = false"
        @completed="router.push({ name: 'jobs' })"
      />
    </template>
  </TaskDetailLayout>
</template>

<style scoped>
dl {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 0.5rem 0.9rem;
}
dt {
  font-weight: 600;
}
dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.file-path {
  overflow-wrap: anywhere;
}
</style>
