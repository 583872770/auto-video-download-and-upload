import { shallowReactive, reactive, markRaw } from 'vue';
import { api } from '../../../api';
import { datasetEndpoint } from './model';
import { gzipChunk, linkChunk } from './linkChunks';

export const importsEndpoint = datasetEndpoint + '/link-imports';
interface Session {
  id: string;
  name: string;
  file: File;
  limit: number;
  received: number;
  running: boolean;
  error: string;
  controller: AbortController;
}

// 上传由当前标签页持有，切换路由和关闭新增任务弹窗都不会释放正在读取的 File。
export const transfers = shallowReactive(new Map<string, Session>());
function beforeUnload(event: BeforeUnloadEvent) {
  event.preventDefault();
  event.returnValue = true;
}

export function forget(id: string) {
  transfers.get(id)?.controller.abort();
  transfers.delete(id);
  if (!transfers.size) window.removeEventListener('beforeunload', beforeUnload);
}

export async function beginUpload(
  file: File,
  fields: { name: string; customer: string; storage: unknown },
) {
  const started = await api.request<{ id: string; chunk_bytes: number }>(importsEndpoint, {
    method: 'POST',
    body: { ...fields, source_type: 'links', size: file.size },
  });
  const session = reactive({
    id: started.id,
    name: fields.name,
    file: markRaw(file),
    limit: started.chunk_bytes,
    received: 0,
    running: false,
    error: '',
    controller: markRaw(new AbortController()),
  });
  transfers.set(session.id, session);
  window.addEventListener('beforeunload', beforeUnload);
  void resume(session.id);
  return session.id;
}

export async function resume(id: string) {
  const session = transfers.get(id);
  if (!session || session.running) return;
  session.running = true;
  session.error = '';
  const { signal } = session.controller;
  try {
    while (session.received < session.file.size) {
      const offset = session.received;
      const part = await linkChunk(session.file, offset, session.limit);
      const body = await gzipChunk(part);
      if (signal.aborted) return;
      const result = await api.request<{ received: number }>(
        importsEndpoint + '/' + id + '?offset=' + offset,
        {
          method: 'POST',
          headers: { 'Content-Type': body.type || 'application/octet-stream' },
          body,
          signal,
        },
      );
      if (signal.aborted) return;
      if (result.received !== offset + part.size) throw new Error('上传进度异常，请检查任务中心。');
      session.received = result.received;
    }
    forget(id);
  } catch (cause) {
    if (!signal.aborted) session.error = cause instanceof Error ? cause.message : String(cause);
  } finally {
    session.running = false;
  }
}
