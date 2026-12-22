<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { api } from '../../../api';
import { datasetEndpoint, type DatasetJob } from './model';

const props = defineProps<{ job?: DatasetJob }>();
const fields = defineModel<Record<string, string>>({ required: true });
const emit = defineEmits<{ pending: [value: boolean] }>();
const preview = ref<{ files: number; duplicates: number }>();
const busy = ref(false);
const error = ref('');
let request: AbortController | undefined;
if (!props.job) emit('pending', true);
onBeforeUnmount(() => request?.abort());

async function selectFile(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  request?.abort();
  request = new AbortController();
  const { signal } = request;
  fields.value = {};
  emit('pending', true);
  preview.value = undefined;
  error.value = '';
  busy.value = Boolean(file);
  if (!file) return;
  try {
    if (!/\.txt$/i.test(file.name) || file.size > 4 * 1024 * 1024) {
      throw new Error('请选择不超过 4 MiB 的 TXT 文件。');
    }
    const bytes = await file.arrayBuffer();
    if (signal.aborted) return;
    let text: string;
    try {
      text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    } catch {
      throw new Error('无法读取文件，请用 UTF-8 编码保存 TXT 后重新选择。');
    }
    const result = await api.request<{ files: number; duplicates: number }>(
      datasetEndpoint + '/source',
      { method: 'POST', body: { source_type: 'links', links_text: text }, signal },
    );
    // 切换文件后，旧请求即使刚好返回，也不能覆盖当前预览或待提交内容。
    if (signal.aborted) return;
    fields.value = { links_text: text };
    preview.value = result;
    emit('pending', false);
  } catch (cause) {
    if (signal.aborted) return;
    error.value = cause instanceof Error ? cause.message : String(cause);
    input.value = '';
  } finally {
    if (!signal.aborted) busy.value = false;
  }
}
</script>

<template>
  <p v-if="job" class="muted">
    已导入 {{ job.total.toLocaleString() }} 条链接。如需更换清单，请新建任务。
  </p>
  <div v-else>
    <label class="field">
      下载链接 TXT 文件 *
      <input type="file" name="links-file" required accept=".txt,text/plain" @change="selectFile" />
      <small>每行一个公网 HTTP/HTTPS 文件直链，无需登录。使用 UTF-8 编码，最多 4 MiB、10,000 条链接。</small>
    </label>
    <p v-if="busy" role="status">正在检查链接格式…</p>
    <p v-else-if="error" role="alert" class="form-error">{{ error }}</p>
    <p v-else-if="preview" role="status">
      将导入 <strong>{{ preview.files.toLocaleString() }}</strong> 条链接，已忽略空行和
      {{ preview.duplicates.toLocaleString() }} 条重复链接。启动后才会访问链接。
    </p>
  </div>
</template>
