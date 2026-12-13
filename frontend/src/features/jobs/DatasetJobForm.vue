<script setup lang="ts">
import { reactive, ref } from 'vue';
import { api } from '../../api';
import { bootstrap } from '../../bootstrap';
import { useLeaveGuard } from '../../composables/leaveGuard';
import TaskStorageEditor from './TaskStorageEditor.vue';
import { defaultStorage } from '../delivery/model';
import { datasetBytes, datasetEndpoint, type DatasetJob } from './datasets';

const props = defineProps<{ job?: DatasetJob }>();
const emit = defineEmits<{ saved: [id: string]; busy: [value: boolean] }>();
const job = props.job;
const sourceEditable = !job || job.state === 'draft';
const form = reactive({
  customer: job?.customer || '',
  name: job?.name || '',
  source: job?.source || '',
  storage: { ...defaultStorage(bootstrap().taskStorageRoot), ...job?.storage },
  hf_token: '',
});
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
      body: { source: form.source, hf_token: form.hf_token },
    }),
  );
}

async function save() {
  const body = { ...form };
  const saved = await run(() =>
    job
      ? api
          .request(datasetEndpoint + '/' + job.id + '/control', {
            method: 'POST',
            body: { ...body, action: 'configure' },
          })
          .then(() => ({ id: job.id }))
      : api.request<{ id: string }>(datasetEndpoint, { method: 'POST', body }),
  );
  if (saved) {
    form.hf_token = '';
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
      <label class="field"
        >Hugging Face Bucket *
        <input
          v-model="form.source"
          name="source"
          required
          maxlength="400"
          :disabled="!sourceEditable"
          placeholder="组织名/桶名，或完整 Bucket 地址"
          @input="preview = undefined"
        />
      </label>
      <label class="field"
        >Hugging Face Token
        <input
          v-model="form.hf_token"
          type="password"
          autocomplete="new-password"
          maxlength="2048"
          :placeholder="job ? '留空保留已保存的 Token' : '公开 Bucket 可留空'"
          @input="preview = undefined"
        />
      </label>
      <div v-if="sourceEditable" class="actions">
        <button type="button" :disabled="!form.source.trim()" @click="checkSource">
          查看源桶规模
        </button>
        <small v-if="preview"
          >约 {{ preview.files?.toLocaleString('zh-CN') ?? '未知' }} 个文件，{{
            datasetBytes(preview.bytes)
          }}</small
        >
      </div>
      <TaskStorageEditor
        v-model="form.storage"
        dataset
        source-type="huggingface"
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
