<script setup lang="ts">
import { ref, shallowRef } from 'vue';
import { useLeaveGuard } from '../../../composables/leaveGuard';
import { beginUpload } from './linkUploads';
import type { DatasetJob } from './model';

defineProps<{ job?: DatasetJob }>();
const file = shallowRef<File>();
const error = ref('');
useLeaveGuard(() => ({ dirty: Boolean(file.value) }));

function selectFile(event: Event) {
  const input = event.target as HTMLInputElement;
  file.value = input.files?.[0];
  error.value = '';
  if (file.value && (!/\.txt$/i.test(file.value.name) || !file.value.size)) {
    file.value = undefined;
    input.value = '';
    error.value = '请选择非空的 TXT 文件。';
  }
}

async function prepare(fields: { name: string; customer: string; storage: unknown }) {
  if (!file.value) throw new Error('请选择 TXT 文件。');
  const id = await beginUpload(file.value, fields);
  file.value = undefined;
  return id;
}
defineExpose({ prepare });
</script>
<template>
  <p v-if="job" class="muted">
    已导入 {{ job.total.toLocaleString() }} 条链接。如需更换清单，请新建任务。
  </p>
  <div v-else>
    <label class="field"
      >下载链接 TXT 文件 *
      <input type="file" name="links-file" required accept=".txt,text/plain" @change="selectFile" />
      <small
        >UTF-8 编码，每行一个公开 HTTP/HTTPS
        直链。点击「创建任务」开始压缩上传。上传期间可切换站内页面，请勿刷新或关闭此标签页。</small
      >
    </label>
    <p v-if="error" role="alert" class="form-error">{{ error }}</p>
  </div>
</template>
