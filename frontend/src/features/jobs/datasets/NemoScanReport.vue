<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { api } from '../../../api';
import ListPagination from '../../../components/ListPagination.vue';
import { usePolling } from '../../../composables/polling';
import { useResource } from '../../../composables/resource';
import { datasetFileTime, type DatasetJob } from './model';

const kinds = { initial: '首次扫描', resume: '历史任务续扫', review: '全量复核' };
const views = {
  success: '扫描成功',
  queued: '待扫描',
  running: '扫描中',
  retry: '等待重试',
  failed: '扫描失败',
  added: '新增文件',
  missing: '本轮未找到',
};
interface ScanReport {
  state: string;
  summary: {
    kind: keyof typeof kinds;
    started_at: number;
    finished_at: number | null;
    directories: number;
    succeeded: number;
    queued: number;
    running: number;
    retry: number;
    failed: number;
    added: number;
    matched: number;
    baseline: number;
    missing: number | null;
    review_requested: number;
  } | null;
  items: {
    seq: number;
    path?: string;
    url?: string;
    files?: number;
    children?: number;
    attempts?: number;
    error?: string;
    started_at: number | null;
    finished_at: number | null;
  }[];
  page: number;
  total: number;
  total_pages: number;
}
const props = defineProps<{ endpoint: string; job: DatasetJob; admin: boolean }>();
const emit = defineEmits<{ changed: [] }>();
const report = useResource<ScanReport>();
const { data, loading, error } = report;
const summary = computed(() => data.value?.summary);
const view = ref<keyof typeof views>('success');
const difference = computed(() => view.value === 'added' || view.value === 'missing');
const reservable = computed(
  () => summary.value?.kind === 'resume' && data.value?.state === 'scanning',
);
const canReview = computed(
  () =>
    reservable.value || ['transferring', 'complete', 'failed'].includes(data.value?.state ?? ''),
);
const submitting = ref(false);
const message = ref('');
function load(page = 1, signal?: AbortSignal) {
  const query = new URLSearchParams({ view: view.value, page: String(page) });
  return report.load(
    (requestSignal) => api.request(props.endpoint + '/scan?' + query, { signal: requestSignal }),
    signal,
  );
}
// 差异明细可能涉及数百万条文件，只在切换筛选条件、翻页和手动刷新时读取。
const polling = computed(() => !difference.value && props.job.state === 'scanning');
usePolling(
  polling,
  (signal) => (loading.value ? Promise.resolve(true) : load(data.value?.page, signal)),
  5000,
);
watch(view, () => {
  report.clear();
  void load();
});
watch(
  () => props.job.state,
  () => {
    if (!difference.value) void load();
  },
);
if (!polling.value) void load();
async function review() {
  const prompt = reservable.value
    ? '当前续扫结束后，自动从根目录全量复核。'
    : '将从根目录重新扫描所有目录。';
  if (!window.confirm(prompt + '保留原文件清单和交付记录，新增文件按实例设置处理。确认继续吗？'))
    return;
  submitting.value = true;
  message.value = '';
  try {
    await api.request(props.endpoint + '/control', { method: 'POST', body: { action: 'review' } });
    emit('changed');
    if (view.value === 'success') await load();
    else view.value = 'success';
  } catch (failure) {
    message.value = failure instanceof Error ? failure.message : String(failure);
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <section class="card">
    <div class="section-heading">
      <h2>目录扫描</h2>
      <div class="toolbar">
        <button :disabled="loading" @click="load(data?.page)">刷新</button>
        <button
          v-if="admin && canReview"
          :disabled="submitting || !!error || (reservable && !!summary?.review_requested)"
          @click="review"
        >
          {{
            reservable
              ? summary?.review_requested
                ? '已预约全量复核'
                : '预约全量复核'
              : '全量复核'
          }}
        </button>
      </div>
    </div>
    <p v-if="error || message" class="form-error" role="alert">{{ error || message }}</p>
    <p v-if="data && !summary">暂无目录记录。历史任务需从根目录全量复核，才能核对已有清单。</p>
    <p v-if="data?.state === 'scanning'" class="muted">
      由下载工作台中已启动的实例执行。关闭下载时只扫描目录。
    </p>
    <p v-if="job.error" class="form-error">
      {{ job.error }}
      {{ job.scan_retry_at ? '最早重试时间 ' + datasetFileTime(job.scan_retry_at) : '' }}
    </p>
    <p v-if="data?.state === 'scan_failed'">
      请处理失败原因后，在下载工作台重新启动，继续扫描失败目录。
    </p>
    <template v-if="summary && data">
      <p>
        {{ kinds[summary.kind] }} · {{ datasetFileTime(summary.started_at) }} 开始 ·
        {{ summary.finished_at ? datasetFileTime(summary.finished_at) + ' 结束' : '尚未完成' }}
      </p>
      <p>
        已成功 {{ summary.succeeded }} / 已发现 {{ summary.directories }} 个目录 · 待扫描
        {{ summary.queued }} · 扫描中 {{ summary.running }} · 等待重试 {{ summary.retry }} · 失败
        {{ summary.failed }}
      </p>
      <p v-if="summary.kind === 'resume'" class="muted">
        本轮仅覆盖升级时待扫的目录及其子目录。{{
          summary.review_requested ? '续扫结束后将自动全量复核。' : '此前已扫目录尚未复核。'
        }}
      </p>
      <p>
        新增 {{ summary.added }} 个文件<template v-if="summary.kind === 'review'">
          · 原清单 {{ summary.baseline }} 个 · 已匹配 {{ summary.matched }} 个 ·
          {{
            summary.missing == null ? '复核结束后统计差异' : '本轮未找到 ' + summary.missing + ' 个'
          }}</template
        >
      </p>
      <p v-if="summary.missing" class="muted">
        未找到的文件可能已被源站移除或改名，原清单和交付记录均已保留。
      </p>
      <label
        >查看记录
        <select v-model="view">
          <option
            v-for="(label, key) in views"
            :key="key"
            :value="key"
            :disabled="key === 'missing' && summary.missing == null"
          >
            {{ label }}
          </option>
        </select>
      </label>
      <div v-if="data.items.length" class="table-scroll">
        <table>
          <thead>
            <tr>
              <th>{{ difference ? '文件路径' : '目录地址' }}</th>
              <template v-if="!difference"
                ><th>文件</th>
                <th>子目录</th>
                <th>尝试次数</th>
                <th>开始时间</th>
                <th>结束时间</th>
                <th>最近一次异常</th></template
              >
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in data.items" :key="item.seq">
              <td class="path">{{ item.path || item.url }}</td>
              <template v-if="!difference"
                ><td>{{ item.files ?? '—' }}</td>
                <td>{{ item.children ?? '—' }}</td>
                <td>{{ item.attempts }}</td>
                <td>{{ datasetFileTime(item.started_at) }}</td>
                <td>{{ datasetFileTime(item.finished_at) }}</td>
                <td>{{ item.error || '—' }}</td></template
              >
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else>当前筛选条件下没有记录。</p>
      <ListPagination
        label="扫描记录分页"
        :previous="data.page > 1"
        :next="data.page < data.total_pages"
        :busy="loading"
        @change="load(data.page + ($event ? 1 : -1))"
      >
        第 {{ data.total_pages ? data.page : 0 }} / {{ data.total_pages }} 页 · 共
        {{ data.total }} 条
      </ListPagination>
    </template>
    <p v-else-if="loading" role="status">正在读取扫描记录…</p>
  </section>
</template>

<style scoped>
.path {
  min-width: 260px;
  max-width: 600px;
  overflow-wrap: anywhere;
  white-space: normal;
}
</style>
