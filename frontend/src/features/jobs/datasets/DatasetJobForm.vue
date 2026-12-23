<script setup lang="ts">
import { reactive, ref } from 'vue';
import { api } from '../../../api';
import { bootstrap } from '../../../bootstrap';
import { useLeaveGuard } from '../../../composables/leaveGuard';
import TaskStorageEditor from '../storage/TaskStorageEditor.vue';
import { defaultStorage } from '../video/delivery/model';
import { datasetSourceUi } from './sourceFields';
import { datasetBytes, datasetEndpoint, type DatasetJob, type DatasetSource } from './model';

const props = defineProps<{ sourceType: DatasetSource; job?: DatasetJob }>();
const emit = defineEmits<{ saved: [id: string]; queued: [id: string]; busy: [value: boolean] }>();
const job = props.job;
const boot = bootstrap();
const capability = boot.datasetSources[props.sourceType];
const sourceUi = datasetSourceUi[props.sourceType];
const sourceFields = sourceUi.fields ?? [];
const sourceEditable = !job || job.state === 'draft';
const form = reactive({
  customer: job?.customer || '',
  name: job?.name || '',
  storage: {
    ...defaultStorage(boot.taskStorageRoot),
    storage_mode: capability.defaultMode,
    ...job?.storage,
  },
  fields: Object.fromEntries(
    sourceFields.map((field) => [field.name, field.name === 'source' ? job?.source || '' : '']),
  ),
});
const customFields = ref<{
  prepare(fields: {
    name: string;
    customer: string;
    storage: Record<string, unknown>;
  }): Promise<string | undefined>;
}>();
const baseline = ref(JSON.stringify(form));
const busy = ref(false),
  error = ref('');
const preview = ref<{ files: number | null; bytes: number | null }>();
useLeaveGuard(() => ({ dirty: JSON.stringify(form) !== baseline.value, busy: busy.value }));

async function run<T>(operation: () => Promise<T>) {
  if (busy.value) return;
  busy.value = true;
  emit('busy', true);
  error.value = '';
  try {
    return await operation();
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause);
  } finally {
    busy.value = false;
    emit('busy', false);
  }
}

async function checkSource() {
  preview.value = undefined;
  preview.value = await run(() =>
    api.request(datasetEndpoint + '/source', {
      method: 'POST',
      body: { ...form.fields, source_type: props.sourceType },
    }),
  );
}

async function save() {
  const saved = await run(async () => {
    const { fields, ...values } = form;
    // 只有通过表单校验的创建请求才开始上传。取消或上传失败时不提交任务。
    if (!job && props.sourceType === 'links') {
      const accepted = await customFields.value?.prepare({
        name: form.name,
        customer: form.customer,
        storage: form.storage,
      });
      if (accepted) {
        emit('queued', accepted);
      }
      return;
    }
    const body = { ...values, ...fields, source_type: props.sourceType };
    return job
      ? api
          .request(datasetEndpoint + '/' + job.id + '/control', {
            method: 'POST',
            body: { ...body, action: 'configure' },
          })
          .then(() => ({ id: job.id }))
      : api.request<{ id: string }>(datasetEndpoint, { method: 'POST', body });
  });
  if (saved) {
    for (const field of sourceFields.filter((field) => field.secret)) form.fields[field.name] = '';
    baseline.value = JSON.stringify(form);
    emit('saved', saved.id);
  }
}
</script>

<template>
  <form @submit.prevent="save">
    <fieldset :disabled="busy">
      <div class="fields">
        <label class="field"
          >客户 *<input v-model="form.customer" name="customer" required maxlength="200"
        /></label>
        <label class="field"
          >任务名称 *<input v-model="form.name" name="name" required maxlength="100"
        /></label>
      </div>
      <p v-if="sourceUi.hint" class="muted">{{ sourceUi.hint }}</p>
      <label v-for="field in sourceFields" :key="field.name" class="field">
        {{ field.label }}{{ field.required ? ' *' : '' }}
        <input
          v-model="form.fields[field.name]"
          :name="field.name"
          :type="field.secret ? 'password' : 'text'"
          :autocomplete="field.secret ? 'new-password' : undefined"
          :required="field.required"
          :maxlength="field.limit"
          :disabled="field.lockedAfterStart && !sourceEditable"
          :placeholder="field.secret && job ? '留空保留已保存的凭据' : field.placeholder"
          @input="preview = undefined"
        />
      </label>
      <component
        v-if="sourceUi.customFields"
        :is="sourceUi.customFields"
        ref="customFields"
        :job="job"
      />
      <div v-if="sourceEditable && sourceUi.previewLabel" class="actions">
        <button
          type="button"
          :disabled="
            sourceFields.some((field) => field.required && !form.fields[field.name]?.trim())
          "
          @click="checkSource"
        >
          {{ sourceUi.previewLabel }}
        </button>
        <small v-if="preview"
          >约 {{ preview.files?.toLocaleString('zh-CN') ?? '未知' }} 个文件，{{
            datasetBytes(preview.bytes)
          }}</small
        >
      </div>
      <TaskStorageEditor
        v-model="form.storage"
        :dataset-capability="capability"
        :delivery-hint="sourceUi.deliveryHint"
        :destination-locked="!sourceEditable"
      />
      <p class="muted">保存后，在「下载工作台」或「下载实例」为实例选择此任务。</p>
      <p v-if="error" role="alert" class="form-error">{{ error }}</p>
      <button class="primary" type="submit" :disabled="busy">
        {{ busy ? '处理中…' : job ? '保存任务设置' : '创建任务' }}
      </button>
    </fieldset>
  </form>
</template>
