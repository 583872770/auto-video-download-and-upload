<script setup lang="ts">
import { reactive, ref } from 'vue';
import { api } from '../../api';
import { useLeaveGuard } from '../../composables/leaveGuard';
import TaskStorageEditor from './TaskStorageEditor.vue';
import { defaultStorage } from '../delivery/model';
import type { DatasetJob } from './datasets';

const props = defineProps<{ job?: DatasetJob }>();
const emit = defineEmits<{ saved: [id: string]; busy: [value: boolean] }>();
const sourceEditable = !props.job || props.job.state === 'draft';
const form = reactive({
  customer: props.job?.customer || '',
  name: props.job?.name || '',
  nemo_source_type: props.job?.source || 'portal',
  storage: { ...defaultStorage(), storage_mode: 'ks3', ...props.job?.storage },
});
const baseline = ref(JSON.stringify(form));
const busy = ref(false),
  error = ref('');
useLeaveGuard(() => ({ dirty: JSON.stringify(form) !== baseline.value, busy: busy.value }));
async function save() {
  if (busy.value) return;
  busy.value = true;
  emit('busy', true);
  error.value = '';
  try {
    const body = { ...form, source_type: 'nemo' };
    const result = props.job
      ? await api
          .request(`/api/jobs/datasets/${props.job.id}/control`, {
            method: 'POST',
            body: { ...body, action: 'configure' },
          })
          .then(() => ({ id: props.job!.id }))
      : await api.request<{ id: string }>('/api/jobs/datasets', { method: 'POST', body });
    baseline.value = JSON.stringify(form);
    emit('saved', result.id);
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause);
  } finally {
    busy.value = false;
    emit('busy', false);
  }
}
</script>
<template>
  <form @submit.prevent="save">
    <fieldset :disabled="busy">
      <div class="fields">
        <label class="field">客户 *<input v-model="form.customer" required maxlength="200" /></label
        ><label class="field"
          >任务名称 *<input v-model="form.name" required maxlength="100"
        /></label>
      </div>
      <label class="field"
        >数据来源<select v-model="form.nemo_source_type" :disabled="!sourceEditable">
          <option value="portal">NeMO Portal（优先）</option>
          <option value="directory">data.nemoarchive.org（备用）</option>
        </select></label
      >
      <TaskStorageEditor
        v-model="form.storage"
        dataset
        source-type="nemo"
        :destination-locked="!sourceEditable"
      />
      <p class="muted">
        组学数据任务固定交付到金山云 KS3，并按项目、模态、file_id 和文件名组织对象。
      </p>
      <p v-if="error" role="alert" class="form-error">{{ error }}</p>
      <button class="primary" type="submit">
        {{ busy ? '处理中…' : props.job ? '保存任务设置' : '创建任务' }}
      </button>
    </fieldset>
  </form>
</template>
