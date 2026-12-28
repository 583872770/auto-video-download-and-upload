<script setup lang="ts">
import { nextTick, ref } from 'vue';
import { api } from '../../api';
import { usePolling } from '../../composables/polling';
import { useInstances } from '../../stores/instances';

interface RequestStats {
  purpose: string;
  success: number;
  failed: number;
  limited: number;
  redirected: number;
}

interface LogSnapshot {
  text?: string;
  revision: string;
  limit: number;
  count: number;
  request_stats: RequestStats[];
  connection?: {
    mode: string;
    active_files: number;
    routes: Array<{ mode: string; node: string | null; files: number }>;
  };
}

const instances = useInstances();
const active = ref(true);
const following = ref(true);
const output = ref<HTMLElement>();
const snapshot = ref<LogSnapshot>();
const error = ref(false);
const { refresh } = usePolling(active, read, 3000);

const connectionLabels: Record<string, string> = {
  direct: '直连',
  manual: '手动代理',
  clash: 'Clash 代理',
};

function routeLabel(route: { mode: string; node: string | null }) {
  return route.node || connectionLabels[route.mode] || route.mode;
}

function successRate(stats: RequestStats) {
  const completed = stats.success + stats.failed;
  return completed ? `${((100 * stats.success) / completed).toFixed(1)}%` : '—';
}

async function read(signal: AbortSignal) {
  const scope = instances.scope();
  try {
    const query = new URLSearchParams({
      view: 'workbench',
      revision: snapshot.value?.revision ?? '',
    });
    const result = await api.request<LogSnapshot>(`/api/disk/logs?${query}`, { scope, signal });
    if (signal.aborted || !scope.isCurrent()) return;
    error.value = false;
    snapshot.value = { ...result, text: result.text ?? snapshot.value?.text };
    if (result.text !== undefined && following.value) await scrollToLatest();
  } catch {
    if (signal.aborted || !scope.isCurrent()) return;
    error.value = true;
    return false;
  }
}

async function scrollToLatest() {
  following.value = true;
  await nextTick();
  const element = output.value;
  if (element) element.scrollTop = element.scrollHeight;
}

function trackScroll() {
  const element = output.value;
  if (element)
    following.value = element.scrollHeight - element.scrollTop - element.clientHeight < 8;
}
</script>

<template>
  <section class="card runtime-log" aria-labelledby="runtime-log-title">
    <div class="runtime-log-header">
      <h2 id="runtime-log-title">运行日志</h2>
      <span v-if="snapshot" class="hint">{{ snapshot.count }} / {{ snapshot.limit }} 行</span>
      <button v-if="!following" type="button" @click="scrollToLatest">回到最新</button>
    </div>
    <div v-if="snapshot?.connection" class="active-route" role="status" aria-label="当前下载连接">
      <strong>当前下载连接</strong>
      <span v-if="snapshot.connection.routes.length">
        <span v-for="route in snapshot.connection.routes" :key="route.mode + ':' + route.node">
          {{ routeLabel(route) }} · {{ route.files }} 个在途文件
        </span>
      </span>
      <span v-else
        >{{ connectionLabels[snapshot.connection.mode] || snapshot.connection.mode }} ·
        当前无在途文件</span
      >
    </div>
    <p v-if="error" class="form-error" role="status">
      运行日志暂时无法更新。 <button type="button" @click="refresh">重试</button>
    </p>
    <details v-if="snapshot?.request_stats?.length" class="request-stats">
      <summary>组学数据接口成功率</summary>
      <p class="hint">
        统计当前实例自应用启动以来的请求尝试。成功率 = 成功次数 ÷（成功次数 + 失败次数）。429
        计入失败。
      </p>
      <div class="request-stats-table">
        <table>
          <thead>
            <tr>
              <th scope="col">请求用途</th>
              <th scope="col">成功</th>
              <th scope="col">失败</th>
              <th scope="col">HTTP 429</th>
              <th scope="col">重定向</th>
              <th scope="col">成功率</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="stats in snapshot.request_stats" :key="stats.purpose">
              <th scope="row">{{ stats.purpose }}</th>
              <td>{{ stats.success }}</td>
              <td>{{ stats.failed }}</td>
              <td>{{ stats.limited }}</td>
              <td>{{ stats.redirected }}</td>
              <td>{{ successRate(stats) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>
    <pre
      ref="output"
      class="log-output"
      aria-label="当前实例运行日志"
      tabindex="0"
      @scroll.passive="trackScroll"
      >{{ snapshot?.text || (snapshot ? '暂无运行日志。' : '正在读取运行日志…') }}</pre
    >
  </section>
</template>

<style scoped>
.runtime-log {
  min-width: 0;
}
.runtime-log-header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-bottom: 12px;
}
.runtime-log-header h2 {
  margin: 0 auto 0 0;
}
.active-route {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  margin: 0 0 12px;
  padding: 10px 12px;
  border-radius: 8px;
  background: #f1f5f9;
}
.active-route > span {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 16px;
}
.request-stats {
  margin-bottom: 12px;
}
.request-stats summary {
  cursor: pointer;
}
.request-stats-table {
  overflow-x: auto;
}
.request-stats-table table {
  width: 100%;
  white-space: nowrap;
}
.request-stats-table th,
.request-stats-table td {
  padding: 6px 10px;
  text-align: left;
}
.log-output {
  height: clamp(16rem, 42vh, 28rem);
  overflow: auto;
  margin: 0;
  padding: 12px 16px;
  border-radius: 8px;
  background: #17212f;
  color: #e2e8f0;
  font:
    0.8rem/1.65 ui-monospace,
    Consolas,
    monospace;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
</style>
