<script setup lang="ts">
import { RouterLink, useRoute } from 'vue-router';
import { taskSources, type CustomerTask } from './contracts';

defineProps<{
  source: CustomerTask['task_type'];
  task?: { id: string; name: string; customer: string; note?: string };
  status?: string;
  error?: string;
  tab: string;
  tabs: Record<string, string>;
}>();
defineEmits<{ reload: []; tab: [value: string] }>();
const route = useRoute();
</script>

<template>
  <main id="detail-view" class="content">
    <RouterLink id="back" class="text-link" to="/jobs">← 返回任务中心</RouterLink>
    <slot name="notice" />
    <p v-if="error" role="alert" class="form-error">
      {{ error }} <button @click="$emit('reload')">重新读取</button>
    </p>
    <p v-if="!task" role="status">{{ error ? '任务暂不可读取。' : '正在读取任务…' }}</p>
    <template v-if="task">
      <div id="detail-heading" class="page-heading job-heading">
        <div>
          <p>
            {{ task.customer }} · {{ taskSources[source] }} <span class="badge">{{ status }}</span>
          </p>
          <h1>{{ task.name }}</h1>
          <p id="task-context">
            任务编号 {{ task.id }}<template v-if="task.note"> · {{ task.note }}</template>
          </p>
        </div>
        <div class="actions">
          <slot name="actions" />
          <RouterLink
            class="primary text-link"
            :to="{ path: '/workbench', query: { job: task.id } }"
          >
            前往下载工作台 ↗
          </RouterLink>
        </div>
      </div>
      <section v-if="route.query.created === '1'" class="notice success task-created" role="status">
        <strong>任务已创建，尚未开始执行。</strong>
        <span>先确认任务内容，再从下载工作台选择实例并启动。</span>
      </section>
      <slot name="feedback" />
      <nav class="tabbar" aria-label="任务详情分类">
        <button
          v-for="(label, key) in tabs"
          :key="key"
          :data-tab="key"
          :class="{ active: tab === key }"
          :aria-current="tab === key ? 'page' : undefined"
          @click="$emit('tab', key)"
        >
          {{ label }}
        </button>
      </nav>
      <div id="detail-content" class="page-stack"><slot /></div>
    </template>
    <slot name="dialogs" />
  </main>
</template>
