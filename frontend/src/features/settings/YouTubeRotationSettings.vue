<script setup lang="ts">
import { computed, reactive, ref } from 'vue';
import { api } from '../../api';
import { bootstrap } from '../../bootstrap';
import { useLeaveGuard } from '../../composables/leaveGuard';
import { useOperation } from '../../composables/operation';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import { useInstances } from '../../stores/instances';

interface RotationStatus {
  mode: string;
  enabled: boolean;
  locked: boolean;
  lock_reason: string;
  every: number;
  count_failures: boolean;
  workers: Array<{ slot: number; completed: number; next_node: string }>;
}

const props = defineProps<{ active: boolean; busy: boolean }>();
const instances = useInstances();
const resource = useResource<RotationStatus>();
const op = useOperation();
const admin = bootstrap().role === 'admin';
const draft = reactive({ every: 1, count_failures: true });
const baseline = ref<typeof draft>();
const progressOpen = ref(false);
const enabled = computed(
  () => resource.data.value?.mode === 'clash' && resource.data.value.enabled,
);
const dirty = computed(
  () =>
    !!baseline.value &&
    (draft.every !== baseline.value.every ||
      draft.count_failures !== baseline.value.count_failures),
);
const valid = computed(
  () => Number.isInteger(draft.every) && draft.every >= 1 && draft.every <= 1000,
);
const proxyLink = computed(() => ({
  path: '/proxy',
  query: { instance_id: instances.selectedId || undefined },
}));
useLeaveGuard(() => ({ dirty: dirty.value, busy: op.busy.value }));

function reset() {
  const saved = resource.data.value;
  if (!saved) return;
  baseline.value = { every: saved.every, count_failures: saved.count_failures };
  Object.assign(draft, baseline.value);
}

async function refresh(signal?: AbortSignal) {
  const scope = instances.scope();
  const loaded = await resource.load(
    (s) =>
      api.request(progressOpen.value ? '/api/clash/rotation?progress=1' : '/api/clash/rotation', {
        scope,
        signal: s,
        cache: 'no-store',
      }),
    signal,
  );
  if (loaded && !dirty.value) reset();
  return loaded;
}

async function save() {
  await op.run(async () => {
    const expected = { ...draft };
    await api.request('/api/clash/rotation', {
      method: 'POST',
      scope: instances.scope(),
      body: expected,
    });
    if (
      !(await refresh()) ||
      resource.data.value?.every !== expected.every ||
      resource.data.value.count_failures !== expected.count_failures
    )
      throw new Error('尚未确认轮换规则已保存，已保留当前修改。');
    reset();
    op.message.value = 'YouTube 轮换规则已保存。';
  });
}

const { refresh: reload } = usePolling(
  computed(() => props.active && !op.busy.value),
  refresh,
  10000,
);
function toggleProgress(event: Event) {
  progressOpen.value = (event.target as HTMLDetailsElement).open;
  if (progressOpen.value) void refresh();
}
</script>

<template>
  <section class="card" aria-label="YouTube 节点轮换">
    <h2>YouTube 节点轮换</h2>
    <p class="muted">
      每个下载进程独立计数，到达设定数量后为下一条视频选择节点。轮换规则随当前订阅保存。
    </p>
    <p v-if="!resource.data.value && !resource.error.value" class="muted">正在读取轮换规则…</p>
    <div v-if="resource.error.value || op.error.value" class="notice error" role="alert">
      {{ op.error.value || resource.error.value }}
      <button v-if="resource.error.value" type="button" :disabled="op.busy.value" @click="reload">
        重试读取
      </button>
    </div>
    <p v-if="op.message.value" class="notice success" role="status">{{ op.message.value }}</p>
    <p v-if="resource.data.value && !enabled" class="muted">
      当前实例尚未启用 Clash 共享节点轮换，规则暂不生效。
    </p>
    <p v-if="resource.data.value?.locked" class="muted">{{ resource.data.value.lock_reason }}</p>
    <form v-if="resource.data.value" @submit.prevent="save">
      <fieldset
        :disabled="
          !admin ||
          props.busy ||
          op.busy.value ||
          resource.data.value.locked ||
          !!resource.error.value
        "
      >
        <div class="fields">
          <label class="field">
            每处理视频数
            <input v-model.number="draft.every" type="number" min="1" max="1000" required />
          </label>
          <label> <input v-model="draft.count_failures" type="checkbox" />失败任务计入次数 </label>
        </div>
        <div class="actions">
          <button :disabled="!dirty || !valid" type="submit">保存 YouTube 轮换规则</button>
          <button v-if="dirty" type="button" @click="reset">放弃轮换修改</button>
        </div>
      </fieldset>
    </form>
    <RouterLink class="text-link" :to="proxyLink">管理全局代理和共享轮换节点 →</RouterLink>
    <details v-if="enabled" @toggle="toggleProgress">
      <summary>查看各进程的轮换进度</summary>
      <ul v-if="progressOpen && resource.data.value?.workers.length">
        <li v-for="worker in resource.data.value.workers" :key="worker.slot">
          进程 {{ worker.slot + 1 }} · 已处理 {{ worker.completed }} · 计划节点
          {{ worker.next_node }}
        </li>
      </ul>
      <p v-if="progressOpen" class="muted">当前任务的实际节点以下载工作台为准。</p>
    </details>
  </section>
</template>
