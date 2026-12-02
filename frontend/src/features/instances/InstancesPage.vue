<script setup lang="ts">
import ScopePanel from '../../components/ScopePanel.vue';
import { computed, reactive, ref } from 'vue';
import { RouterLink } from 'vue-router';
import { api } from '../../api';
import { useResource } from '../../composables/resource';
import { useOperation } from '../../composables/operation';
import { usePolling } from '../../composables/polling';
import { useLeaveGuard } from '../../composables/leaveGuard';
import { bootstrap } from '../../bootstrap';
import { useInstances } from '../../stores/instances';
import { useHeaderStatus } from '../../stores/headerStatus';
import DownloadTaskPicker from '../workbench/DownloadTaskPicker.vue';
import { saveTaskSelection } from '../workbench/taskSelection';
interface Instance {
  id: string;
  name: string;
  host: string;
  directory: string;
  online: boolean;
  paused: boolean;
  running: number;
  transferring: number;
  speed: number | null;
  scanning?: boolean;
  stop_requested: boolean;
  cleaning_temporary?: boolean;
  postprocessing?: boolean;
  error: string;
  cookie_count: number;
  selected_job?: {
    id: string;
    name: string;
    customer: string;
    task_type: 'youtube' | 'huggingface';
    state?: string;
  } | null;
  concurrency?: { effective_limit: number };
  role: string;
}
interface Fleet {
  items: Instance[];
  global_limit: number;
  instance_id: string;
}
const resource = useResource<Fleet>(),
  instances = useInstances(),
  headerStatus = useHeaderStatus(),
  op = useOperation(),
  query = ref(''),
  limit = ref(0),
  limitDirty = ref(false),
  names = reactive<Record<string, string>>({});
const dirty = computed(() => limitDirty.value || Object.keys(names).length > 0);
const editable = bootstrap().role === 'admin';
const canSelect = bootstrap().role !== 'viewer';
const pickerId = ref('');
function selectionLocked(item: Instance) {
  return item.cleaning_temporary || item.running > 0 || !item.paused || item.postprocessing;
}
function executionStatus(item: Instance) {
  if (!item.online) return '离线';
  if (item.cleaning_temporary) return '清理临时文件中';
  if (item.selected_job?.task_type === 'huggingface') {
    if (item.selected_job.state === 'complete') return '已完成';
    if (item.selected_job.state === 'failed') return '部分文件失败';
    if (item.selected_job.state === 'scan_failed') return '清单生成失败';
    if (item.stop_requested) return '已停止';
    if (item.selected_job.state === 'draft') return '待启动';
    if (item.paused) return item.running ? '暂停领取 · 正在收尾' : '已暂停领取';
    if (item.selected_job.state === 'scanning') return '生成文件清单';
    return item.transferring ? '文件处理中' : '已启动 · 等待领取文件';
  }
  if (!item.paused) return '已启动';
  if (item.running) return item.stop_requested ? '正在停止' : '暂停领取 · 正在收尾';
  return item.stop_requested ? '已停止' : '已暂停领取';
}
const items = computed(
  () =>
    resource.data.value?.items.filter(
      (i) =>
        ['hybrid', 'worker'].includes(i.role) &&
        (!query.value ||
          [i.name, i.id, i.host].join(' ').toLowerCase().includes(query.value.toLowerCase())),
    ) || [],
);
useLeaveGuard(() => ({ dirty: dirty.value, busy: op.busy.value }));
async function refresh(signal?: AbortSignal) {
  if (!bootstrap().fleetEnabled) return;
  await resource.load((s) => api.request('/api/instances', { signal: s }), signal);
  if (resource.data.value) instances.updateNames(resource.data.value.items);
  if (!limitDirty.value && resource.data.value) limit.value = resource.data.value.global_limit;
}
async function save(id: string) {
  await op.run(async () => {
    const result = await api.request<{ message: string }>(
      '/api/instances/' + encodeURIComponent(id),
      {
        method: 'PUT',
        body: { name: names[id] },
        timeoutMs: 90000,
      },
    );
    await refresh();
    if (resource.error.value) throw new Error('操作已提交，状态读取失败，请重新读取核对。');
    delete names[id];
    op.message.value = result.message;
  });
}
async function saveLimit() {
  await op.run(async () => {
    await api.request('/api/instances/limits', {
      method: 'PUT',
      body: { global_limit: Number(limit.value) },
    });
    await refresh();
    if (resource.error.value || resource.data.value?.global_limit !== Number(limit.value))
      throw new Error('全局上限尚未读回确认，草稿已保留。');
    limitDirty.value = false;
    op.message.value = '全局并发上限已保存。';
  });
}
async function selectTask(item: Instance, id: string | null) {
  if (!canSelect || selectionLocked(item)) return;
  await op.run(async () => {
    try {
      await saveTaskSelection(id, item.selected_job?.id ?? null, item.id);
    } finally {
      await refresh();
      if (instances.selectedId === item.id) await headerStatus.invalidate(true);
    }
    if (resource.error.value) throw new Error('操作已提交，状态读取失败，请重新读取核对。');
    pickerId.value = '';
    op.message.value = id
      ? '已为「' + item.name + '」选择任务。'
      : '已取消「' + item.name + '」的任务选择。';
  });
}
usePolling(
  computed(() => bootstrap().fleetEnabled && !op.busy.value),
  refresh,
  5000,
);
</script>
<template>
  <main class="content">
    <div class="page-heading">
      <div>
        <span class="eyebrow">DOWNLOAD INSTANCES</span>
        <h1>下载实例</h1>
        <p>为每台实例选择 YouTube 或 Hugging Face 任务。</p>
      </div>
      <button @click="refresh()">刷新</button>
    </div>
    <p v-if="!bootstrap().fleetEnabled" class="notice">当前未启用多实例协作。</p>
    <p v-if="resource.error.value || op.error.value" class="notice error" role="alert">
      {{ resource.error.value || op.error.value }}
    </p>
    <p v-if="op.message.value" class="notice" role="status">{{ op.message.value }}</p>
    <ScopePanel
      level="global"
      purpose="view"
      target="全部下载实例"
      description="全局并发约束所有实例的 YouTube 下载，Hugging Face 文件并发按实例设置。"
    />
    <form v-if="resource.data.value" class="card toolbar" @submit.prevent="saveLimit">
      <span class="badge">全局配置 · 全部实例共用</span
      ><label
        >YouTube 全局并发上限<input
          v-model.number="limit"
          type="number"
          min="0"
          max="10000"
          :disabled="!editable"
          required
          @input="limitDirty = true" /></label
      ><span class="muted">全部实例合计的并发上限；0 表示仅按实例额度执行</span
      ><button :disabled="!editable || op.busy.value">保存全局上限</button>
    </form>
    <label>搜索实例<input v-model="query" type="search" placeholder="名称、ID 或主机" /></label>
    <section v-for="item in items" :key="item.id" class="card">
      <div class="page-heading">
        <h2>
          {{ item.name }}
          <small class="muted">{{
            item.id === resource.data.value?.instance_id ? '本机入口' : ''
          }}</small>
        </h2>
        <span>{{ executionStatus(item) }}</span>
      </div>
      <p class="muted">实例操作 · 仅影响 {{ item.name }}</p>
      <p v-if="item.error" class="form-error">{{ item.error }}</p>
      <p>
        <span v-if="item.selected_job" class="badge">{{
          item.selected_job.task_type === 'huggingface' ? 'Hugging Face' : 'YouTube'
        }}</span>
        {{
          item.selected_job
            ? [item.selected_job.customer, item.selected_job.name].filter(Boolean).join(' / ')
            : '尚未选择任务'
        }}
      </p>
      <p v-if="item.selected_job?.task_type === 'huggingface'">
        在途文件 {{ item.online ? item.transferring : '—' }}
        <template v-if="item.online && item.scanning"> · 正在扫描清单</template>
        · 下载速度
        {{ item.online && item.speed !== null ? (item.speed / 1e6).toFixed(2) + ' MB/s' : '—' }}
      </p>
      <p v-else>
        处理中 {{ item.online ? item.running : '—' }} · 传输中
        {{ item.online ? item.transferring : '—' }} · 速度
        {{ item.online && item.speed !== null ? (item.speed / 1e6).toFixed(2) + ' MB/s' : '—' }}
        · 有效传输上限 {{ item.online ? (item.concurrency?.effective_limit ?? '待采样') : '—' }}
      </p>
      <div class="actions">
        <button
          v-if="canSelect"
          :disabled="op.busy.value"
          :aria-expanded="pickerId === item.id"
          @click="pickerId = pickerId === item.id ? '' : item.id"
        >
          {{ pickerId === item.id ? '收起任务选择' : item.selected_job ? '切换任务' : '选择任务' }}
        </button>
        <RouterLink
          v-for="[path, label] in [
            ['workbench', '工作台'],
            ['accounts', '账号管理'],
            ['settings', '实例设置'],
            ['deployment', '部署配置'],
          ]"
          :key="path"
          :to="{
            path: '/' + path,
            query: { instance_id: item.id },
            hash:
              path !== 'settings'
                ? ''
                : item.selected_job?.task_type === 'huggingface'
                  ? '#huggingface'
                  : '#youtube',
          }"
          >{{ label }}</RouterLink
        >
      </div>
      <div v-if="pickerId === item.id" :key="item.id" class="download-picker">
        <DownloadTaskPicker
          :id="'download-job-' + item.id"
          :selected="item.selected_job"
          :disabled="op.busy.value || selectionLocked(item)"
          :described-by="'task-note-' + item.id"
          @select="selectTask(item, $event)"
        />
        <p :id="'task-note-' + item.id" class="muted">
          {{ selectionLocked(item) ? '请在下载工作台暂停领取，等当前处理和清理结束后再切换。' : '选择后，在下载工作台启动任务。' }}
        </p>
      </div>
      <p class="muted instance-control-hint">启停、暂停领取和立即停止统一在下载工作台操作。</p>
      <details>
        <summary>实例详情与名称</summary>
        <p>ID：{{ item.id }}<br />主机：{{ item.host }}<br />素材目录：{{ item.directory }}</p>
        <form class="toolbar" @submit.prevent="save(item.id)">
          <label
            >显示名称<input
              :value="names[item.id] ?? item.name"
              maxlength="100"
              :disabled="!editable"
              required
              @input="names[item.id] = ($event.target as HTMLInputElement).value" /></label
          ><button :disabled="!editable || op.busy.value || names[item.id] === undefined">
            保存名称
          </button>
        </form>
      </details>
    </section>
    <p v-if="resource.data.value && !items.length" class="empty">暂无符合条件的实例。</p>
  </main>
</template>
