<script setup lang="ts">
import ListPagination from '../../../components/ListPagination.vue';
import { isCloudStorage, storageNames } from '../storage/modes';
import { computed, defineAsyncComponent, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api } from '../../../api';
import { bootstrap } from '../../../bootstrap';
import { usePolling } from '../../../composables/polling';
import { useResource } from '../../../composables/resource';
import TaskDetailLayout from '../TaskDetailLayout.vue';
import TaskConfirmation from '../TaskConfirmation.vue';
import { jobEndpoint, type CustomerTask } from '../contracts';
import DatasetJobForm from './DatasetJobForm.vue';
import DatasetFileLogDialog from './DatasetFileLogDialog.vue';
import NemoScanReport from './NemoScanReport.vue';
import { datasetSourceUi } from './sourceFields';
import {
  datasetBytes,
  datasetEndpoint,
  datasetFileNotice,
  datasetFileSize,
  datasetFileTime,
  datasetJobNotice,
  datasetStatus,
  datasetTransferProgress,
  type DatasetFileProgress,
  type DatasetFileStatus,
  type DatasetInstance,
  type DatasetJob,
} from './model';

interface DatasetFile extends DatasetFileStatus, DatasetFileProgress {
  seq: number;
  path: string;
  source_line?: number;
  attempts: number;
  started_at: number | null;
  finished_at: number | null;
  instance_id: string | null;
}
const DatasetSavedFiles = defineAsyncComponent(() => import('./DatasetSavedFiles.vue'));
const route = useRoute();
const props = defineProps<{ initialJob: CustomerTask }>();
const router = useRouter();
const deleting = ref(false);
const boot = bootstrap();
const admin = !boot.role || boot.role === 'admin';
const endpoint = computed(() => datasetEndpoint + '/' + route.params.id);
const detail = useResource<DatasetJob>();
if (props.initialJob.task_type !== 'youtube')
  detail.data.value = props.initialJob;
const instances = useResource<{ items: DatasetInstance[] }>();
const files = useResource<{ items: DatasetFile[]; page: number; total_pages: number; total: number; next_before?: number | null }>();
const linkPages = ref<(number | null)[]>([null]);
const tabs = {
  overview: '任务概览',
  files: '文件清单',
  'file-management': '文件管理',
  ...(props.initialJob.task_type === 'nemo' ? { scan: '目录扫描' } : {}),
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
const filter = ref(
  props.initialJob.task_type === 'links' && props.initialJob.state === 'draft' ? 'queued' : 'failed',
);
const logFile = ref<DatasetFile>();
const retryingFile = ref<number | null>(null);
const retryError = ref('');
const retryMessage = ref('');
const copyingFile = ref<number | null>(null);
const copiedFile = ref<number | null>(null);
const copyError = ref('');
const job = computed(() => detail.data.value);
const active = computed(() => tab.value !== 'settings');
const canRetryFiles = computed(() => bootstrap().role !== 'viewer' && filter.value === 'failed');
// 交付清单生成期间后端拒绝重试，页面同步禁用按钮。
const retryAvailable = computed(() => ['scanning', 'transferring', 'failed'].includes(job.value?.state ?? ''));

function refresh(signal?: AbortSignal) {
  return detail.load(
    (requestSignal) => api.request(jobEndpoint(String(route.params.id)), { signal: requestSignal }),
    signal,
  );
}
function loadFiles(page = files.data.value?.page ?? 1) {
  const params = new URLSearchParams({ state: filter.value, page: String(page) });
  const before = linkPages.value[page - 1];
  if (before) params.set('before', String(before));
  return files.load((signal) => api.request(endpoint.value + '/objects?' + params, { signal }));
}
function changeFilePage(next: boolean) {
  const data = files.data.value;
  if (!data) return;
  if (job.value?.task_type === 'links' && filter.value === 'failed' && next) {
    if (!data.next_before) return;
    linkPages.value[data.page] = data.next_before;
  }
  void loadFiles(data.page + (next ? 1 : -1));
}
async function retryFile(file: DatasetFile) {
  if (!canRetryFiles.value || !retryAvailable.value || retryingFile.value !== null) return;
  // 记住提交时的任务地址，用户切换任务后丢弃旧请求的提示和刷新。
  const target = endpoint.value;
  const showingFiles = () => target === endpoint.value && tab.value === 'files';
  retryingFile.value = file.seq;
  retryError.value = '';
  retryMessage.value = '';
  try {
    await api.request(target + '/control', { method: 'POST', body: { action: 'retry_file', seq: file.seq } });
    if (target !== endpoint.value) return;
    const updatedDetail = refresh();
    if (showingFiles()) {
      retryMessage.value = '文件已加入待领取队列，由运行此任务的下载实例领取。';
      await loadFiles();
    }
    await updatedDetail;
  } catch (failure) {
    if (showingFiles())
      retryError.value = failure instanceof Error ? failure.message : String(failure);
  } finally {
    retryingFile.value = null;
  }
}
function instanceName(id: string) {
  return instances.data.value?.items.find((item) => item.id === id)?.name ?? id;
}
async function writeClipboard(value: string) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      return;
    } catch {
      // 浏览器拒绝现代剪贴板接口时，继续尝试兼容复制。
    }
  }
  // 局域网 HTTP 页面可能没有 Clipboard API，保留浏览器兼容复制路径。
  const input = document.createElement('textarea');
  input.value = value;
  input.readOnly = true;
  input.style.position = 'fixed';
  input.style.opacity = '0';
  document.body.append(input);
  input.select();
  const copied = document.execCommand('copy');
  input.remove();
  if (!copied) throw new Error('浏览器未允许复制，请检查剪贴板权限。');
}
async function copyFileUrl(file: DatasetFile) {
  if (copyingFile.value !== null) return;
  const target = endpoint.value;
  copyingFile.value = file.seq;
  copiedFile.value = null;
  copyError.value = '';
  try {
    const result = await api.request<{ url: string }>(`${target}/objects/${file.seq}/url`);
    if (target !== endpoint.value || tab.value !== 'files') return;
    await writeClipboard(result.url);
    copiedFile.value = file.seq;
  } catch (failure) {
    if (target === endpoint.value && tab.value === 'files')
      copyError.value = failure instanceof Error ? failure.message : String(failure);
  } finally {
    copyingFile.value = null;
  }
}
onMounted(() => {
  void instances.load((signal) => api.request(datasetEndpoint + '/instances', { signal }));
});
watch(
  [endpoint, tab, filter],
  () => {
    logFile.value = undefined;
    retryError.value = '';
    retryMessage.value = '';
    copiedFile.value = null;
    copyError.value = '';
    files.clear();
    linkPages.value = [null];
    if (tab.value === 'files') void loadFiles(1);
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
          <dd>{{ datasetSourceUi[job.task_type].sourceLabel || job.source }}</dd>
          <template v-if="isCloudStorage(job.storage_mode)"
            ><dt>目标位置</dt>
            <dd>
              {{
                [
                  job.region,
                  job.bucket,
                  boot.datasetSources[job.task_type].fixedCloudDirectory || job.prefix,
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
                  boot.datasetSources[job.task_type].localDirectory.replace('{任务ID}', job.id),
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
            {{ datasetBytes(job.completed_bytes) }} /
            {{ job.task_type === 'links' && job.completed < job.total ? '总大小待确认' : datasetBytes(job.total_bytes, job.task_type === 'nemo' && job.completed < job.total) }}
            <template v-if="rate"> · 平均 {{ rate }}</template>
          </dd>
        </dl>
        <progress
          v-if="job.total"
          :value="job.completed"
          :max="job.total"
          aria-label="文件处理进度"
        />
        <p v-if="job.error" :class="job.scan_retry_at ? 'muted' : 'form-error'" :role="job.scan_retry_at ? 'status' : 'alert'">
          {{ datasetJobNotice(job) }}
        </p>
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
              <select v-model="filter">
                <option value="failed">失败</option>
                <option value="running">执行中</option>
                <option value="queued">待领取</option>
                <option value="complete">
                  {{ job.storage_mode === 'test' ? '已验证' : '已交付' }}
                </option>
              </select></label
            >
            <a v-if="admin && job.task_type === 'links' && filter === 'failed' && job.failed"
              :href="endpoint + '/objects/export'">导出失败链接 TXT</a>
            <button :disabled="files.loading.value" @click="loadFiles()">刷新</button>
          </div>
        </div>
        <p v-if="job.task_type === 'links' && job.state === 'draft'" class="muted">
          已导入 {{ job.total.toLocaleString() }} 条链接。请在「下载工作台」选择实例和此任务，点击「启动」。
        </p>
        <p v-if="job.task_type === 'links' && filter === 'queued' && job.state !== 'draft'" class="muted">
          共 {{ files.data.value?.total.toLocaleString() ?? job.total.toLocaleString() }} 条待领取链接。此处只预览活跃队列中的少量记录，下载实例会按需补充队列。
        </p>
        <p v-if="job.task_type === 'links' && filter === 'complete'" class="muted">
          已完成 {{ job.completed.toLocaleString() }} 条。此处最多显示最近完成的 50 条记录，正式交付回执和统计均已保留。
        </p>
        <p v-if="files.error.value" class="form-error" role="alert">{{ files.error.value }}</p>
        <p v-if="retryError" class="form-error" role="alert">{{ retryError }}</p>
        <p v-if="retryMessage" role="status">{{ retryMessage }}</p>
        <p v-if="copyError" class="form-error" role="alert">{{ copyError }}</p>
        <p v-if="canRetryFiles && job.state === 'finalizing'" class="muted">交付清单生成后可重试失败文件。</p>
        <p v-if="files.loading.value" role="status">正在读取文件…</p>
        <div v-else-if="files.data.value?.items.length" class="table-scroll">
          <table>
            <thead>
              <tr>
                <th v-if="job.task_type === 'links'">TXT 行号</th>
                <th>文件路径</th>
                <th>大小</th>
                <th>执行实例</th>
                <th>尝试次数</th>
                <th aria-sort="descending">开始时间</th>
                <th>结束时间</th>
                <th>原因</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="file in files.data.value.items" :key="file.seq">
                <td v-if="job.task_type === 'links'">{{ file.source_line }}</td>
                <td class="file-path">{{ file.path }}</td>
                <td>
                  {{ datasetFileSize(file) }}
                  <div v-if="file.downloaded_bytes != null" class="muted">{{ datasetTransferProgress(file) }}</div>
                </td>
                <td>{{ file.instance_id ? instanceName(file.instance_id) : '未领取' }}</td>
                <td>{{ file.attempts }}</td>
                <td>{{ datasetFileTime(file.started_at) }}</td>
                <td>{{ datasetFileTime(file.finished_at) }}</td>
                <td>{{ datasetFileNotice(file) || '—' }}</td>
                <td>
                  <div class="actions">
                    <button @click="logFile = file">查看日志</button>
                    <button
                      v-if="['links', 'nemo'].includes(job.task_type)"
                      :disabled="copyingFile !== null"
                      @click="copyFileUrl(file)"
                    >
                      {{
                        copyingFile === file.seq
                          ? '正在复制…'
                          : copiedFile === file.seq
                            ? '已复制 URL'
                            : '复制 URL'
                      }}
                    </button>
                    <button
                      v-if="canRetryFiles"
                      :disabled="!retryAvailable || retryingFile !== null || !!files.error.value"
                      @click="retryFile(file)"
                    >
                      {{ retryingFile === file.seq ? '正在提交…' : '重试下载' }}
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else-if="files.data.value && job.task_type === 'links' && filter === 'queued' && files.data.value.total">
          清单已就绪，实例启动后将按需加载待领取记录。
        </p>
        <p v-else-if="files.data.value">当前状态没有文件。</p>
        <ListPagination
          v-if="files.data.value && (job.task_type !== 'links' || ['failed', 'running'].includes(filter))"
          label="文件清单分页"
          :previous="files.data.value.page > 1"
          :next="job.task_type === 'links' && filter === 'failed'
            ? !!files.data.value.next_before : files.data.value.page < files.data.value.total_pages"
          :busy="files.loading.value"
          @change="changeFilePage($event)"
        >
          第 {{ files.data.value.total_pages ? files.data.value.page : 0 }} / {{ files.data.value.total_pages }} 页
          · 共 {{ files.data.value.total.toLocaleString('zh-CN') }} 条
        </ListPagination>
        <DatasetFileLogDialog
          v-if="logFile"
          :key="logFile.seq"
          :job-id="job.id"
          :seq="logFile.seq"
          :path="logFile.path"
          @close="logFile = undefined"
        />
      </section>
      <DatasetSavedFiles v-if="tab === 'file-management' && (job.storage_mode === 'test' || job.storage_mode === 'local')"
        :endpoint="endpoint + '/saved-files'" />
      <section v-else-if="tab === 'file-management'" class="card">
        <h2>文件管理</h2>
        <p>此任务的文件保存在云端，请在对应的对象存储中管理。</p>
      </section>
      <NemoScanReport v-if="tab === 'scan' && job.task_type === 'nemo'" :key="job.id"
        :endpoint="endpoint" :admin="admin" :job="job" @changed="refresh()" />
      <section v-if="tab === 'settings'" class="card">
        <h2>任务信息与保存设置</h2>
        <DatasetJobForm :key="job.id" :source-type="job.task_type" :job="job" @saved="saved" />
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
