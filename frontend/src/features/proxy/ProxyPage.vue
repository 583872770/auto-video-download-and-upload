<script setup lang="ts">
import { computed, reactive, ref } from 'vue';
import { api } from '../../api';
import { bootstrap } from '../../bootstrap';
import InstancePicker from '../../components/InstancePicker.vue';
import { useInstances } from '../../stores/instances';
import { useResource } from '../../composables/resource';
import { useOperation } from '../../composables/operation';
import { usePolling } from '../../composables/polling';
import { useLeaveGuard } from '../../composables/leaveGuard';
import { confirmAction } from '../../composables/dialogs';
interface Rotation {
  enabled: boolean;
  nodes: string[];
  every: number;
  count_failures: boolean;
  completed?: number;
  remaining?: number;
  next_node?: string;
  workers?: Array<{ slot: number; completed: number; next_node: string }>;
}
interface Clash {
  installed: boolean;
  running: boolean;
  selected: string;
  proxy_url: string;
  mode: string;
  error: string;
  locked: boolean;
  connection_edit_locked: boolean;
  connection_lock_reason: string;
  probe_sources: Array<{ id: string; name: string }>;
  subscription_locked: boolean;
  rotation_locked: boolean;
  rotation_lock_reason: string;
  subscriptions: Array<{
    id: string;
    name: string;
    host: string;
    node_count: number;
    updated_at: string;
  }>;
  active_subscription_id: string;
  nodes: Array<{
    name: string;
    type: string;
    delay: number | null;
    delay_checked_at: string | null;
    cooling_until: number;
  }>;
  notices: string[];
  testing: { running: boolean; total?: number; done?: number };
  rotation: Rotation;
}
const instances = useInstances(),
  resource = useResource<Clash>(),
  op = useOperation();
const editable = bootstrap().role === 'admin';
const modeLabels: Record<string, string> = {
  direct: '直连',
  manual: '手动代理',
  clash: 'Clash 订阅代理',
};
interface ProbeResult {
  mode: string;
  node: string | null;
  status?: number;
  ms?: number;
  message: string;
}
const probes = ref<Record<string, ProbeResult>>({});
const connection = reactive({ proxy_mode: 'direct', proxy: '', youtube_source_address: '' }),
  connectionBaseline = ref('');
const rotation = reactive<Rotation>({ enabled: false, nodes: [], every: 1, count_failures: true }),
  rotationBaseline = ref('');
const subscription = reactive({ id: '', name: '', url: '' }),
  subscriptionBaseline = ref(JSON.stringify(subscription));
const query = ref(''),
  sort = ref('original');
const connectionDirty = computed(
  () => JSON.stringify(connection) !== connectionBaseline.value && !!connectionBaseline.value,
);
const rotationDirty = computed(
  () => JSON.stringify(rotation) !== rotationBaseline.value && !!rotationBaseline.value,
);
const rotationEditable = computed(
  () => editable && !op.busy.value && !resource.data.value?.rotation_locked,
);
const subscriptionDirty = computed(
  () => JSON.stringify(subscription) !== subscriptionBaseline.value,
);
const dirty = computed(
  () => connectionDirty.value || rotationDirty.value || subscriptionDirty.value,
);
useLeaveGuard(() => ({ dirty: dirty.value, busy: op.busy.value }));
const nodes = computed(() => {
  const values = (resource.data.value?.nodes || []).filter((n) =>
    (n.name + ' ' + n.type).toLowerCase().includes(query.value.toLowerCase()),
  );
  return sort.value === 'delay'
    ? values.sort((a, b) => (a.delay ?? Number.MAX_VALUE) - (b.delay ?? Number.MAX_VALUE))
    : sort.value === 'name'
      ? values.sort((a, b) => a.name.localeCompare(b.name))
      : values;
});
function choose() {
  const item = resource.data.value?.subscriptions.find((s) => s.id === subscription.id);
  subscription.name = item?.name || '';
  subscription.url = '';
  subscriptionBaseline.value = JSON.stringify(subscription);
}
async function refresh(signal?: AbortSignal) {
  const scope = instances.scope();
  await resource.load((s) => api.request('/api/clash', { scope, signal: s }), signal);
  if (!rotationDirty.value) resetRotation();
}
function resetRotation() {
  const saved = resource.data.value?.rotation;
  if (!saved) return;
  Object.assign(rotation, {
    enabled: saved.enabled,
    nodes: [...saved.nodes],
    every: saved.every,
    count_failures: saved.count_failures,
  });
  rotationBaseline.value = JSON.stringify(rotation);
}
async function loadConnection() {
  const response = await api.request<{ config: typeof connection }>('/api/config', {
    scope: instances.scope(),
  });
  Object.assign(connection, {
    proxy_mode: response.config.proxy_mode,
    proxy: response.config.proxy || '',
    youtube_source_address: response.config.youtube_source_address || '',
  });
  connectionBaseline.value = JSON.stringify(connection);
}
async function changed() {
  resource.clear();
  probes.value = {};
  connectionBaseline.value = '';
  rotationBaseline.value = '';
  Object.assign(subscription, { id: '', name: '', url: '' });
  subscriptionBaseline.value = JSON.stringify(subscription);
  await op.run(async () => {
    await Promise.all([refresh(), loadConnection()]);
  });
}
async function action(path: string, body: unknown = {}) {
  await op.run(async () => {
    const value = await api.request<{ message?: string }>(path, {
      method: 'POST',
      body,
      scope: instances.scope(),
    });
    await refresh();
    if (resource.error.value) throw new Error('操作已提交，读取状态失败，请刷新核对。');
    if (path === '/api/clash/select' || path === '/api/clash/stop') probes.value = {};
    op.message.value = value.message || '操作已提交，状态已刷新。';
    op.message.value = `「${instances.name}」${op.message.value}`;
  });
}
function probeResult(source: string) {
  const result = probes.value[source];
  if (!result) return '待检测';
  return [
    result.message,
    result.status && 'HTTP ' + result.status,
    result.ms == null ? '' : result.ms + ' ms',
    result.node || modeLabels[result.mode],
  ]
    .filter(Boolean)
    .join(' · ');
}
async function runProbe(source: string) {
  await op.run(async () => {
    delete probes.value[source];
    probes.value[source] = await api.request<ProbeResult>('/api/network/test', {
      method: 'POST',
      body: { source },
      scope: instances.scope(),
    });
  });
}
async function saveConnection() {
  await op.run(async () => {
    const expected = { ...connection };
    await api.request('/api/config', { method: 'PUT', body: expected, scope: instances.scope() });
    const saved = await api.request<{ config: typeof connection }>('/api/config', {
      scope: instances.scope(),
    });
    if (
      Object.entries(expected).some(
        ([key, value]) =>
          String(saved.config[key as keyof typeof connection] ?? '') !== String(value),
      )
    )
      throw new Error('连接配置尚未读回确认，草稿已保留。');
    connectionBaseline.value = JSON.stringify(connection);
    probes.value = {};
    await refresh();
    op.message.value = '连接配置已保存，后续任务使用新配置。';
  });
}
async function saveSubscription(actionName: string) {
  await op.run(async () => {
    if (actionName === 'delete' && !(await confirmAction(`删除订阅「${subscription.name}」？`)))
      return;
    const value = await api.request<{ message: string; saved_subscription_id?: string }>(
      '/api/clash/subscription',
      {
        method: 'POST',
        scope: instances.scope(),
        body:
          actionName === 'save'
            ? { ...subscription, action: actionName }
            : { id: subscription.id, action: actionName },
      },
    );
    subscription.url = '';
    probes.value = {};
    await loadConnection();
    await refresh();
    if (resource.error.value) throw new Error('订阅操作已提交，状态读取失败，请刷新核对。');
    if (actionName === 'delete') subscription.id = '';
    else if (value.saved_subscription_id) subscription.id = value.saved_subscription_id;
    choose();
    op.message.value = value.message;
  });
}
async function saveRotation() {
  await op.run(async () => {
    const expected = JSON.stringify(rotation);
    await api.request('/api/clash/rotation', {
      method: 'POST',
      body: { ...rotation },
      scope: instances.scope(),
    });
    await refresh();
    const r = resource.data.value?.rotation;
    if (
      resource.error.value ||
      !r ||
      JSON.stringify({
        enabled: r.enabled,
        nodes: r.nodes,
        every: r.every,
        count_failures: r.count_failures,
      }) !== expected
    )
      throw new Error('轮换配置尚未读回确认，草稿已保留。');
    rotationBaseline.value = expected;
    op.message.value = '自动轮换配置已保存。';
  });
}
usePolling(
  computed(() => !!connectionBaseline.value && !op.busy.value),
  refresh,
  5000,
);
</script>
<template>
  <main class="content">
    <div class="page-heading">
      <div>
        <span class="eyebrow">NETWORK & PROXY</span>
        <h1>网络与代理</h1>
        <p>为所选实例配置网络出口并检查源站连通性。</p>
      </div>
      <button :disabled="dirty || op.busy.value" @click="changed">刷新状态</button>
    </div>
    <InstancePicker :disabled="dirty || op.busy.value" @change="changed" />
    <p v-if="op.error.value || resource.error.value" class="notice error" role="alert">
      {{ op.error.value || resource.error.value }}
    </p>
    <p v-if="op.message.value" class="notice" role="status">{{ op.message.value }}</p>
    <template v-if="resource.data.value">
      <p v-if="resource.data.value.locked" class="notice">
        {{ resource.data.value.connection_lock_reason }}
      </p>
      <form class="card" @submit.prevent="saveConnection">
        <h2>实例连接</h2>
        <p>当前使用 {{ modeLabels[resource.data.value.mode] || resource.data.value.mode }}</p>
        <p class="muted">本实例所有任务的来源读取、文件下载和云端交付共用此配置。</p>
        <fieldset
          :disabled="!editable || op.busy.value || resource.data.value.connection_edit_locked"
        >
          <div class="form-grid">
            <label>
              连接方式
              <select v-model="connection.proxy_mode" aria-label="连接方式">
                <option value="direct">直连</option>
                <option value="manual">手动代理</option>
                <option value="clash">Clash 订阅代理</option>
              </select>
            </label>
            <label v-if="connection.proxy_mode === 'manual'">
              手动代理地址
              <input
                v-model.trim="connection.proxy"
                placeholder="http://127.0.0.1:7890"
                autocomplete="off"
                required
              />
            </label>
          </div>
          <details v-if="connection.proxy_mode === 'direct'">
            <summary>YouTube 直连设置</summary>
            <label>
              本地出口 IP
              <input
                v-model.trim="connection.youtube_source_address"
                placeholder="留空自动选择，:: 仅使用 IPv6"
              />
            </label>
            <p class="muted">用于 YouTube 登录检测和下载。</p>
          </details>
          <button :disabled="!connectionDirty">保存连接</button>
        </fieldset>
      </form>
      <section class="card">
        <h2>来源连通性</h2>
        <p class="muted">使用本实例已保存的连接做短请求，结果反映本次源站访问。</p>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>任务来源</th>
                <th>检测结果</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="source in resource.data.value.probe_sources" :key="source.id">
                <td>{{ source.name }}</td>
                <td aria-live="polite">{{ probeResult(source.id) }}</td>
                <td>
                  <button
                    :disabled="!editable || op.busy.value || connectionDirty"
                    @click="runProbe(source.id)"
                  >
                    检测
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
      <section class="card">
        <h2>Clash 代理</h2>
        <p>
          {{
            resource.data.value.mode === 'clash' ? '当前实例使用 Clash' : '当前实例使用其他连接方式'
          }}
          ·
          {{
            resource.data.value.running
              ? '内核运行中'
              : resource.data.value.installed
                ? '内核未启动'
                : '内核未安装'
          }}
          · 节点 {{ resource.data.value.selected || '未选择' }}
        </p>
        <p v-if="resource.data.value.error" class="notice error">{{ resource.data.value.error }}</p>
        <div class="actions">
          <button
            :disabled="
              !editable ||
              op.busy.value ||
              resource.data.value.locked ||
              resource.data.value.running
            "
            @click="action('/api/clash/start')"
          >
            启动内核
          </button>
          <button
            :disabled="
              !editable ||
              op.busy.value ||
              resource.data.value.locked ||
              !resource.data.value.running
            "
            @click="action('/api/clash/stop')"
          >
            停止内核
          </button>
        </div>
      </section>
      <form class="card" @submit.prevent="saveSubscription('save')">
        <h2>订阅管理</h2>
        <fieldset
          :disabled="
            !editable ||
            op.busy.value ||
            connectionDirty ||
            rotationDirty ||
            resource.data.value.subscription_locked
          "
        >
          <label
            >已保存订阅<select
              v-model="subscription.id"
              :disabled="!editable || subscriptionDirty"
              @change="choose"
            >
              <option value="">＋ 新增订阅</option>
              <option
                v-for="item in resource.data.value.subscriptions"
                :key="item.id"
                :value="item.id"
              >
                {{ item.name
                }}{{
                  item.id === resource.data.value.active_subscription_id ? '（当前使用）' : ''
                }}
                · {{ item.host }} · {{ item.node_count }} 节点
              </option>
            </select></label
          >
          <div class="form-grid">
            <label>订阅名称<input v-model="subscription.name" required maxlength="80" /></label
            ><label
              >订阅链接<input
                v-model="subscription.url"
                type="password"
                autocomplete="new-password"
                :required="!subscription.id"
                maxlength="8192"
                placeholder="已有订阅留空更新原链接"
            /></label>
          </div>
          <p class="muted">链接保存在当前实例，保存后不回显。首个订阅自动启用。</p>
          <div class="actions">
            <button>保存 / 更新订阅</button
            ><button
              type="button"
              :disabled="
                !editable ||
                !subscription.id ||
                subscriptionDirty ||
                subscription.id === resource.data.value.active_subscription_id
              "
              @click="saveSubscription('switch')"
            >
              切换到此订阅</button
            ><button
              type="button"
              :disabled="
                !editable ||
                !subscription.id ||
                subscriptionDirty ||
                subscription.id === resource.data.value.active_subscription_id
              "
              @click="saveSubscription('delete')"
            >
              删除订阅</button
            ><button v-if="subscriptionDirty" type="button" @click="choose">放弃订阅修改</button>
          </div>
        </fieldset>
        <p v-for="notice in resource.data.value.notices" :key="notice">{{ notice }}</p>
      </form>
      <section class="card">
        <h2>订阅节点</h2>
        <form @submit.prevent="saveRotation">
          <fieldset :disabled="!rotationEditable">
            <div class="toolbar">
              <label class="rotation-toggle">
                <input v-model="rotation.enabled" type="checkbox" role="switch" />自动轮换
              </label>
              <template v-if="rotation.enabled">
                <label>
                  YouTube 每处理视频数
                  <input
                    v-model.number="rotation.every"
                    type="number"
                    min="1"
                    max="1000"
                    required
                  />
                </label>
                <label>
                  <input v-model="rotation.count_failures" type="checkbox" />YouTube
                  失败任务计入次数
                </label>
              </template>
              <button
                type="submit"
                :disabled="!rotationDirty || (rotation.enabled && rotation.nodes.length < 2)"
              >
                保存轮换配置
              </button>
            </div>
          </fieldset>
          <button
            v-if="rotationDirty"
            type="button"
            :disabled="op.busy.value"
            @click="resetRotation"
          >
            放弃轮换修改
          </button>
        </form>
        <p v-if="resource.data.value.rotation_locked" class="muted">
          {{ resource.data.value.rotation_lock_reason }}
        </p>
        <template v-if="rotation.enabled">
          <p class="muted">
            在下方勾选至少两个节点。YouTube 按视频数轮换。组学数据遇到 HTTP 429
            时等在途请求退出后切换节点，并遵守源站冷却时间。
          </p>
          <p v-if="rotation.nodes.length">轮换顺序：{{ rotation.nodes.join(' → ') }}</p>
          <p v-for="worker in resource.data.value.rotation.workers" :key="worker.slot">
            进程 {{ worker.slot + 1 }}：已处理 {{ worker.completed }}，下一节点
            {{ worker.next_node }}
          </p>
        </template>
        <div class="toolbar">
          <input
            v-model="query"
            type="search"
            aria-label="搜索节点"
            placeholder="节点名称 / 协议"
          /><select v-model="sort" aria-label="节点排序">
            <option value="original">订阅顺序</option>
            <option value="delay">延迟从低到高</option>
            <option value="name">名称排序</option></select
          ><button
            :disabled="!editable || op.busy.value || resource.data.value.testing.running"
            @click="action('/api/clash/delay')"
          >
            全部测速
          </button>
        </div>
        <p v-if="resource.data.value.testing.running" role="status">
          测速中
          {{ resource.data.value.testing.done ?? 0 }} /
          {{ resource.data.value.testing.total }}
        </p>
        <p class="muted">延迟测试不切换当前节点，结果不代表下载速度。</p>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th v-if="rotation.enabled" scope="col">参与轮换</th>
                <th>节点</th>
                <th>协议</th>
                <th>延迟 / 冷却</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="node in nodes" :key="node.name">
                <td v-if="rotation.enabled">
                  <input
                    v-model="rotation.nodes"
                    type="checkbox"
                    :aria-label="`${node.name} 参与轮换`"
                    :value="node.name"
                    :disabled="!rotationEditable"
                  />
                </td>
                <td>
                  {{ node.name }}{{ node.name === resource.data.value.selected ? '（当前）' : '' }}
                </td>
                <td>{{ node.type }}</td>
                <td>
                  {{
                    node.delay === null
                      ? node.delay_checked_at
                        ? '超时'
                        : '未测'
                      : node.delay + ' ms'
                  }}<small v-if="node.cooling_until > Date.now() / 1000" class="cell-note"
                    >冷却到 {{ new Date(node.cooling_until * 1000).toLocaleString('zh-CN') }}</small
                  >
                </td>
                <td>
                  <button
                    :disabled="
                      !editable || op.busy.value || resource.data.value.locked || rotationDirty
                    "
                    @click="action('/api/clash/select', { name: node.name })"
                  >
                    使用节点</button
                  ><button
                    :disabled="!editable || op.busy.value || resource.data.value.testing.running"
                    @click="action('/api/clash/delay', { name: node.name })"
                  >
                    测速
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </main>
</template>

<style scoped>
.toolbar > .rotation-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.rotation-toggle input {
  appearance: none;
  display: inline-flex;
  align-items: center;
  width: 36px;
  height: 20px;
  min-height: 0;
  padding: 2px;
  margin: 0;
  border: 1px solid transparent;
  border-radius: 20px;
  background: var(--muted);
}
.rotation-toggle input::before {
  content: '';
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: white;
}
.rotation-toggle input:checked {
  justify-content: flex-end;
  background: var(--accent);
}
.rotation-toggle input:disabled {
  opacity: 0.6;
}
</style>
