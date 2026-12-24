<script setup lang="ts">
import { computed, ref } from 'vue';
import { RouterLink, useRouter } from 'vue-router';
import ScopePanel from '../../components/ScopePanel.vue';
import AppIcon from '../../components/AppIcon.vue';
import UnifiedTaskList from './UnifiedTaskList.vue';
import LinkImportPanel from './LinkImportPanel.vue';
import WorkspaceDialog from '../../components/WorkspaceDialog.vue';
import SystemNotice from '../../components/SystemNotice.vue';
import { bootstrap } from '../../bootstrap';
import { confirmNavigation } from '../../composables/leaveGuard';
import { api } from '../../api';
import { usePolling } from '../../composables/polling';
import { useResource } from '../../composables/resource';
import { formatGB, taskSources, type JobSummary } from './contracts';
import { taskSourceUi, type TaskSource } from './taskSourceUi';
import { useJobList } from './store';

const router = useRouter();
const editable = bootstrap().role !== 'viewer';
const administrator = !bootstrap().role || bootstrap().role === 'admin';
const availableSources = (Object.keys(taskSourceUi) as TaskSource[]).filter(
  (source) => administrator || !taskSourceUi[source].adminOnly,
);
const creating = ref(false);
const formBusy = ref(false);
const newType = ref<TaskSource>('youtube');
const sourceUi = computed(() => taskSourceUi[newType.value]);
const summary = useResource<JobSummary>();
const jobList = useJobList();

usePolling(
  computed(() => !creating.value),
  (signal) =>
    summary.load(
      (requestSignal) => api.request('/api/jobs/summary', { signal: requestSignal }),
      signal,
    ),
  5000,
);
function openCreate() {
  newType.value = 'youtube';
  creating.value = true;
}
function queued() {
  creating.value = false;
  jobList.$patch({ query: '', lifecycle: 'active', cursor: null, history: [] });
}
async function created(id: string) {
  creating.value = false;
  const tab = sourceUi.value.afterCreateTab;
  jobList.$patch({ query: '', lifecycle: 'active', cursor: null, history: [] });
  await router.push({
    name: 'job',
    params: { id },
    query: { ...(tab ? { tab } : {}), created: '1' },
  });
}
async function changeNewType(event: Event) {
  const select = event.target as HTMLSelectElement;
  const type = select.value as TaskSource;
  select.value = newType.value;
  if (availableSources.includes(type) && type !== newType.value && (await confirmNavigation()))
    newType.value = type;
}
function closeCreate() {
  if (!formBusy.value) creating.value = false;
}
</script>

<template>
  <main class="content" id="center-view">
    <div class="page-heading">
      <div>
        <span class="eyebrow">CUSTOMER JOBS</span>
        <h1>任务中心</h1>
        <p>管理客户任务，进入任务详情查看下载清单和交付结果。</p>
      </div>
      <div class="actions">
        <RouterLink class="text-link" to="/workbench">下载工作台 ↗</RouterLink
        ><button id="new-task" class="primary" :disabled="!editable" @click="openCreate">
          <AppIcon name="plus" />新增任务
        </button>
      </div>
    </div>
    <p v-if="!editable" class="notice">当前角色只有查看权限。</p>
    <ScopePanel
      level="global"
      purpose="view"
      target="全部客户任务"
      description="任务按下载来源统一列出，下载来源只用于标识任务类型。"
    />
    <SystemNotice />
    <LinkImportPanel v-if="administrator" />
    <div class="summary-grid" id="center-cards">
      <div class="card">
        <small>有效 YouTube 任务</small><strong>{{ summary.data.value?.total ?? '—' }}</strong
        ><small>未归档任务</small>
      </div>
      <div class="card">
        <small>YouTube 执行中</small><strong>{{ summary.data.value?.running ?? '—' }}</strong
        ><small>按实例独立执行</small>
      </div>
      <div class="card">
        <small>YouTube 累计交付</small
        ><strong>{{
          summary.data.value ? formatGB(summary.data.value.file_bytes_exact) : '—'
        }}</strong
        ><small>含归档与删除任务的历史交付</small>
      </div>
      <div class="card">
        <small>预计费用合计</small
        ><strong>{{ summary.data.value ? '¥ ' + summary.data.value.amount : '—' }}</strong
        ><small>单价待设置 {{ summary.data.value?.unset ?? '—' }} 单</small>
      </div>
    </div>
    <p v-if="summary.error.value" role="alert" class="form-error">
      汇总读取失败：{{ summary.error.value }}
    </p>
    <UnifiedTaskList :suspended="creating" />
    <WorkspaceDialog
      v-if="creating"
      id="editor"
      :open="true"
      title="新增任务"
      :busy="formBusy"
      :before-close="confirmNavigation"
      @close="closeCreate"
    >
      <label class="field"
        >任务类型
        <select aria-label="任务类型" :value="newType" :disabled="formBusy" @change="changeNewType">
          <option v-for="source in availableSources" :key="source" :value="source">
            {{ taskSources[source] }}
          </option>
        </select>
      </label>
      <p>{{ sourceUi.createHint }}</p>
      <component
        :is="sourceUi.form"
        :key="newType"
        v-bind="newType === 'youtube' ? {} : { sourceType: newType }"
        @saved="created"
        @queued="queued"
        @busy="formBusy = $event"
      />
    </WorkspaceDialog>
  </main>
</template>
