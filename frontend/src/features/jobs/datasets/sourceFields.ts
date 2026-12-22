import type { Component } from 'vue';
import LinkFileInput from './LinkFileInput.vue';
import type { DatasetSource } from './model';

interface SourceField {
  name: string;
  label: string;
  limit: number;
  required?: boolean;
  secret?: boolean;
  lockedAfterStart?: boolean;
  placeholder: string;
}

interface SourceUi {
  fields?: SourceField[];
  customFields?: Component;
  hint?: string;
  previewLabel?: string;
  sourceLabel?: string;
  deliveryHint?: string;
}

export const datasetSourceUi: Record<DatasetSource, SourceUi> = {
  huggingface: {
    fields: [
      {
        name: 'source',
        label: 'Hugging Face Bucket',
        limit: 400,
        required: true,
        lockedAfterStart: true,
        placeholder: '组织名/桶名，或完整 Bucket 地址',
      },
      {
        name: 'hf_token',
        label: 'Hugging Face Token',
        limit: 2048,
        secret: true,
        placeholder: '公开 Bucket 可留空',
      },
    ],
    previewLabel: '查看源桶规模',
  },
  links: {
    customFields: LinkFileInput,
    deliveryHint: '使用链接路径中的文件名，同名文件自动加编号。文件大小在下载后确认。',
  },
  nemo: {
    hint: '优先读取 data.nemoarchive.org，访问失败时切换到 NeMO Portal。',
    sourceLabel: 'data.nemoarchive.org（优先）',
    deliveryHint: '按站点原目录交付，metadatas.jsonl 保存在目录树的根部。',
  },
};
