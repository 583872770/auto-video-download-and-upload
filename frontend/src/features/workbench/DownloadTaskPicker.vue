<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { api } from '../../api';
import { useResource } from '../../composables/resource';
import { taskSources, type CustomerTask, type Page } from '../jobs/contracts';

const props = defineProps<{
  id: string;
  selected?: { id: string; name: string; customer: string } | null;
  disabled?: boolean;
  describedBy?: string;
}>();
const emit = defineEmits<{ select: [id: string | null] }>();
const query = ref('');
const jobs = useResource<Page<CustomerTask>>();
const items = computed(() => jobs.data.value?.items || []);
async function load(more = false) {
  const previous = items.value;
  const params = new URLSearchParams({ q: query.value, limit: '50' });
  if (more && jobs.data.value?.next_cursor) params.set('cursor', jobs.data.value.next_cursor);
  await jobs.load(async (signal) => {
    const result = await api.request<Page<CustomerTask>>('/api/jobs/catalog?' + params, { signal });
    return { ...result, items: more ? [...previous, ...result.items] : result.items };
  });
}
function change(event: Event) {
  const input = event.target as HTMLSelectElement;
  const id = input.value || null;
  input.value = props.selected?.id ?? '';
  emit('select', id);
}
onMounted(() => void load());
</script>

<template>
  <form class="toolbar" @submit.prevent="load()">
    <input
      :id="id + '-search'"
      v-model="query"
      :disabled="disabled"
      aria-label="搜索下载任务"
      placeholder="搜索客户或任务名称"
      maxlength="200"
    /><button :disabled="disabled || jobs.loading.value">搜索任务</button
    ><button
      :id="id + 's-more'"
      type="button"
      :disabled="!jobs.data.value?.next_cursor || jobs.loading.value || disabled"
      @click="load(true)"
    >
      加载更多任务
    </button>
  </form>
  <p v-if="jobs.error.value" class="form-error" role="alert">{{ jobs.error.value }}</p>
  <label>
    下载任务<select
      :id="id"
      aria-label="下载任务"
      :value="selected?.id ?? ''"
      :disabled="disabled"
      :aria-describedby="describedBy"
      @change="change"
    >
      <option value="">未选择任务</option>
      <option v-if="selected && !items.some((item) => item.id === selected?.id)" :value="selected.id">
        {{ [selected.customer, selected.name].filter(Boolean).join(' / ') }}
      </option>
      <option v-for="item in items" :key="item.id" :value="item.id">
        {{ taskSources[item.task_type] }} · {{ item.customer }} / {{ item.name }}
      </option>
    </select>
  </label>
</template>
