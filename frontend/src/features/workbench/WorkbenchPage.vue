<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { api } from '../../api';
import { bootstrap } from '../../bootstrap';
import { useInstances } from '../../stores/instances';
import { useHeaderStatus } from '../../stores/headerStatus';
import { useResource } from '../../composables/resource';
import { usePolling } from '../../composables/polling';
import { useLeaveGuard } from '../../composables/leaveGuard';
import SystemNotice from '../../components/SystemNotice.vue';
import ScopePanel from '../../components/ScopePanel.vue';
import WorkspaceDialog from '../../components/WorkspaceDialog.vue';
import CapacityPanel from './CapacityPanel.vue';
import DeliverySpeedPanel from './DeliverySpeedPanel.vue';
import ProcessPanel from './ProcessPanel.vue';
import WorkbenchSpeeds from './WorkbenchSpeeds.vue';
import DatasetTaskControls from './DatasetTaskControls.vue';
import type { Capacity } from './contracts';
import { jobStates, taskSources, type CustomerTask, type Page } from '../jobs/contracts';
const route = useRoute(),
  router = useRouter(),
  instances = useInstances(),
  headerStatus = useHeaderStatus(),
  editable = bootstrap().role !== 'viewer';
const ready = computed(() => !bootstrap().fleetEnabled || !!instances.selectedId);
const localBusy = ref(false),
  message = ref(''),
  failure = ref('');
const busy = computed(() => localBusy.value || headerStatus.busy);
const selection = computed({
  get: () => headerStatus.selection,
  set: (id) => headerStatus.choose(id),
});
const query = ref(''),
  jobs = useResource<Page<CustomerTask>>(),
  status = useResource<Capacity>();
const jobItems = computed(() => jobs.data.value?.items || []),
  stopping = ref(false);
const job = computed(() => headerStatus.chosen);
const dataset = computed(() => headerStatus.dataset);
const selectedTask = computed(
  () => dataset.value || (job.value?.id === selection.value ? job.value : undefined),
);
const scopeDescription = computed(() =>
  selectedTask.value
    ? '当前所有启停和领取操作只作用于此实例。当前任务：' +
      selectedTask.value.customer +
      ' / ' +
      selectedTask.value.name +
      '。'
    : '当前所有启停和领取操作只作用于此实例。请先选择一个任务。',
);
const queue = computed(() => headerStatus.data);
const selectedMatches = computed(() => !!job.value && job.value.id === selection.value);
const selectedSource = computed(() =>
  dataset.value ? 'huggingface' : selectedMatches.value ? 'youtube' : null,
);
const selectionLock = computed(() => queue.value?.selection_lock);
const pickerDisabled = computed(() => busy.value || !queue.value || !!selectionLock.value);
const lockHint = computed(() => {
  switch (selectionLock.value?.reason) {
    case 'active':
      return '任务已启动。暂停领取并等当前处理完成后，可以切换任务。';
    case 'draining':
      return '已暂停领取，正在完成已领取的内容。处理完成后可以切换任务。';
    case 'cleaning':
      return '正在清理临时文件。清理完成后可以切换任务。';
    default:
      return '';
  }
});
const alreadyStarted = computed(
  () =>
    queue.value?.selected_job_id === selection.value && !queue.value?.paused && !!selection.value,
);
const canStart = computed(
  () =>
    editable &&
    !busy.value &&
    !headerStatus.loading &&
    !headerStatus.error &&
    selectedMatches.value &&
    queue.value?.online &&
    !job.value?.archived &&
    !job.value?.deleted &&
    !!(job.value?.queued || job.value?.running || job.value?.importing) &&
    !alreadyStarted.value &&
    !queue.value?.cleaning_temporary &&
    !(queue.value?.stop_requested && queue.value.running),
);
const instanceQuery = computed(() =>
  instances.selectedId ? { instance_id: instances.selectedId } : {},
);
useLeaveGuard(() => ({ dirty: false, busy: busy.value }));
async function loadJobs(more = false) {
  const previous = jobs.data.value?.items || [];
  const params = new URLSearchParams({ q: query.value, limit: '50' });
  if (more && jobs.data.value?.next_cursor) params.set('cursor', jobs.data.value.next_cursor);
  await jobs.load(async (signal) => {
    const result = await api.request<Page<CustomerTask>>('/api/jobs/catalog?' + params, { signal });
    return { ...result, items: more ? [...previous, ...result.items] : result.items };
  });
}
function refreshJobChoices() {
  if (ready.value && !pickerDisabled.value) void loadJobs();
}
onMounted(() => {
  window.addEventListener('focus', refreshJobChoices);
  void loadJobs();
});
onUnmounted(() => {
  window.removeEventListener('focus', refreshJobChoices);
});
async function refreshCapacity(signal?: AbortSignal, poll = false): Promise<boolean | undefined> {
  if (!ready.value || busy.value || !selectedMatches.value) return undefined;
  const scope = instances.scope();
  return status.load(
    (signal) => api.request('/api/status', { scope, signal, timeoutMs: poll ? 12000 : 30000 }),
    signal,
  );
}
async function clearPreviewLink() {
  if (!new URLSearchParams(location.search).has('job')) return;
  const query = Object.fromEntries(new URLSearchParams(location.search));
  delete query.job;
  await router.replace({ path: route.path, query, hash: route.hash });
}
watch(
  selection,
  (id, previous) => {
    status.clear();
    message.value = failure.value = '';
    if (!id && previous) void loadJobs();
  },
  { flush: 'sync' },
);
watch(
  () => instances.selectedId,
  () => {
    stopping.value = false;
    message.value = failure.value = '';
  },
);
watch(
  () => route.query.job,
  (value) => {
    if (typeof value === 'string' && !selectionLock.value && !busy.value) selection.value = value;
  },
  { immediate: true },
);
watch(queue, (value) => {
  if (value && typeof route.query.job === 'string' && route.query.job !== selection.value)
    void clearPreviewLink();
});
async function control(action: 'start' | 'pause' | 'stop') {
  if (!editable || busy.value || !queue.value || (action === 'start' && !canStart.value)) return;
  const scope = instances.scope();
  let started = false;
  localBusy.value = true;
  headerStatus.busy = true;
  failure.value = '';
  message.value = '';
  status.clear();
  try {
    await api.request('/api/jobs/workbench', {
      method: 'POST',
      body: { action, job_id: selection.value },
      scope,
    });
    message.value = {
      start: '已启动所选任务。',
      pause: '当前实例已暂停领取新任务，当前下载和本地待处理内容将继续完成。',
      stop: '正在停止实例并清理未完成视频的临时文件。',
    }[action];
    started = action === 'start';
    stopping.value = false;
  } catch (error) {
    failure.value = error instanceof Error ? error.message : String(error);
  } finally {
    headerStatus.busy = false;
    await headerStatus.invalidate();
    localBusy.value = false;
    if (started) await clearPreviewLink();
  }
}
usePolling(
  computed(() => selectedMatches.value && !busy.value),
  (signal) => refreshCapacity(signal, true),
  30000,
);
watch(selectedMatches, (isVideo) => {
  if (!isVideo) status.clear();
});
</script>
<template>
  <main class="content">
    <div class="page-heading">
      <div>
        <h1>下载工作台</h1>
      </div>
    </div>
    <ScopePanel
      level="instance"
      purpose="operate"
      :target="instances.name"
      :description="scopeDescription"
    />
    <p v-if="failure" class="form-error" role="alert">{{ failure }}</p>
    <p v-if="message" class="notice" role="status">{{ message }}</p>
    <section class="card download-console">
      <div class="download-picker">
        <form class="toolbar" @submit.prevent="loadJobs()">
          <input
            id="download-job-search"
            v-model="query"
            :disabled="pickerDisabled"
            aria-label="搜索下载任务"
            placeholder="搜索客户或任务名称"
            maxlength="200"
          /><button :disabled="pickerDisabled || jobs.loading.value">搜索任务</button
          ><button
            id="download-jobs-more"
            type="button"
            :disabled="!jobs.data.value?.next_cursor || jobs.loading.value || pickerDisabled"
            @click="loadJobs(true)"
          >
            加载更多任务
          </button>
        </form>
        <p v-if="jobs.error.value" class="form-error" role="alert">{{ jobs.error.value }}</p>
        <label
          >下载任务<select
            id="download-job"
            v-model="selection"
            :disabled="pickerDisabled"
            :aria-describedby="lockHint ? 'download-job-lock' : 'download-job-note'"
            @change="clearPreviewLink"
          >
            <option value="">请选择任务</option>
            <option
              v-if="selection && selectedTask && !jobItems.some((item) => item.id === selection)"
              :value="selection"
            >
              {{ selectedTask.name }}
            </option>
            <option v-for="item in jobItems" :key="item.id" :value="item.id">
              {{ taskSources[item.task_type] }} · {{ item.customer }} / {{ item.name }}
            </option>
          </select></label
        >
        <p v-if="headerStatus.error" class="form-error" role="alert">
          {{ headerStatus.error }} <button @click="headerStatus.refresh()">重试</button>
        </p>
        <p v-if="busy" role="status">正在检查或控制当前实例，请稍候…</p>
        <p v-if="lockHint" id="download-job-lock" class="notice" role="status">{{ lockHint }}</p>
        <p id="download-job-note">
          {{
            selectedTask
              ? selectedTask.customer + ' / ' + selectedTask.name
              : selection
                ? '正在读取所选任务…'
                : '请选择任务，选择本身不会开始下载。'
          }}
        </p>
      </div>
      <DatasetTaskControls
        v-if="dataset"
        :key="dataset.id"
        :job="dataset"
        :disabled="busy || !editable || !queue?.online"
        @busy="headerStatus.busy = $event"
        @changed="headerStatus.invalidate()"
      />
      <template v-else-if="job && selectedMatches">
        <div class="download-preview">
          <div class="summary-grid">
            <div class="card">
              <small>待处理</small><strong>{{ job.queued }}</strong>
            </div>
            <div class="card">
              <small>当前实例处理中</small><strong>{{ job.running }}</strong>
            </div>
            <div class="card">
              <small>任务处理成功 / 失败</small
              ><strong>{{ job.succeeded }} / {{ job.failed }}</strong>
            </div>
            <div class="card">
              <small>任务状态</small
              ><strong class="metric-state">{{ jobStates[job.state] || job.state }}</strong>
            </div>
          </div>
          <p v-if="job.delivery?.contract">
            交付要求版本 {{ job.delivery.contract.version }} · 执行成功后仍需核对正式交付文件。
          </p>
          <RouterLink id="download-job-detail" class="text-link" :to="'/jobs/' + job.id"
            >查看任务与交付要求 ↗</RouterLink
          >
        </div>
        <p id="download-selection-status">
          {{
            queue?.selected_job_id && queue.selected_job_id !== selection
              ? '点击启动后，当前实例将切换到所选任务。'
              : job?.waiting_reason ||
                (alreadyStarted
                  ? '已启动，按当前资源条件领取视频。'
                  : '选择任务后点击启动开始处理。')
          }}
        </p>
        <div class="actions">
          <button
            id="download-queue-start"
            class="primary"
            :disabled="!canStart"
            @click="control('start')"
          >
            {{ busy ? '处理中…' : alreadyStarted ? '已启动' : '启动' }}</button
          ><button
            id="download-job-pause"
            :disabled="!editable || busy || !queue || queue.paused"
            @click="control('pause')"
          >
            暂停领取</button
          ><button
            id="download-job-stop"
            class="danger"
            :disabled="!editable || busy || !queue || queue.cleaning_temporary"
            @click="stopping = true"
          >
            立即停止</button
          ><RouterLink
            class="text-link"
            :to="{ path: '/settings', query: instanceQuery, hash: '#youtube' }"
            >修改当前实例策略 ↗</RouterLink
          >
        </div>
        <p id="download-queue-status">
          {{
            queue
              ? (queue.online
                  ? queue.cleaning_temporary
                    ? '正在停止并清理临时文件'
                    : queue.paused
                      ? '已暂停领取'
                      : '允许领取任务'
                  : '实例离线') +
                ' · 当前实例处理中视频 ' +
                queue.running +
                ' 个'
              : '正在读取当前实例状态…'
          }}
        </p>
        <p v-if="queue?.error" class="form-error">{{ queue.error }}</p>
      </template>
    </section>
    <SystemNotice v-if="selectedMatches" />
    <WorkbenchSpeeds
      v-if="selectedSource"
      :key="'speeds:' + instances.epoch + ':' + selectedSource"
      :status="queue"
      :received-at="headerStatus.receivedAt"
      :live="headerStatus.liveData"
      :live-received-at="headerStatus.liveReceivedAt"
      :live-error="headerStatus.liveError"
    />
    <DeliverySpeedPanel
      v-if="selectedSource"
      :key="'history:' + instances.epoch + ':' + selectedSource"
      :source="selectedSource"
    />
    <template v-if="selectedMatches">
      <p v-if="status.error.value" class="form-error" role="alert">
        执行容量读取失败：{{ status.error.value }} <button @click="refreshCapacity()">重试</button>
      </p>
      <CapacityPanel
        v-if="status.data.value"
        :key="instances.epoch"
        :status="status.data.value"
        :received-at="status.lastSuccessAt.value"
      />
      <ProcessPanel
        :key="'processes-' + instances.epoch"
        :snapshot="headerStatus.liveData"
        :received-at="headerStatus.liveReceivedAt"
        :error="headerStatus.liveError"
      />
    </template>
    <WorkspaceDialog
      v-if="stopping"
      :open="true"
      title="立即停止当前实例"
      :busy="busy"
      @close="stopping = false"
      ><p>
        将终止 {{ instances.name
        }}<template v-if="instances.selectedId">（{{ instances.selectedId }}）</template>
        的下载和本地处理，并删除本地待处理和下载中的临时文件。下次开始时重新下载。
      </p>
      <p v-if="failure" role="alert" class="form-error">{{ failure }}</p>
      <button class="danger" :disabled="busy" @click="control('stop')">
        确认立即停止
      </button></WorkspaceDialog
    >
  </main>
</template>
