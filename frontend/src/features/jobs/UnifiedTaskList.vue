<script setup lang="ts">
import ListPagination from '../../components/ListPagination.vue';
import { useCursorPagination } from '../../composables/cursorPagination';
import { computed, onUnmounted, ref, watch } from 'vue';
import { RouterLink } from 'vue-router';
import { api } from '../../api';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import { useJobList, type CleanupProgress } from './store';
import TaskCleanupProgress from './TaskCleanupProgress.vue';
import { storeToRefs } from 'pinia';
import {
  amount,
  formatGB,
  jobStates,
  taskSources,
  type CustomerTask,
  type Page,
} from './contracts';
import { outputLabels } from './video/delivery/model';
import { datasetBytes, datasetStatus } from './datasets/model';
import { storageNames } from './storage/modes';
import { bootstrap } from '../../bootstrap';
import TaskConfirmation from './TaskConfirmation.vue';

type Task = CustomerTask;
const props = defineProps<{ suspended: boolean }>();
const jobList = useJobList();
const { query, lifecycle, cursor, history, cleanupNotice } = storeToRefs(jobList);
const list = useResource<Page<Task> & { cleanup?: CleanupProgress[] }>();
watch(list.data, (page) => {
  if (page?.cleanup) jobList.updateCleanup(page.cleanup);
});
const deleting = ref<Task>();
const editable = bootstrap().role !== 'viewer';
const admin = !bootstrap().role || bootstrap().role === 'admin';

function refresh(signal?: AbortSignal) {
  const params = new URLSearchParams({ q: query.value, lifecycle: lifecycle.value });
  if (cursor.value) params.set('cursor', cursor.value);
  return list.load(
    (requestSignal) => api.request('/api/jobs/catalog?' + params, { signal: requestSignal }),
    signal,
  );
}
usePolling(
  computed(() => !props.suspended && !deleting.value),
  refresh,
  5000,
);
const pagination = useCursorPagination(cursor, history);
function reset() {
  pagination.reset();
  void refresh();
}
let searchTimer: ReturnType<typeof setTimeout> | undefined;
watch(query, () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(reset, 300);
});
onUnmounted(() => clearTimeout(searchTimer));
watch(lifecycle, reset);
function page(next: boolean) {
  if (!pagination.move(next, list.data.value?.next_cursor)) return;
  void refresh();
}

function taskStatus(task: Task) {
  return task.task_type === 'youtube' ? jobStates[task.state] || task.state : datasetStatus(task);
}
function storage(task: Task) {
  if (task.task_type === 'youtube')
    return task.delivery?.contract?.spec.storage.storage_mode || '—';
  return task.storage_mode;
}
function openPath(task: Task) {
  return { name: 'job', params: { id: task.id } };
}
function progress(task: Task) {
  return task.task_type === 'youtube'
    ? task.progress_percent || 0
    : task.total
      ? (100 * task.completed) / task.total
      : 0;
}
function progressText(task: Task) {
  return task.task_type === 'youtube'
    ? `${task.completed} / ${task.total} 已处理`
    : `${task.completed.toLocaleString()} / ${task.total.toLocaleString()} 个文件`;
}
function resultText(task: Task) {
  return task.task_type === 'youtube'
    ? `${task.succeeded} 完成 · ${task.failed} 失败`
    : `${task.completed.toLocaleString()} 已处理 · ${task.failed.toLocaleString()} 失败`;
}
function bytesText(task: Task) {
  return task.task_type === 'youtube'
    ? formatGB(task.file_bytes_exact)
    : datasetBytes(task.completed_bytes);
}
</script>

<template>
  <div v-if="admin && cleanupNotice" class="notice section-heading" role="status">
    <span>{{ cleanupNotice }}</span>
    <button @click="cleanupNotice = ''">关闭</button>
  </div>
  <TaskCleanupProgress
    v-if="admin && list.data.value?.cleanup?.length"
    :rows="list.data.value.cleanup"
    :stale="!!list.error.value"
  />
  <section class="card task-list-card">
    <div class="section-heading">
      <h2>客户任务</h2>
      <div class="toolbar">
        <input
          id="search"
          v-model="query"
          aria-label="搜索客户任务"
          placeholder="搜索客户、名称或编号"
          maxlength="200"
        />
        <select id="state-filter" v-model="lifecycle" aria-label="任务范围">
          <option value="active">未归档任务</option>
          <option value="archived">已归档任务</option>
        </select>
        <button @click="refresh()">刷新</button>
      </div>
    </div>
    <p v-if="list.error.value" id="page-error" class="form-error" role="alert">
      {{ list.error.value }}
    </p>
    <p v-if="list.loading.value && !list.data.value" role="status">正在读取任务…</p>
    <div class="table-scroll">
      <table id="task-table">
        <thead>
          <tr>
            <th>下载来源</th>
            <th>任务 / 客户</th>
            <th>文件保存</th>
            <th>状态</th>
            <th>处理进度</th>
            <th>处理结果</th>
            <th>预计费用</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="task in list.data.value?.items" :key="task.id">
            <td>{{ taskSources[task.task_type] }}</td>
            <td>
              <RouterLink class="text-link" :to="openPath(task)">{{ task.name }}</RouterLink>
              <small class="cell-note">{{ task.customer }} · {{ task.id.slice(0, 8) }}</small>
              <div v-if="task.task_type === 'youtube'" class="delivery-tags">
                <span
                  v-for="kind in task.delivery?.contract?.spec.outputs"
                  :key="kind"
                  class="badge"
                  >{{ outputLabels[kind] }}</span
                >
              </div>
            </td>
            <td>{{ storageNames[storage(task)] || '—' }}</td>
            <td>
              <span class="badge">{{ taskStatus(task) }}</span>
            </td>
            <td>
              <progress
                max="100"
                :value="progress(task)"
                :aria-label="task.name + '处理完成率'"
              ></progress
              ><small class="cell-note">{{ progressText(task) }}</small>
            </td>
            <td>
              {{ resultText(task) }}<small class="cell-note">{{ bytesText(task) }}</small>
            </td>
            <td>{{ task.task_type === 'youtube' ? amount(task) : '—' }}</td>
            <td>
              <div class="actions">
                <RouterLink class="text-link" :to="openPath(task)">查看任务</RouterLink>
                <RouterLink class="text-link" :to="{ name: 'workbench', query: { job: task.id } }"
                  >前往下载 ↗</RouterLink
                >
                <button
                  v-if="task.task_type === 'youtube' || admin"
                  class="danger"
                  data-action="delete"
                  :data-job-id="task.id"
                  :disabled="!editable"
                  @click="deleting = task"
                >
                  删除
                </button>
              </div>
            </td>
          </tr>
          <tr v-if="list.data.value && !list.data.value.items.length">
            <td colspan="8" class="empty">暂无符合条件的任务。</td>
          </tr>
        </tbody>
      </table>
    </div>
    <ListPagination
      label="任务列表分页"
      id-prefix="jobs"
      :previous="history.length > 0"
      :next="!!list.data.value?.next_cursor"
      :busy="list.loading.value"
      @change="page"
    >
      第 {{ history.length + 1 }} 页
    </ListPagination>
    <TaskConfirmation
      v-if="deleting"
      :job="deleting"
      action="delete"
      @close="deleting = undefined"
      @completed="
        deleting = undefined;
        reset();
      "
    />
  </section>
</template>
