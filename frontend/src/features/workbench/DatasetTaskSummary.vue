<script setup lang="ts">
import { computed } from 'vue';
import { RouterLink } from 'vue-router';
import { bootstrap } from '../../bootstrap';
import { datasetSourceUi } from '../jobs/datasets/sourceFields';
import {
  datasetBytes,
  datasetInstanceStatus,
  datasetJobNotice,
  type DatasetSelection,
} from '../jobs/datasets/model';
import { storageNames } from '../jobs/storage/modes';
import { useInstances } from '../../stores/instances';

const props = defineProps<{ job: DatasetSelection }>();
const capabilities = bootstrap().datasetSources;
const concurrentScan = computed(() => capabilities[props.job.task_type].concurrentScan);
const instances = useInstances();
const finished = computed(() => props.job.completed + props.job.failed);
const showProgress = computed(
  () =>
    !props.job.scan_only &&
    props.job.total > 0 &&
    (['transferring', 'finalizing', 'complete', 'failed'].includes(props.job.state) ||
      (concurrentScan.value && props.job.state === 'scanning')),
);
const progress = computed(() => (100 * finished.value) / Math.max(1, props.job.total));

</script>

<template>
  <section class="download-preview" aria-labelledby="dataset-workbench-heading">
    <h2 id="dataset-workbench-heading">
      {{ job.task_type === 'links' ? '链接下载进度' : '数据集处理进度' }}
    </h2>
    <dl class="dataset-workbench-context">
      <div>
        <dt>来源</dt>
        <dd>{{ datasetSourceUi[job.task_type].sourceLabel || job.source }}</dd>
      </div>
      <div>
        <dt>保存方式</dt>
        <dd>{{ storageNames[job.storage_mode] }}</dd>
      </div>
      <div>
        <dt>当前实例</dt>
        <dd>{{ instances.name }}</dd>
      </div>
    </dl>
    <div class="summary-grid">
      <div class="card">
        <small>当前实例状态</small
        ><strong class="metric-state">{{ datasetInstanceStatus(job) }}</strong>
      </div>
      <div class="card">
        <small>文件清单 / 处理中</small
        ><strong>{{ job.total.toLocaleString() }} / {{ job.busy }}</strong>
      </div>
      <div class="card">
        <small>已处理 / 失败</small
        ><strong>{{ job.completed.toLocaleString() }} / {{ job.failed.toLocaleString() }}</strong>
      </div>
      <div class="card">
        <small>{{ job.storage_mode === 'test' ? '已验证' : '已交付' }}</small
        ><strong>{{ datasetBytes(job.completed_bytes) }}</strong>
      </div>
    </div>
    <div v-if="showProgress" class="dataset-workbench-progress">
      <label for="dataset-file-progress">{{ job.state === 'scanning' ? '已发现文件的处理进度' : '文件处理进度' }}</label>
      <strong>{{ finished.toLocaleString() }} / {{ job.total.toLocaleString() }}</strong>
      <progress id="dataset-file-progress" :value="progress" max="100" />
    </div>
    <p v-else-if="job.scan_only && job.selected_here" class="muted">
      已发现的文件保留在清单内。开启实例设置中的「下载文件」后，将继续领取。
    </p>
    <p v-else-if="job.state === 'scanning' && !job.paused && !job.error" class="muted">
      {{ concurrentScan ? '正在扫描目录，发现文件后开始处理。' : '正在读取文件清单，清单生成后开始传输。' }}
    </p>
    <p v-if="job.error" :class="job.scan_retry_at ? 'muted' : 'form-error'" :role="job.scan_retry_at ? 'status' : 'alert'">
      {{ datasetJobNotice(job) }}
    </p>
    <div class="actions">
      <RouterLink
        id="download-job-detail"
        class="text-link"
        :to="{ name: 'job', params: { id: job.id }, query: { tab: 'files' } }"
        >查看任务与文件清单 ↗</RouterLink
      >
    </div>
  </section>
</template>

<style scoped>
.dataset-workbench-context {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem 2rem;
  margin: 0 0 1rem;
}
.dataset-workbench-context > div {
  min-width: 0;
}
.dataset-workbench-context dt {
  color: var(--muted);
}
.dataset-workbench-context dd {
  margin: 0.25rem 0 0;
  overflow-wrap: anywhere;
}
.dataset-workbench-progress {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 0.5rem;
  margin: 0.75rem 0;
}
.dataset-workbench-progress progress {
  width: 100%;
  accent-color: var(--accent);
}
</style>
