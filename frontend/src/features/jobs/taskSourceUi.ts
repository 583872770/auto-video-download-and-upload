import { defineAsyncComponent } from 'vue';
import type { CustomerTask } from './contracts';

export type TaskSource = CustomerTask['task_type'];

const datasetUi = {
  detail: defineAsyncComponent(() => import('./datasets/DatasetJobDetail.vue')),
  form: defineAsyncComponent(() => import('./datasets/DatasetJobForm.vue')),
  adminOnly: true,
  afterCreateTab: '',
  createHint: '创建后进入任务详情确认配置，再从下载工作台选择实例并启动。',
};

export const taskSourceUi = {
  youtube: {
    detail: defineAsyncComponent(() => import('./video/JobDetail.vue')),
    form: defineAsyncComponent(() => import('./video/JobForm.vue')),
    adminOnly: false,
    afterCreateTab: 'videos',
    createHint: '创建后进入任务详情添加视频，再从下载工作台选择实例并启动。',
  },
  huggingface: datasetUi,
  nemo: datasetUi,
  links: {
    ...datasetUi,
    afterCreateTab: 'files',
    createHint: '导入 TXT 后可核对文件清单，再从下载工作台选择实例并启动。',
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
