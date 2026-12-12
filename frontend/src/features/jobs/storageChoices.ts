export const cloudStorageModes = ['oss', 'tos', 'ks3'] as const;
export const nemoDeliveryDirectory = 'nemoarchive/data.nemoarchive.org';
export type StorageMode = 'local' | 'test' | (typeof cloudStorageModes)[number];

export function isCloudStorage(mode: string) {
  return cloudStorageModes.some((cloud) => cloud === mode);
}

export const storageNames: Record<string, string> = {
  local: '本地保存',
  oss: '阿里云 OSS',
  tos: '火山云 TOS',
  ks3: '金山云 KS3',
  test: '测试处理',
};
