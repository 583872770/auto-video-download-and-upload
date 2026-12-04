<script setup lang="ts">
import { computed, ref } from 'vue';
import { api } from '../../api';
import WorkspaceDialog from '../../components/WorkspaceDialog.vue';
import { useOperation } from '../../composables/operation';
import { useLeaveGuard } from '../../composables/leaveGuard';
import { base, type Account, type Node } from './contracts';
import type { ConsoleConfig } from '../../generated/config';
const props = defineProps<{ items: Account[]; nodes: Node[]; mode: 'join' | 'remove' }>();
const emit = defineEmits<{ close: []; changed: [] }>();
const selected = [...props.items],
  op = useOperation();
useLeaveGuard(() => ({ dirty: false, busy: op.busy.value }));
const results = ref<Array<{ id: string; name: string; message: string; ok: boolean }>>([]);
const finished = ref(false);
const groups = computed(() => {
  const byInstance = new Map<string, Account[]>();
  for (const row of selected) {
    const target = row.instance_id || '';
    const rows = byInstance.get(target) || [];
    rows.push(row);
    byInstance.set(target, rows);
  }
  return Array.from(byInstance, ([target, rows]) => ({
    target,
    rows,
    name: props.nodes.find((node) => node.id === target)?.name || target || '尚未分配实例',
  }));
});
const instanceCount = computed(() => groups.value.filter((group) => group.target).length);
async function save() {
  await op.run(async () => {
    results.value = [];
    const { items } = await api.request<{
      items: Array<Pick<Account, 'id' | 'version' | 'instance_id'>>;
    }>(base + '/choices');
    const currentAccounts = new Map(items.map((item) => [item.id, item]));
    for (const { target, name, rows } of groups.value) {
      if (!target) continue;
      try {
        const scope = { id: target, epoch: 0, isCurrent: () => true };
        // One metadata read fences all selections without one request per account.
        const profiles: string[] = [];
        for (const row of rows) {
          const item = currentAccounts.get(row.id);
          if (!item || item.version !== row.version || item.instance_id !== target)
            throw new Error('账号资料已变化，请刷新清单后重新选择。');
          if (props.mode === 'join' && !row.cookies.length)
            throw new Error('所选账号中有尚未登录的账号，请先登录后再加入下载。');
          profiles.push(...row.cookies.map((cookie) => cookie.id));
        }
        const { config } = await api.request<{ config: ConsoleConfig }>('/api/config', { scope });
        const before = config.youtube_cookie_pool;
        const ids =
          props.mode === 'join'
            ? [...new Set([...before, ...profiles])]
            : before.filter((id) => !profiles.includes(id));
        const body: Record<string, unknown> = { youtube_cookie_pool: ids };
        await api.request('/api/config', { method: 'PUT', scope, body });
        const { config: saved } = await api.request<{ config: ConsoleConfig }>('/api/config', {
          scope,
        });
        if (JSON.stringify(saved.youtube_cookie_pool) !== JSON.stringify(ids))
          throw new Error('保存结果尚未确认，请刷新清单核对。');
        results.value.push({
          id: target,
          name,
          ok: true,
          message: `已${props.mode === 'join' ? '加入' : '移出'}；该实例现有 ${ids.length} 个池内账号。`,
        });
      } catch (error) {
        results.value.push({
          id: target,
          name,
          ok: false,
          message: error instanceof Error ? error.message : String(error),
        });
      }
    }
    for (const row of selected.filter((item) => !item.instance_id))
      results.value.push({
        id: row.id,
        name: row.email,
        ok: false,
        message: '尚未分配实例，请先分配并登录。',
      });
    finished.value = true;
    emit('changed');
  });
}
</script>
<template>
  <WorkspaceDialog
    :open="true"
    :title="mode === 'join' ? '加入下载' : '移出下载'"
    :busy="op.busy.value"
    @close="emit('close')"
  >
    <p>已选择 {{ selected.length }} 个账号，涉及 {{ instanceCount }} 个实例。</p>
    <p class="muted">
      {{
        mode === 'join'
          ? '将账号加入各自所属实例的下载账号池，保留其他成员。账号需先完成登录，单个账号也可以加入。'
          : '从各自所属实例移出所选账号，不删除账号资料或登录凭据。'
      }}账号冷却与运行记录均保留。
    </p>
    <div v-if="!finished" class="participation-review" aria-label="待确认账号清单">
      <section v-for="group in groups" :key="group.target">
        <strong>{{ group.name }} · {{ group.rows.length }} 个账号</strong>
        <ul>
          <li v-for="row in group.rows" :key="row.id">
            {{ row.email }}<span v-if="row.disabled_at">（已封禁，不会领取新任务）</span>
          </li>
        </ul>
      </section>
    </div>
    <p v-if="op.error.value" class="notice error" role="alert">{{ op.error.value }}</p>
    <p v-if="op.busy.value" role="status">正在逐实例保存，请等待结果…</p>
    <article
      v-for="result in results"
      :key="result.id"
      class="notice"
      :class="{ error: !result.ok }"
    >
      <strong>{{ result.name }}</strong>
      <p>{{ result.message }}</p>
    </article>
    <div class="actions">
      <button :disabled="op.busy.value" @click="emit('close')">关闭</button
      ><button v-if="!finished" class="primary" :disabled="op.busy.value" @click="save">
        确认{{ mode === 'join' ? '加入' : '移出' }}
      </button>
    </div>
  </WorkspaceDialog>
</template>
<style scoped>
.participation-review {
  max-height: min(38vh, 340px);
  overflow: auto;
  overflow-wrap: anywhere;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
}
.participation-review ul {
  margin: 6px 0 12px;
  padding-inline-start: 24px;
}
</style>
