import type { StorageMode } from './features/jobs/storage/modes';
import type { ConfigKey } from './generated/config';

export interface DatasetSourceCapabilities {
  storageModes: StorageMode[];
  defaultMode: StorageMode;
  localDirectory: string;
  fixedCloudDirectory: string;
  concurrentScan: boolean;
  concurrencyKey: ConfigKey;
}

export interface Bootstrap {
  csrf: string;
  fleetEnabled: boolean;
  role: 'admin' | 'operator' | 'viewer';
  version: string;
  taskStorageRoot: string;
  datasetSources: Record<string, DatasetSourceCapabilities>;
}

export function bootstrap(): Bootstrap {
  const source = document.getElementById('frontend-bootstrap');
  if (!source?.textContent) throw new Error('页面初始化信息缺失，请刷新页面。');
  return JSON.parse(source.textContent) as Bootstrap;
}
