<script setup lang="ts">
import { datasetFileTime, type DatasetFileLogEntry } from './datasets';

defineProps<{ entries: DatasetFileLogEntry[]; live: boolean; expanded?: boolean }>();
</script>

<template>
  <details v-if="entries.length" :open="expanded || undefined">
    <summary>处理日志 · {{ entries[entries.length - 1].message }}</summary>
    <ol class="muted">
      <li v-for="(entry, index) in entries" :key="index">
        {{ datasetFileTime(entry.time) }} {{ entry.message }}
      </li>
    </ol>
  </details>
  <p v-else class="muted">{{ live ? '处理日志 · 等待实例上报。' : '暂无已保存的处理日志。' }}</p>
</template>

<style scoped>
summary {
  cursor: pointer;
}
p {
  margin: 0;
}
</style>
