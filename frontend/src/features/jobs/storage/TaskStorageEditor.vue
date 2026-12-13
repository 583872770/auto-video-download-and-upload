<script setup lang="ts">
import { computed } from 'vue';
import type { DatasetSourceCapabilities } from '../../../bootstrap';
import type { DeliverySpec } from '../video/delivery/model';
import { cloudStorageModes, storageNames } from './modes';
const storage = defineModel<DeliverySpec['storage']>({ required: true });
const props = defineProps<{
  datasetCapability?: DatasetSourceCapabilities;
  deliveryHint?: string;
  destinationLocked?: boolean;
}>();
const modes = [
  ['local', '保存到执行实例的磁盘'],
  ['oss', '上传到阿里云 OSS'],
  ['tos', '上传到火山云 TOS'],
  ['ks3', '上传到金山云 KS3'],
  ['test', '使用测试临时空间，保留处理结果'],
] as const;
const dataset = computed(() => Boolean(props.datasetCapability));
const datasetTest = computed(() => dataset.value && storage.value.storage_mode === 'test');
const fixedDirectory = computed(() => props.datasetCapability?.fixedCloudDirectory);
const availableModes = computed(() =>
  modes.filter(([mode]) => props.datasetCapability?.storageModes.includes(mode) ?? true),
);
const showLocalPath = computed(
  () =>
    storage.value.storage_mode === 'local' ||
    datasetTest.value ||
    (!dataset.value && storage.value.storage_mode !== 'test'),
);
const directory = computed(() =>
  [
    storage.value.path.replace(/[\\/]+$/, ''),
    storage.value.dir.replace(/^[\\/]+|[\\/]+$/g, ''),
    datasetTest.value ? 'test-datasets/{任务ID}' : '',
    props.datasetCapability?.localDirectory ?? (storage.value.shard_downloads ? '{视频ID}' : ''),
  ]
    .filter(Boolean)
    .join('/'),
);
const cloudFields = [
  ['oss_endpoint', 'Endpoint'],
  ['oss_bucket', 'Bucket 名称'],
  ['oss_prefix', '对象前缀'],
  ['oss_access_key_id', 'AccessKey ID'],
] as const;
const cloud = computed(() => cloudStorageModes.find((mode) => mode === storage.value.storage_mode));
const objectStore = computed(() => (cloud.value === 'ks3' ? 'ks3' : 'tos'));
</script>
<template>
  <section class="task-storage-editor">
    <h3>文件保存</h3>
    <div class="storage-mode-options">
      <label
        v-for="[value, help] in availableModes"
        :key="value"
        class="choice"
        :class="{ selected: storage.storage_mode === value }"
        ><input
          v-model="storage.storage_mode"
          type="radio"
          name="task-storage-mode"
          :value="value"
          :disabled="destinationLocked"
        /><span
          ><strong>{{ storageNames[value] }}</strong
          ><small>{{ value === 'test' && dataset ? '核验后保留源目录和空文件' : help }}</small></span
        ></label
      >
    </div>
    <div v-if="showLocalPath" class="form-grid">
      <label
        >保存根目录<input
          v-model="storage.path"
          name="task-storage-path"
          required
          :disabled="destinationLocked"
          maxlength="4096"
          placeholder="例如 /data/videos"
        /><small>以执行实例上的路径为准。相对路径从该实例的配置文件所在目录解析。</small></label
      >
      <label
        >任务子目录<input
          v-model="storage.dir"
          name="task-storage-dir"
          :disabled="destinationLocked"
          maxlength="4096"
          placeholder="例如 客户A/素材采集"
        /><small>填写根目录下的相对路径，不包含 ..。</small></label
      >
      <label v-if="!dataset"
        >文件组织方式<select v-model="storage.shard_downloads" name="task-storage-shard">
          <option :value="true">按视频 ID 分目录</option>
          <option :value="false">直接保存到任务目录</option>
        </select></label
      >
    </div>
    <div v-if="storage.storage_mode === 'oss'" class="task-oss-settings">
      <h4>本任务 OSS 目标</h4>
      <div class="form-grid">
        <label v-for="[key, label] in cloudFields" :key="key"
          >{{ label
          }}<input
            v-model="storage[key]"
            :name="'task-' + key"
            :required="key !== 'oss_prefix'"
            :disabled="destinationLocked && key !== 'oss_access_key_id'"
            maxlength="4096"
        /></label>
        <label
          >AccessKey Secret<input
            v-model="storage.oss_access_key_secret"
            name="task-oss-secret"
            type="password"
            autocomplete="new-password"
            :required="!storage.oss_access_key_secret_configured"
            :placeholder="
              storage.oss_access_key_secret_configured ? '已配置，留空保留' : '填写本任务的 Secret'
            "
        /></label>
        <label
          >STS Token（可选）<input
            v-model="storage.oss_security_token"
            name="task-oss-token"
            type="password"
            autocomplete="new-password"
            :placeholder="
              storage.oss_security_token_configured ? '已配置，留空保留' : '使用临时凭据时填写'
            "
        /></label>
        <label v-if="!dataset"
          >同时上传文件数<input
            v-model.number="storage.oss_upload_limit"
            name="task-oss-limit"
            type="number"
            min="1"
            max="8"
            required
          /><small>本任务在同一实例上的所有视频共用此额度。</small></label
        >
        <label v-if="!dataset"
          >每文件上传线程<input
            v-model.number="storage.oss_upload_threads"
            name="task-oss-threads"
            type="number"
            min="1"
            max="8"
            required
        /></label>
        <label
          >分片大小（MiB）<input
            v-model.number="storage.oss_part_size_mb"
            name="task-oss-part"
            type="number"
            min="4"
            max="64"
            required
        /></label>
      </div>
    </div>
    <div v-if="cloud === 'tos' || cloud === 'ks3'" class="task-oss-settings">
      <h4>本任务{{ storageNames[cloud] }}目标</h4>
      <div class="form-grid">
        <label v-if="cloud === 'ks3'">
          Endpoint<input
            v-model="storage.ks3_endpoint"
            required
            maxlength="253"
            :disabled="destinationLocked"
            placeholder="ks3-cn-beijing.ksyuncs.com"
          />
        </label>
        <label
          >{{ cloud === 'ks3' ? 'KS3 地域英文名' : 'TOS 地域'
          }}<input
            v-model="storage[`${objectStore}_region`]"
            required
            maxlength="64"
            :disabled="destinationLocked"
            :placeholder="cloud === 'ks3' ? 'BEIJING' : 'cn-beijing'"
        /></label>
        <label
          >Bucket 名称<input
            v-model="storage[`${objectStore}_bucket`]"
            required
            maxlength="63"
            :disabled="destinationLocked"
        /></label>
        <label v-if="!fixedDirectory"
          >对象前缀<input
            v-model="storage[`${objectStore}_prefix`]"
            maxlength="512"
            :disabled="destinationLocked"
            placeholder="留空使用桶根目录"
        /></label>
        <label
          >Access Key<input
            v-model="storage[`${objectStore}_access_key_id`]"
            type="password"
            autocomplete="new-password"
            :required="!storage[`${objectStore}_access_key_id_configured`]"
            :placeholder="
              storage[`${objectStore}_access_key_id_configured`] ? '已配置，留空保留' : ''
            "
        /></label>
        <label
          >Secret Key<input
            v-model="storage[`${objectStore}_access_key_secret`]"
            type="password"
            autocomplete="new-password"
            :required="!storage[`${objectStore}_access_key_secret_configured`]"
            :placeholder="
              storage[`${objectStore}_access_key_secret_configured`] ? '已配置，留空保留' : ''
            "
        /></label>
        <label v-if="cloud === 'tos'"
          >STS Token（可选）<input
            v-model="storage.tos_security_token"
            type="password"
            autocomplete="new-password"
            :placeholder="
              storage.tos_security_token_configured ? '已配置，留空保留' : '使用临时凭据时填写'
            "
        /></label>
      </div>
    </div>
    <div class="storage-preview" aria-label="任务保存位置预览">
      <span>保存位置预览</span
      ><code v-if="showLocalPath"
        >{{ directory }}/{{ dataset ? '{源文件相对路径}' : '文件' }}</code
      ><strong v-if="storage.storage_mode === 'test'">{{ dataset
        ? '真实下载并核验 · 保留源目录和空文件'
        : '执行实例的测试临时空间 · 完成后自动清理' }}</strong>
      <code v-if="cloud"
        >{{ cloud }}://{{
          [
            storage[`${cloud}_bucket`] || '{Bucket}',
            fixedDirectory || storage[`${cloud}_prefix`],
            !dataset && storage.shard_downloads ? '{视频ID}' : '',
          ]
            .filter(Boolean)
            .join('/')
        }}/{{ dataset ? '{源文件相对路径}' : '文件' }}</code
      >
      <small v-if="deliveryHint && storage.storage_mode !== 'test'"
        >{{ deliveryHint }}</small
      >
      <small v-else-if="dataset && storage.storage_mode !== 'test'"
        >保留源文件的相对路径。本地文件保存在实际处理它的实例。</small
      >
      <small v-if="!dataset && cloud">上传云端，同时保留本地副本。</small>
    </div>
  </section>
</template>
<style scoped>
.task-storage-editor {
  margin-top: 26px;
  padding-top: 22px;
  border-top: 1px solid #e5ebe9;
}
.storage-mode-options {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin: 16px 0;
}
.storage-mode-options .choice {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 14px;
}
.storage-mode-options strong,
.storage-mode-options small {
  display: block;
}
.storage-mode-options small {
  color: #73807e;
  font-size: 12px;
  margin-top: 5px;
}
.task-oss-settings {
  padding-top: 12px;
}
.storage-preview {
  display: grid;
  gap: 8px;
  background: #f5f8fa;
  border: 1px solid #e2e9ee;
  border-radius: 10px;
  padding: 15px;
  margin-top: 18px;
  font-size: 13px;
}
.storage-preview code {
  overflow-wrap: anywhere;
  white-space: normal;
}
.storage-preview small {
  color: #6a7b78;
  line-height: 1.6;
}
@media (max-width: 720px) {
  .storage-mode-options {
    grid-template-columns: 1fr;
  }
}
</style>
