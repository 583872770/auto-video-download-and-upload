<script setup lang="ts">
import { computed, watch } from 'vue';
import { RouterLink, useRoute } from 'vue-router';
import { api } from '../../api';
import { useResource } from '../../composables/resource';
import { taskSourceUi } from './taskSourceUi';
import type { CustomerTask } from './contracts';
const route = useRoute();
const id = computed(() => String(route.params.id));
const detail = useResource<CustomerTask>();
const job = detail.data;
const page = computed(() => job.value && taskSourceUi[job.value.task_type].detail);

function resolve() {
  return detail.load((signal) => api.request('/api/jobs/' + id.value, { signal }));
}
watch(
  id,
  () => {
    detail.clear();
    void resolve();
  },
  { immediate: true },
);
</script>

<template>
  <component :is="page" v-if="page && job" :key="id" :initial-job="job" />
  <main v-else class="content">
    <RouterLink class="text-link" to="/jobs">← 返回任务中心</RouterLink>
    <p v-if="detail.error.value" class="form-error" role="alert">
      {{ detail.error.value }} <button @click="resolve()">重新读取</button>
    </p>
    <p v-else role="status">正在读取任务…</p>
  </main>
</template>
