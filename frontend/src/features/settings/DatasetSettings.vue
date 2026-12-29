<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { api } from '../../api';
import { usePolling } from '../../composables/polling';
import { constraints } from '../../generated/config';
import { bootstrap } from '../../bootstrap';
import { useInstances } from '../../stores/instances';
import { useSettings } from './store';
import {
  nemoDownloadEnabled,
  nemoRequestIntervalEnabled,
  nemoRequestIntervalMax,
  nemoRequestIntervalMin,
  nemoRetryAfterEnabled,
} from './fields';
import SettingField from './SettingField.vue';
import type { DatasetSource } from '../jobs/datasets/model';

interface DatasetCapacity {
  configured_limit: number;
  effective_limit: number;
  inflight: number;
  memory_limited: boolean;
}

const props = defineProps<{ sourceType: DatasetSource }>();
const instances = useInstances();
const settings = useSettings();
const key = bootstrap().datasetSources[props.sourceType].concurrencyKey;
const manual = computed(() => props.sourceType === 'links' || settings.draft[key] !== 0);
const capacity = ref<DatasetCapacity>();
const unavailable = ref(false);
const online = computed(() => instances.current?.online !== false);

async function refresh(signal: AbortSignal) {
  const scope = instances.scope();
  try {
    capacity.value = await api.request<DatasetCapacity>(
      `/api/config/dataset-capacity?source_type=${props.sourceType}`,
      { scope, signal, cache: 'no-store' },
    );
    unavailable.value = false;
  } catch (failure) {
    if (scope.isCurrent() && !signal.aborted) {
      capacity.value = undefined;
      unavailable.value = true;
    }
    throw failure;
  }
}
const { refresh: reload } = usePolling(online, refresh, 5000);
watch(
  [() => settings.baseline?.[key], () => settings.baseline?.nemo_download_enabled],
  () => void reload(),
);

function setMode(event: Event) {
  const saved = settings.baseline?.[key] || 0;
  const mode = (event.target as HTMLSelectElement).value;
  settings.update(key, mode === 'manual' ? saved || NaN : 0);
}

function setLimit(event: Event) {
  const value = (event.target as HTMLInputElement).valueAsNumber;
  settings.update(key, value === 0 ? NaN : value);
}
</script>

<template>
  <section v-if="props.sourceType === 'nemo'" class="card">
    <h2>执行方式</h2>
    <div class="fields">
      <SettingField :field="nemoDownloadEnabled" />
    </div>
  </section>
  <section class="card">
    <h2>{{ props.sourceType === 'links' ? '下载并发' : '文件并发' }}</h2>
    <div class="fields">
      <label v-if="props.sourceType !== 'links'" class="field">
        并发模式
        <select
          name="dataset-concurrency-mode"
          :value="manual ? 'manual' : 'auto'"
          @change="setMode"
        >
          <option value="auto">自动分配</option>
          <option value="manual">手动设上限</option>
        </select>
      </label>
      <label v-if="manual" class="field">
        文件并发上限
        <input
          :name="key"
          type="number"
          min="1"
          :max="constraints[key]?.[1]"
          step="1"
          :value="Number.isNaN(settings.draft[key]) ? '' : settings.draft[key]"
          :aria-invalid="!!settings.issues[key]"
          aria-describedby="dataset-concurrency-help"
          @input="setLimit"
        />
        <small id="dataset-concurrency-help">{{
          settings.issues[key] ||
          (props.sourceType === 'links'
            ? '按保存的数值领取文件，不自动降低并发。'
            : '实际并发受可用内存限制。')
        }}</small>
      </label>
    </div>
    <p v-if="!manual" class="muted">按当前实例的 CPU 和可用内存自动分配。</p>
    <p v-if="props.sourceType === 'links'" class="muted">
      有足够可领取文件时，持续补齐到设置的并发数。失败文件按各自的重试时间重新领取。
    </p>
    <p class="muted">保存后按新上限领取文件。调低上限时，在途文件继续处理。</p>
  </section>
  <section v-if="props.sourceType === 'nemo'" class="card">
    <h2>源站请求</h2>
    <div class="fields">
      <SettingField :field="nemoRequestIntervalEnabled" />
      <SettingField :field="nemoRequestIntervalMin" />
      <SettingField :field="nemoRequestIntervalMax" />
      <SettingField :field="nemoRetryAfterEnabled" />
    </div>
    <p class="muted">
      启用 Clash 共享节点轮换时，收到 HTTP 429 后会等待在途请求结束，再尝试切换到其他可用节点。
      源站冷却时间继续生效。
    </p>
    <RouterLink
      class="text-link"
      :to="{ path: '/proxy', query: { instance_id: instances.selectedId || undefined } }"
      >管理全局代理和共享轮换节点 →</RouterLink
    >
  </section>
  <section class="card">
    <h2>当前运行</h2>
    <div class="metrics">
      <div>
        <small>已保存的配置上限</small>
        <strong>{{
          (capacity?.configured_limit ?? settings.baseline?.[key]) || '自动分配'
        }}</strong>
      </div>
      <div>
        <small>当前有效上限</small>
        <strong>{{ online ? (capacity?.effective_limit ?? '—') : '—' }}</strong>
      </div>
      <div>
        <small>在途文件数</small>
        <strong>{{ online ? (capacity?.inflight ?? '—') : '—' }}</strong>
      </div>
    </div>
    <p v-if="unavailable || !online" class="muted">当前运行数据暂不可用。</p>
    <template v-else-if="capacity">
      <p v-if="capacity.memory_limited" class="muted">受当前内存预算限制，有效上限已降低。</p>
      <template v-if="capacity.inflight > capacity.effective_limit">
        <p v-if="props.sourceType === 'links'" class="muted">
          在途文件继续处理。有可用名额后才会领取新文件。
        </p>
        <p v-else class="muted">
          {{
            capacity.effective_limit === 0
              ? '正在收尾在途文件。重新开启下载后才会领取新文件。'
              : '在途文件正在收尾。数量降到有效上限以下后，才可领取新文件。'
          }}
        </p>
      </template>
    </template>
  </section>
</template>
