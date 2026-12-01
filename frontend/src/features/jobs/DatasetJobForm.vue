<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue';
import { api } from '../../api';
import { useLeaveGuard } from '../../composables/leaveGuard';
import { useResource } from '../../composables/resource';
import TaskStorageEditor from './TaskStorageEditor.vue';
import { defaultStorage } from '../delivery/model';
import { datasetBytes, datasetEndpoint, type DatasetInstance, type DatasetJob } from './datasets';

const props = defineProps<{ job?: DatasetJob }>();
const emit = defineEmits<{ saved: [id: string]; busy: [value: boolean] }>();
const job = props.job;
const sourceEditable = !job || job.state === 'draft';
const form = reactive({
  customer: job?.customer || '',
  name: job?.name || '',
  source: job?.source || '',
  storage: { ...defaultStorage(), ...job?.storage },
  hf_token: '',
  parallel: job?.parallel ?? 0,
  instances: [...(job?.instances || [])],
});
const baseline = ref(JSON.stringify(form));
const busy = ref(false),
  error = ref('');
const preview = ref<{ files: number | null; bytes: number | null }>();
const instances = useResource<{ items: DatasetInstance[] }>();
useLeaveGuard(() => ({ dirty: JSON.stringify(form) !== baseline.value, busy: busy.value }));

function loadInstances() {
  return instances.load((signal) => api.request(datasetEndpoint + '/instances', { signal }));
}
onMounted(loadInstances);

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
      <TaskStorageEditor v-model="form.storage" dataset :destination-locked="!sourceEditable" />
      <label class="field"
        >单实例文件并发
        <input
          v-model.number="form.parallel"
          name="parallel"
          type="number"
          min="0"
          step="1"
          required
          aria-describedby="dataset-parallel-hint"
        />
      </label>
      <small id="dataset-parallel-hint"
        >填 0 使用自动并发。手动填写每台实例的文件并发上限，实际并发受该实例可用内存限制。</small
      >
      <fieldset>
        <legend>执行实例 *</legend>
        <p v-if="instances.error.value" class="form-error" role="alert">
          {{ instances.error.value }} <button type="button" @click="loadInstances">重试</button>
        </p>
        <p v-else-if="instances.loading.value" role="status">正在读取实例…</p>
        <p v-else-if="!instances.data.value?.items.length">还没有已注册的执行实例。</p>
        <label
          v-for="instance in instances.data.value?.items"
          :key="instance.id"
          class="instance-choice"
        >
          <input v-model="form.instances" type="checkbox" :value="instance.id" />
          {{ instance.name }} · {{ instance.online ? '在线' : '离线' }}
        </label>
      </fieldset>
      <p v-if="error" role="alert" class="form-error">{{ error }}</p>
      <button
        class="primary"
        type="submit"
        :disabled="busy || !form.instances.length || !instances.data.value"
      >
        {{ busy ? '处理中…' : job ? '保存任务设置' : '创建任务' }}
      </button>
    </fieldset>
  </form>
</template>

<style scoped>
.instance-choice {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  margin-inline-end: 1rem;
}
</style>
