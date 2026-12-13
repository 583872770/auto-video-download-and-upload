<script setup lang="ts">
import { datasetFileTime, type DatasetFileLogEntry } from './model';

defineProps<{ entries: DatasetFileLogEntry[]; live: boolean; expanded?: boolean }>();
</script>

<template>
  <details v-if="entries.length" :open="expanded || undefined">
    <summary>处理日志 · {{ entries[entries.length - 1].message }}</summary>
    <ol class="file-log" :class="{ 'file-log-expanded': expanded }">
      <li v-for="(entry, index) in entries" :key="index">
        <time class="muted">{{ datasetFileTime(entry.time) }}</time>
        <strong v-if="entry.level === 'error'" class="form-error">异常</strong>
        <span>{{ entry.message }}</span>
        <pre v-if="entry.details">{{ entry.details }}</pre>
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
.file-log {
  list-style: none;
  padding: 0;
  margin: 0.45rem 0;
  overflow-wrap: anywhere;
}
.file-log-expanded {
  max-height: min(52vh, 34rem);
  overflow: auto;
}
.file-log li {
  padding: 0.35rem 0;
}
.file-log time,
.file-log strong {
  margin-right: 0.5rem;
}
.file-log pre {
  white-space: pre-wrap;
  margin: 0.25rem 0 0;
  padding-left: 0.7rem;
  border-inline-start: 2px solid currentColor;
  font-size: 0.9em;
}
</style>
