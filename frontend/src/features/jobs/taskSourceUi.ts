import { defineAsyncComponent } from 'vue';
import type { CustomerTask } from './contracts';

export type TaskSource = CustomerTask['task_type'];

export const taskSourceUi = {
  youtube: {
    detail: defineAsyncComponent(() => import('./JobDetail.vue')),
    form: defineAsyncComponent(() => import('./JobForm.vue')),
    adminOnly: false,
    afterCreateTab: 'videos',
    createHint: '创建后进入任务详情添加视频，再从下载工作台选择实例并启动。',
  },
  huggingface: {
    detail: defineAsyncComponent(() => import('./DatasetJobDetail.vue')),
    form: defineAsyncComponent(() => import('./DatasetJobForm.vue')),
    adminOnly: true,
    afterCreateTab: '',
    createHint: '创建后进入任务详情确认配置，再从下载工作台选择实例并启动。',
  },
  nemo: {
    detail: defineAsyncComponent(() => import('./DatasetJobDetail.vue')),
    form: defineAsyncComponent(() => import('./NemoJobForm.vue')),
    adminOnly: true,
    afterCreateTab: '',
    createHint: '优先读取 NeMO Portal，任务完成后按项目和模态写入 KS3。',
  },
} satisfies Record<
  TaskSource,
  {
    detail: unknown;
    form: unknown;
    adminOnly: boolean;
    afterCreateTab: string;
    createHint: string;
  }
>;
