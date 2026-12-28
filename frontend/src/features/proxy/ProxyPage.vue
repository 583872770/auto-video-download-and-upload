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
}
interface Clash {
  installed: boolean;
  running: boolean;
  selected: string;
  mode: string;
  error: string;
  locked: boolean;
  connection_edit_locked: boolean;
  connection_lock_reason: string;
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
const activeTab = ref<'connection' | 'nodes'>('connection');
const instances = useInstances(),
  resource = useResource<Clash>(),
  op = useOperation();
const editable = bootstrap().role === 'admin';
const modeLabels: Record<string, string> = {
  direct: '直连',
  manual: '手动代理',
  clash: 'Clash 订阅代理',
};
const connection = reactive({ proxy_mode: 'direct', proxy: '' }),
  connectionBaseline = ref('');
const rotation = reactive<Rotation>({ enabled: false, nodes: [] }),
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
  });
  connectionBaseline.value = JSON.stringify(connection);
}
async function changed() {
  resource.clear();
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
    op.message.value = value.message || '操作已提交，状态已刷新。';
    op.message.value = `「${instances.name}」${op.message.value}`;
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
      }) !== expected
    )
      throw new Error('轮换配置尚未读回确认，草稿已保留。');
    rotationBaseline.value = expected;
    op.message.value = '共享节点轮换已保存。';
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
        <p>管理所选实例的全局代理。该实例的各类任务共用此连接设置。</p>
      </div>
      <button :disabled="dirty || op.busy.value" @click="changed">刷新状态</button>
    </div>
    <InstancePicker :disabled="dirty || op.busy.value" @change="changed" />
    <p v-if="op.error.value || resource.error.value" class="notice error" role="alert">
      {{ op.error.value || resource.error.value }}
    </p>
    <p v-if="op.message.value" class="notice" role="status">{{ op.message.value }}</p>
    <template v-if="resource.data.value">
      <section class="connection-summary" aria-label="全局代理状态">
        <div>
          <span class="connection-label">全局连接方式</span>
          <strong>{{ modeLabels[resource.data.value.mode] || resource.data.value.mode }}</strong>
        </div>
        <div v-if="resource.data.value.mode === 'clash'">
          <span class="connection-label">默认节点</span>
          <strong>{{ resource.data.value.selected || '尚未选择' }}</strong>
        </div>
        <div v-if="resource.data.value.mode === 'clash'">
          <span class="connection-label">代理服务</span>
          <strong>{{
            resource.data.value.running
              ? '运行中'
              : resource.data.value.installed
                ? '已安装，未启动'
                : '未安装'
          }}</strong>
        </div>
      </section>
      <nav class="proxy-tabs" aria-label="网络与代理设置">
        <button
          type="button"
          :aria-pressed="activeTab === 'connection'"
          @click="activeTab = 'connection'"
        >
          全局代理
        </button>
        <button type="button" :aria-pressed="activeTab === 'nodes'" @click="activeTab = 'nodes'">
          订阅与节点
        </button>
      </nav>
      <p v-if="resource.data.value.locked" class="notice">
        {{ resource.data.value.connection_lock_reason }}
      </p>
      <form v-show="activeTab === 'connection'" class="card" @submit.prevent="saveConnection">
        <h2>全局连接方式</h2>
        <p class="muted">下载工作台会显示在途任务实际使用的连接和节点。</p>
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
          <button :disabled="!connectionDirty">保存全局代理</button>
        </fieldset>
      </form>
      <section
        v-show="activeTab === 'connection'"
        class="card"
        v-if="resource.data.value.mode === 'clash' || resource.data.value.running"
      >
        <h2>Clash 服务</h2>
        <p v-if="resource.data.value.mode !== 'clash'" class="muted">
          内核仍在运行。当前全局连接使用{{ modeLabels[resource.data.value.mode] }}。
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
      <form v-show="activeTab === 'nodes'" class="card" @submit.prevent="saveSubscription('save')">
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
      <section v-show="activeTab === 'nodes'" class="card">
        <h2>订阅节点</h2>
        <form @submit.prevent="saveRotation">
          <fieldset :disabled="!rotationEditable">
            <div class="toolbar">
              <label class="rotation-toggle">
                <input v-model="rotation.enabled" type="checkbox" role="switch" />启用共享节点轮换
              </label>
              <button
                type="submit"
                :disabled="!rotationDirty || (rotation.enabled && rotation.nodes.length < 2)"
              >
                保存共享轮换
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
            勾选至少两个节点。支持轮换的任务类型共用此列表，各自的规则见实例设置。
          </p>
          <p v-if="rotation.nodes.length">轮换顺序：{{ rotation.nodes.join(' → ') }}</p>
          <RouterLink
            class="text-link"
            :to="{
              path: '/settings',
              query: { instance_id: instances.selectedId || undefined },
              hash: '#youtube',
            }"
            >查看 YouTube 轮换规则 →</RouterLink
          >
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
                  {{ node.name }}{{ node.name === resource.data.value.selected ? '（默认）' : '' }}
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
.connection-summary {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 14px;
  padding: 18px 20px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: #fff;
}
.connection-summary > div {
  display: grid;
  gap: 5px;
}
.connection-label {
  color: var(--muted);
  font-size: 0.85rem;
}
.connection-summary strong {
  overflow-wrap: anywhere;
}
.proxy-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 16px 0;
  border-bottom: 1px solid var(--line);
}
.proxy-tabs button[aria-pressed='true'] {
  color: var(--accent);
  border-color: var(--accent);
}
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
