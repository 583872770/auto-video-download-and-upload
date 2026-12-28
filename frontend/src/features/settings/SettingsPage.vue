<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useLeaveGuard } from '../../composables/leaveGuard';
import { ElButton } from 'element-plus';
import { messageBox as ElMessageBox } from '../../composables/dialogs';
import 'element-plus/es/components/button/style/css';
import 'element-plus/es/components/message-box/style/css';
import { bootstrap } from '../../bootstrap';
import { useInstances } from '../../stores/instances';
import { useSettings } from './store';
import { allFields, type Section } from './fields';
import { taskSources } from '../jobs/contracts';
import type { DatasetSource } from '../jobs/datasets/model';
import { validate } from './model';
import ScopePanel from '../../components/ScopePanel.vue';
import YouTubeSettings from './YouTubeSettings.vue';
import YouTubeRotationSettings from './YouTubeRotationSettings.vue';
import DatasetSettings from './DatasetSettings.vue';
import MaintenanceSettings from './MaintenanceSettings.vue';
import DiagnosticsSettings from './DiagnosticsSettings.vue';
const instances = useInstances(),
  settings = useSettings();
const boot = bootstrap(),
  admin = boot.role === 'admin';
const datasetTypes = Object.keys(boot.datasetSources) as DatasetSource[];
const sections: Array<[Section, string, string]> = [
  ['youtube', 'YouTube', '视频下载、轮换与重试'],
  ...datasetTypes.map((source): [Section, string, string] => [
    source,
    taskSources[source],
    source === 'nemo' ? '文件并发与请求间隔' : '文件并发与运行状态',
  ]),
  ['maintenance', '通用资源', '磁盘保护、临时空间与诊断'],
];
const section = ref<Section>('youtube'),
  diagnosticsOpen = ref(false),
  initialized = ref(false);
const route = useRoute(),
  router = useRouter();
const busy = computed(() => settings.loading || settings.saving || instances.loading);
const ready = computed(() => initialized.value && settings.loaded && !instances.error);
const anyDirty = computed(() => ready.value && settings.dirty);
function readHash() {
  const key = route.hash.slice(1);
  diagnosticsOpen.value = key === 'diagnostics';
  section.value = diagnosticsOpen.value
    ? 'maintenance'
    : (sections.find(([id]) => id === key)?.[0] ?? 'youtube');
}
function show(key: Section) {
  section.value = key;
  void router.replace({ path: '/settings', query: route.query, hash: '#' + key });
}
async function confirmDiscard(message: string) {
  try {
    await ElMessageBox.confirm(message, '有未保存的修改', {
      confirmButtonText: '放弃并继续',
      cancelButtonText: '继续编辑',
      type: 'warning',
    });
    return true;
  } catch {
    return false;
  }
}
async function changeInstance(event: Event) {
  const input = event.target as HTMLSelectElement,
    id = input.value;
  input.value = instances.selectedId;
  if (id === instances.selectedId || busy.value) return;
  await router.replace({
    path: route.path,
    query: { ...route.query, instance_id: id },
    hash: route.hash,
  });
}
async function save() {
  if (!admin || !ready.value || busy.value) return;
  const issues = validate(settings.draft);
  settings.issues = Object.fromEntries(issues.map((item) => [item.key, item.message]));
  if (issues.length) {
    const key = issues[0]!.key;
    const dataset = datasetTypes.find(
      (source) => boot.datasetSources[source].concurrencyKey === key,
    );
    show(dataset || allFields.find((field) => field.key === key)?.section || 'youtube');
    await nextTick();
    const element = document.querySelector<HTMLElement>(`[name="${key}"]`);
    let parent = element?.parentElement;
    while (parent) {
      if (parent instanceof HTMLDetailsElement) parent.open = true;
      parent = parent.parentElement;
    }
    element?.focus();
    element?.scrollIntoView({ block: 'center', behavior: 'smooth' });
    return;
  }
  await settings.save();
}
async function discard() {
  if (await confirmDiscard('放弃当前实例所有分类的未保存修改？')) settings.reset();
}
async function initialize() {
  initialized.value = false;
  await instances.load({ updateAddress: false });
  if (instances.error) return;
  await settings.load(true);
  initialized.value = true;
}
async function reload() {
  if (settings.dirty && !(await confirmDiscard('重新读取会放弃当前实例所有分类的未保存修改。')))
    return;
  await settings.load(true);
}
useLeaveGuard(() => ({ dirty: anyDirty.value, busy: busy.value }));
watch(() => route.hash, readHash);
onMounted(() => {
  readHash();
  void initialize();
});
</script>
<template>
  <main class="content" :data-ready="ready">
    <div class="page-heading">
      <div>
        <span class="eyebrow">WORKSPACE SETTINGS</span>
        <h1>实例设置</h1>
        <p>按任务类型管理所选实例的运行策略与资源设置。</p>
      </div>
    </div>
    <ScopePanel
      level="instance"
      :target="instances.name"
      description="下载策略、资源预算和空间维护仅作用于此实例。交付与文件保存在任务中心配置。"
    >
      <label v-if="boot.fleetEnabled" class="instance-picker"
        >切换实例<select
          aria-label="当前实例"
          :value="instances.selectedId"
          :disabled="busy || !instances.items.length"
          @change="changeInstance"
        >
          <option v-for="item in instances.items" :key="item.id" :value="item.id">
            {{ item.name }}{{ item.online ? '' : '（离线）' }}
          </option>
        </select></label
      ><span v-else class="badge">当前实例</span></ScopePanel
    >
    <p v-if="!admin" class="notice">当前角色只有查看权限，修改设置需要管理员登录。</p>
    <p v-if="instances.current && !instances.current.online" class="notice">
      当前实例离线，读取和保存可能失败。请在下载实例中检查连接。
    </p>
    <div v-if="instances.error" class="notice error" role="alert">
      {{ instances.error }} <button type="button" @click="initialize">重试连接</button>
    </div>
    <div class="settings-layout">
      <nav class="settings-nav" aria-label="设置分类">
        <button
          v-for="[id, label, help] in sections"
          :key="id"
          type="button"
          :aria-current="section === id ? 'page' : undefined"
          :class="{ active: section === id }"
          @click="show(id)"
        >
          <strong>{{ label }}</strong
          ><small>{{ help }}</small>
        </button>
      </nav>
      <div class="settings-body">
        <p v-if="settings.loading" role="status" class="notice">
          正在读取「{{ instances.name }}」的设置…
        </p>
        <div v-if="settings.error" class="notice error" role="alert">
          {{ settings.error }}
          <button type="button" :disabled="busy" @click="reload">重新读取</button>
        </div>
        <p v-if="settings.message" class="notice success" role="status">
          {{ settings.message }}
        </p>
        <template v-if="ready">
          <form novalidate @submit.prevent="save">
            <fieldset :disabled="busy || (!admin && section !== 'maintenance')">
              <YouTubeSettings v-if="section === 'youtube'" />
              <DatasetSettings
                v-else-if="section !== 'maintenance'"
                :key="`${section}:${instances.epoch}`"
                :source-type="section"
              />
              <MaintenanceSettings v-else :key="instances.epoch" />
            </fieldset>
          </form>
          <YouTubeRotationSettings
            v-show="section === 'youtube'"
            :key="instances.epoch"
            :active="section === 'youtube'"
            :busy="busy"
          />
          <details
            v-if="section === 'maintenance'"
            class="card"
            :open="diagnosticsOpen"
            @toggle="diagnosticsOpen = ($event.target as HTMLDetailsElement).open"
          >
            <summary>运行诊断</summary>
            <DiagnosticsSettings v-if="diagnosticsOpen" :key="instances.epoch" />
          </details>
        </template>
      </div>
    </div>
  </main>
  <footer class="savebar">
    <div>
      <strong>{{
        anyDirty ? `有 ${settings.changedCount} 项未保存修改` : '下载与资源设置将在此保存'
      }}</strong
      ><small>作用实例：{{ instances.name }} · 节点轮换在对应区块单独保存</small>
    </div>
    <div class="actions">
      <ElButton :disabled="!anyDirty || busy || !admin" @click="discard">放弃修改</ElButton
      ><ElButton
        type="primary"
        :loading="settings.saving"
        :disabled="!anyDirty || busy || !admin"
        @click="save"
        >保存到 {{ instances.name }}</ElButton
      >
    </div>
  </footer>
</template>
