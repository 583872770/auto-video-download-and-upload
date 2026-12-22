<script setup lang="ts">
import { computed, ref, watch } from 'vue';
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
import DatasetFilesPanel from './DatasetFilesPanel.vue';
import DatasetTaskSummary from './DatasetTaskSummary.vue';
import RuntimeLogPanel from './RuntimeLogPanel.vue';
import DownloadTaskPicker from './DownloadTaskPicker.vue';
import { saveTaskSelection } from './taskSelection';
import type { Capacity } from './contracts';
import { jobStates } from '../jobs/contracts';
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
const selection = computed(() => headerStatus.selection);
const status = useResource<Capacity>();
const stopping = ref(false);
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
const assignedTask = computed(() => {
  const id = queue.value?.selected_job_id;
  if (!id) return;
  return selectedTask.value?.id === id
    ? selectedTask.value
    : { id, name: '当前实例所选任务', customer: '' };
});
const selectedMatches = computed(() => !!job.value && job.value.id === selection.value);
const selectedSource = computed(() =>
  dataset.value?.task_type ?? (selectedMatches.value ? 'youtube' : null),
);
const selectionLock = computed(() => queue.value?.selection_lock);
const pickerDisabled = computed(() =>
  !editable || busy.value || !queue.value || !!selectionLock.value || !!headerStatus.error,
);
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
const datasetActive = computed(() =>
  !!dataset.value && ['scanning', 'transferring', 'finalizing'].includes(dataset.value.state),
);
const alreadyStarted = computed(() =>
  dataset.value
    ? datasetActive.value && !dataset.value.paused
    : !!selection.value && queue.value?.selected_job_id === selection.value && !queue.value.paused,
);
const canOperate = computed(() =>
  editable && !busy.value && !headerStatus.error && !headerStatus.loading && queue.value?.online,
);
const isAssigned = computed(() => !!selectedTask.value && assignedTask.value?.id === selectedTask.value.id);
const canStart = computed(() => {
  if (!canOperate.value || alreadyStarted.value) return false;
  if (dataset.value) {
    return isAssigned.value && !dataset.value.stopping &&
      (datasetActive.value || ['draft', 'scan_failed'].includes(dataset.value.state));
  }
  return selectedMatches.value && !job.value?.archived && !job.value?.deleted &&
    !!(job.value?.queued || job.value?.running || job.value?.importing) &&
    !queue.value?.cleaning_temporary && !(queue.value?.stop_requested && queue.value.running);
});
const canPause = computed(() => canOperate.value && isAssigned.value && alreadyStarted.value);
const canStop = computed(() => canOperate.value && isAssigned.value &&
  (dataset.value
    ? datasetActive.value && !dataset.value.stopping && (alreadyStarted.value || dataset.value.in_flight)
    : !queue.value?.cleaning_temporary));
const canRetry = computed(() => isAssigned.value && !!dataset.value?.failed &&
  ['scanning', 'transferring', 'failed'].includes(dataset.value.state));
const startLabel = computed(() => {
  if (busy.value) return '处理中…';
  if (alreadyStarted.value) return '已启动';
  if (dataset.value?.state === 'scan_failed') return '重试生成清单';
  if (datasetActive.value) return '恢复领取';
  return '启动';
});
const instanceQuery = computed(() =>
  instances.selectedId ? { instance_id: instances.selectedId } : {},
);
useLeaveGuard(() => ({ dirty: false, busy: busy.value }));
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
watch(selection, () => status.clear());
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
    if (typeof value === 'string' && !selectionLock.value && !busy.value) void headerStatus.choose(value);
  },
  { immediate: true },
);
watch(queue, (value) => {
  if (value && !busy.value && typeof route.query.job === 'string' && route.query.job !== selection.value)
    void clearPreviewLink();
});
async function selectTask(id: string | null) {
  if (pickerDisabled.value || !queue.value) return;
  const scope = instances.scope();
  localBusy.value = headerStatus.busy = true;
  failure.value = message.value = '';
  try {
    await saveTaskSelection(id, queue.value.selected_job_id, scope);
    message.value = id ? '已为当前实例选择任务。' : '已取消当前实例的任务选择。';
  } catch (error) {
    failure.value = error instanceof Error ? error.message : String(error);
    return;
  } finally {
    headerStatus.busy = false;
    await headerStatus.invalidate(true);
    localBusy.value = false;
  }
  // 路由守卫会拦截提交中的导航，恢复页面操作后再清除任务预览参数。
  await clearPreviewLink();
}
async function control(action: 'start' | 'pause' | 'stop' | 'retry') {
  const allowed = { start: canStart.value, pause: canPause.value, stop: canStop.value, retry: canOperate.value && canRetry.value };
  if (!allowed[action]) return;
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
      body: { action, job_id: selectedTask.value?.id },
      scope,
    });
    message.value = {
      start: '已启动所选任务。',
      pause: '当前实例已暂停领取新任务，当前下载和本地待处理内容将继续完成。',
      stop: '正在停止当前实例并清理未完成的临时文件。',
      retry: '失败文件已重新排队。暂停中的实例可点击恢复领取。',
    }[action];
    started = action === 'start';
    stopping.value = false;
  } catch (error) {
    failure.value = error instanceof Error ? error.message : String(error);
  } finally {
    headerStatus.busy = false;
    await headerStatus.invalidate(started);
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
        <DownloadTaskPicker
          id="download-job"
          :selected="assignedTask"
          :disabled="pickerDisabled"
          :described-by="lockHint ? 'download-job-lock' : 'download-job-note'"
          @select="selectTask"
        />
        <p v-if="headerStatus.error" class="form-error" role="alert">
          {{ headerStatus.error }} <button @click="headerStatus.refresh()">重试</button>
        </p>
        <p v-if="busy" role="status">正在检查或控制当前实例，请稍候…</p>
        <p v-if="lockHint" id="download-job-lock" class="notice" role="status">{{ lockHint }}</p>
        <p id="download-job-note">
          {{
            selectedTask
              ? (assignedTask?.id !== selectedTask.id ? '正在预览 · ' : '') + selectedTask.customer + ' / ' + selectedTask.name
              : selection
                ? '正在读取所选任务…'
                : '请选择任务，选择本身不会开始下载。'
          }}
        </p>
      </div>
      <DatasetTaskSummary
        v-if="dataset"
        :key="dataset.id"
        :job="dataset"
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
      <div v-if="selectedTask" class="actions">
        <button id="download-queue-start" class="primary" :disabled="!canStart" @click="control('start')">
          {{ startLabel }}
        </button>
        <button id="download-job-pause" :disabled="!canPause" @click="control('pause')">暂停领取</button>
        <button id="download-job-stop" class="danger" :disabled="!canStop" @click="stopping = true">立即停止</button>
        <button v-if="canRetry" :disabled="!canOperate" @click="control('retry')">重试失败文件</button>
        <RouterLink
          class="text-link"
          :to="{ path: '/settings', query: instanceQuery, hash: '#' + selectedSource }"
          >修改当前实例策略 ↗</RouterLink
        >
      </div>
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
    <RuntimeLogPanel v-if="ready" :key="instances.epoch" />
    <DatasetFilesPanel
      v-if="dataset"
      :key="'dataset-files:' + instances.epoch + ':' + dataset.id"
      :job="dataset"
      :online="!!queue?.online"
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
