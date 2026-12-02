<script setup lang="ts">
import { groups } from './fields';
import FieldGroup from './FieldGroup.vue';
import { useInstances } from '../../stores/instances';
import { useSettings } from '../../stores/settings';
const instances = useInstances();
const settings = useSettings();
</script>
<template>
  <section class="card">
    <h2>账号与请求间隔</h2>
    <p>登录、账号分配、冷却和请求间隔在账号管理中配置。</p>
    <RouterLink
      class="text-link"
      :to="{ path: '/accounts', query: { instance_id: instances.selectedId || undefined } }"
      >打开当前实例的账号管理 →</RouterLink
    >
  </section>
  <FieldGroup title="下载与本地处理" :fields="groups.performance">
    <p v-if="settings.budget" class="muted">
      数据库连接预算 {{ settings.budget.total }} 个，下载任务目标
      {{ settings.budget.target_workers }} 个，本地处理预留
      {{ settings.budget.processing }} 个连接。
    </p>
  </FieldGroup>
  <FieldGroup title="失败重试" :fields="groups.retry" />
</template>
