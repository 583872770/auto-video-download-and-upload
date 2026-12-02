import { computed, ref, shallowRef, watch } from 'vue';
import { defineStore } from 'pinia';
import { api } from '../api';
import { bootstrap } from '../bootstrap';
import { useResource } from '../composables/resource';
import { useInstances } from './instances';
import type {
  LiveWorkbench,
  RuntimeAccount,
  WorkbenchStatus,
} from '../features/workbench/contracts';
import { accountState } from '../features/workbench/accountState';
import { datasetEndpoint, datasetInstanceStatus } from '../features/jobs/datasets';

export interface HeaderStatus extends WorkbenchStatus {
  account_summary?: { sample_time: number | null; accounts: RuntimeAccount[] } | null;
}

// 操作需要近期确认的状态，显示则允许在短时请求失败时保留上次读数。
const CONTROL_FRESH_SECONDS = 30;
const DISPLAY_STALE_SECONDS = 90;

export const useHeaderStatus = defineStore('headerStatus', () => {
  const instances = useInstances();
  const data = shallowRef<HeaderStatus>(),
    live = useResource<LiveWorkbench>();
  const selection = ref('');
  const preview = ref('');
  const loading = ref(false),
    busy = ref(false),
    error = ref(''),
    message = ref('');
  const receivedAt = ref(0),
    now = ref(Date.now() / 1000);
  let revision = 0,
    controller: AbortController | undefined;
  const dataset = computed(() => {
    const value = data.value?.dataset;
    return value?.id === selection.value ? value : undefined;
  });
  const datasetActive = computed(() =>
    ['scanning', 'transferring'].includes(dataset.value?.state || ''),
  );
  const fresh = computed(
    () =>
      !!data.value &&
      !error.value &&
      !!data.value.online &&
      now.value - receivedAt.value <= CONTROL_FRESH_SECONDS,
  );
  const displayFresh = computed(
    () =>
      !!data.value && !!data.value.online && now.value - receivedAt.value <= DISPLAY_STALE_SECONDS,
  );
  const chosen = computed(() => (data.value?.job?.id === selection.value ? data.value.job : null));
  const liveFresh = computed(
    () => !!live.data.value && !live.error.value && now.value - live.lastSuccessAt.value < 15,
  );
  const enabled = computed(() =>
    dataset.value
      ? datasetActive.value && !dataset.value.paused
      : !!selection.value &&
        selection.value === data.value?.selected_job_id &&
        !data.value.paused &&
        !data.value.stop_requested,
  );
  const editable = bootstrap().role !== 'viewer';
  const canStart = computed(
    () =>
      editable &&
      fresh.value &&
      !busy.value &&
      (dataset.value
        ? !dataset.value.stopping &&
          (['draft', 'scan_failed'].includes(dataset.value.state) ||
            (datasetActive.value && !!dataset.value.paused))
        : !!chosen.value &&
          !chosen.value.archived &&
          !chosen.value.deleted &&
          !!(chosen.value.queued || chosen.value.running || chosen.value.importing) &&
          !enabled.value &&
          !data.value?.cleaning_temporary &&
          !(data.value?.stop_requested && data.value.running)),
  );
  const canPause = computed(
    () =>
      editable &&
      fresh.value &&
      !busy.value &&
      (dataset.value ? enabled.value : !data.value?.paused),
  );
  const canStop = computed(
    () =>
      editable &&
      fresh.value &&
      !busy.value &&
      (dataset.value
        ? datasetActive.value && dataset.value.selected_here && !dataset.value.stopping
        : !data.value?.cleaning_temporary),
  );
  const download = computed(() => {
    if (dataset.value) {
      if (now.value - receivedAt.value > DISPLAY_STALE_SECONDS) return null;
      const speed = data.value?.dataset_metrics?.download_bps;
      return speed == null ? null : speed / 1e6;
    }
    return chosen.value && displayFresh.value && liveFresh.value
      ? live.data.value!.transfer_summary.speed / 1e6
      : null;
  });
  const output = computed(() => {
    if (dataset.value) {
      if (now.value - receivedAt.value > DISPLAY_STALE_SECONDS) return null;
      const speed = data.value?.dataset_metrics?.output_mbps;
      return speed == null ? null : speed / 8;
    }
    return displayFresh.value && data.value?.session
      ? (data.value.session.output_mbps ?? 0) / 8
      : null;
  });
  const diskWaiting = computed(() =>
    chosen.value && displayFresh.value && liveFresh.value ? live.data.value?.disk_waiting : null,
  );
  const hlsBuffer = computed(() => {
    const sample = data.value?.hls_buffer;
    if (!displayFresh.value || !sample || sample.limit_bytes <= 0) return null;
    const age = now.value - sample.sample_time;
    if (!Number.isFinite(age) || age < -5 || age >= 60) return null;
    return { ...sample, percent: Math.round((100 * sample.used_bytes) / sample.limit_bytes) };
  });
  const cooling = computed(() => {
    const sample = data.value?.account_summary;
    if (
      !displayFresh.value ||
      !sample ||
      (sample.accounts.length &&
        (!sample.sample_time ||
          now.value - sample.sample_time >= DISPLAY_STALE_SECONDS ||
          sample.accounts.some((a) => !a.known)))
    )
      return null;
    const context = {
      fresh: displayFresh.value,
      now: now.value,
      pending: data.value?.queued || 0,
      paused: data.value?.paused || false,
    };
    return sample.accounts.filter((a) => !a.shared_with && accountState(a, context) === 'cooldown')
      .length;
  });
  const label = computed(() => {
    if (busy.value) return '处理中';
    if (!data.value) return '读取中';
    if (!data.value.online) return '实例离线';
    if (dataset.value)
      return now.value - receivedAt.value > DISPLAY_STALE_SECONDS
        ? '待更新'
        : datasetInstanceStatus(dataset.value);
    if (data.value.cleaning_temporary) return '清理临时文件中';
    if (data.value.stop_requested && data.value.running) return '停止中';
    if (data.value.paused) return data.value.running ? '收尾中' : '已暂停';
    if (!fresh.value && !displayFresh.value) return '待更新';
    if (enabled.value) return '已启动';
    return '待启动';
  });
  function clear() {
    live.clear();
    revision++;
    controller?.abort();
    controller = undefined;
    data.value = undefined;
    receivedAt.value = 0;
    loading.value = false;
  }
  async function refresh(signal?: AbortSignal, poll = false): Promise<boolean | undefined> {
    if (busy.value || (bootstrap().fleetEnabled && !instances.selectedId)) return undefined;
    controller?.abort();
    const current = new AbortController(),
      ticket = ++revision,
      scope = instances.scope();
    const requested = preview.value;
    controller = current;
    const abort = () => current.abort();
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    loading.value = true;
    try {
      const params = new URLSearchParams({ summary: '1' });
      if (requested) params.set('job_id', requested);
      if (poll) params.set('poll', '1');
      const result = await api.request<HeaderStatus>('/api/jobs/workbench?' + params, {
        scope,
        signal: current.signal,
        timeoutMs: poll ? 12000 : 30000,
      });
      if (ticket !== revision || current.signal.aborted || !scope.isCurrent()) return undefined;
      // 同一实例跨页面共享任务预览，服务端仍优先返回锁定的运行或收尾任务。
      if (result.job?.id !== data.value?.job?.id) live.clear();
      selection.value = result.dataset?.id || result.job?.id || '';
      if (requested && requested !== selection.value) preview.value = '';
      data.value = result;
      error.value = '';
      receivedAt.value = now.value = Date.now() / 1000;
      if (requested && !selection.value) message.value = '所选任务已删除，请重新选择。';
      return true;
    } catch (failure) {
      if (ticket === revision && !current.signal.aborted && scope.isCurrent()) {
        error.value = failure instanceof Error ? failure.message : String(failure);
        return false;
      }
      return undefined;
    } finally {
      signal?.removeEventListener('abort', abort);
      if (ticket === revision) loading.value = false;
      if (controller === current) controller = undefined;
    }
  }
  function refreshLive(signal?: AbortSignal) {
    const scope = instances.scope();
    return live.load(
      (signal) => api.request('/api/workbench/live', { scope, signal, timeoutMs: 5000 }),
      signal,
    );
  }
  function choose(id: string) {
    if (busy.value || id === preview.value) return;
    preview.value = id;
    selection.value = id;
    message.value = '';
    error.value = '';
    clear();
    return refresh();
  }
  async function invalidate(resetPreview = false) {
    if (resetPreview) preview.value = '';
    clear();
    await refresh();
  }
  async function control(action: 'start' | 'pause' | 'stop') {
    if (
      !(action === 'start' ? canStart.value : action === 'pause' ? canPause.value : canStop.value)
    )
      return;
    const scope = instances.scope();
    const jobId = selection.value;
    const datasetJob = dataset.value;
    busy.value = true;
    error.value = '';
    message.value = '';
    clear();
    try {
      await api.request(
        datasetJob ? `${datasetEndpoint}/${jobId}/control` : '/api/jobs/workbench',
        {
          method: 'POST',
          scope,
          body: datasetJob ? { action } : { action, job_id: jobId },
        },
      );
      if (scope.isCurrent())
        message.value = {
          start: '已启动所选任务。',
          pause: datasetJob
            ? '已暂停领取，正在处理的文件会继续完成。'
            : '已暂停领取新任务，当前下载和本地待处理内容将继续完成。',
          stop: '正在停止当前实例并清理未完成任务的临时文件。',
        }[action];
    } catch (failure) {
      if (scope.isCurrent())
        message.value = failure instanceof Error ? failure.message : String(failure);
    } finally {
      busy.value = false;
      await invalidate();
    }
  }
  watch(
    () => instances.epoch,
    (_epoch, previous) => {
      clear();
      // 首次载入实例时，保留下载工作台链接指定的任务，交由服务端检查锁定状态。
      if (previous) selection.value = preview.value = '';
      error.value = message.value = '';
      if (previous) void refresh();
    },
    { flush: 'sync' },
  );
  return {
    data,
    selection,
    loading,
    busy,
    error,
    message,
    now,
    fresh,
    displayFresh,
    chosen,
    dataset,
    enabled,
    canStart,
    canPause,
    canStop,
    download,
    output,
    diskWaiting,
    hlsBuffer,
    cooling,
    label,
    receivedAt,
    liveData: live.data,
    liveReceivedAt: live.lastSuccessAt,
    liveError: live.error,
    refresh,
    refreshLive,
    choose,
    invalidate,
    control,
    clear,
  };
});
