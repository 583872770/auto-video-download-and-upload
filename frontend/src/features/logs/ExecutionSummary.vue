<script setup lang="ts">
import { computed } from 'vue';
import { logTime } from './presentation';

const props = defineProps<{
  name: string;
  instance?: string | null;
  status: string;
  startedAt?: string | number | null;
  finishedAt?: string | number | null;
}>();

function milliseconds(value: string | number) {
  return typeof value === 'number' ? value * 1000 : Date.parse(value);
}

function displayTime(value?: string | number | null) {
  if (value == null) return '—';
  if (typeof value === 'string') return logTime(value);
  return new Date(milliseconds(value)).toLocaleString('zh-CN', { hour12: false });
}

const elapsed = computed(() => {
  if (props.startedAt == null || props.finishedAt == null) return '—';
  const seconds = (milliseconds(props.finishedAt) - milliseconds(props.startedAt)) / 1000;
  if (!Number.isFinite(seconds) || seconds < 0) return '—';
  if (seconds < 60) return `${seconds.toFixed(1)} 秒`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} 分 ${Math.floor(seconds % 60)} 秒`;
});
</script>

<template>
  <h3 class="execution-name">{{ name }}</h3>
  <dl class="execution-summary">
    <div><dt>执行实例</dt><dd>{{ instance || '—' }}</dd></div>
    <div><dt>处理状态</dt><dd>{{ status }}</dd></div>
    <div><dt>开始时间</dt><dd>{{ displayTime(startedAt) }}</dd></div>
    <div><dt>结束时间</dt><dd>{{ displayTime(finishedAt) }}</dd></div>
    <div><dt>耗时</dt><dd>{{ elapsed }}</dd></div>
    <slot />
  </dl>
</template>

<style scoped>
.execution-name { overflow-wrap: anywhere; }
.execution-summary {
  display: flex;
  flex-wrap: wrap;
  margin: 0.65rem 0;
  gap: 0.5rem 1.25rem;
}
dt { color: var(--muted); font-size: 0.8rem; }
dd { margin: 0; }
</style>
