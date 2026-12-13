<script setup lang="ts">
withDefaults(defineProps<{
  previous: boolean;
  next: boolean;
  busy?: boolean;
  label?: string;
  idPrefix?: string;
}>(), { label: '分页' });
defineEmits<{ change: [next: boolean] }>();
</script>

<template>
  <nav class="pager" :aria-label="label">
    <button type="button" :id="idPrefix && idPrefix + '-prev'" :disabled="busy || !previous" @click="$emit('change', false)">
      上一页
    </button>
    <span role="status"><slot /></span>
    <button type="button" :id="idPrefix && idPrefix + '-next'" :disabled="busy || !next" @click="$emit('change', true)">
      下一页
    </button>
  </nav>
</template>
