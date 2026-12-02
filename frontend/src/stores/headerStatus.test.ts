import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { api } from '../api';
import { useInstances } from './instances';
import { useHeaderStatus, type HeaderStatus } from './headerStatus';
import type { InstanceInfo } from '../api/types';
import type { LiveWorkbench } from '../features/workbench/contracts';

vi.mock('../api', () => ({ api: { request: vi.fn() } }));
vi.mock('../bootstrap', () => ({ bootstrap: () => ({ fleetEnabled: true, role: 'admin' }) }));
const request = vi.mocked(api.request);
const time = Date.now() / 1000;
function snapshot(overrides: Partial<HeaderStatus> = {}): HeaderStatus {
  return {
    selected_job_id: 'job-a',
    paused: false,
    online: true,
    running: 1,
    queued: 3,
    active_tasks: [],
    job: { id: 'job-a', name: 'A', queued: 3, running: 1, archived: false, deleted: false },
    error: '',
    session: { output_mbps: 19.2 },
    transfer_summary: { time, transferring: 1, measured: 1, speed: 38600000 },
    account_summary: { sample_time: time, accounts: [] },
    ...overrides,
  } as HeaderStatus;
}
function liveSnapshot(speed = 38600000): LiveWorkbench {
  return {
    time,
    paused: false,
    rows: [],
    counts: { downloading: 1, pending_transfer: 0, pending_start: 0, disk_wait: 0, idle: 0 },
    disk_waiting: { download: 1, processing: 0 },
    queue: { processing: 0, retry: 0, ready: 0 },
    transfer_summary: { time, transferring: 1, measured: speed ? 1 : 0, speed },
  };
}
beforeEach(() => {
  setActivePinia(createPinia());
  vi.resetAllMocks();
  vi.stubGlobal('location', new URL('http://localhost/?instance_id=alpha'));
  vi.stubGlobal('localStorage', { getItem: vi.fn(), setItem: vi.fn() });
  vi.stubGlobal('history', { replaceState: vi.fn() });
  const instances = useInstances();
  instances.items = [
    { id: 'alpha', name: '洛杉矶' },
    { id: 'beta', name: '东京' },
  ] as InstanceInfo[];
  instances.select('alpha');
});
describe('shared header execution state', () => {
  it('uses the current dataset selection for the switch and resumes a paused dataset', async () => {
    location.pathname = '/workbench';
    const store = useHeaderStatus();
    const dataset = {
      id: 'dataset-a',
      name: 'Dataset',
      paused: 0,
      state: 'draft',
      selected_here: true,
    } as NonNullable<HeaderStatus['dataset']>;
    request.mockResolvedValueOnce(snapshot({ dataset, job: null }));
    await store.refresh();
    expect(store.canStart).toBe(true);
    expect(store.canStop).toBe(false);
    request
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce(
        snapshot({ dataset: { ...dataset, state: 'transferring' }, job: null }),
      );
    await store.control('start');
    expect(store.enabled).toBe(true);
    request
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce(
        snapshot({ dataset: { ...dataset, state: 'transferring', paused: 1 }, job: null }),
      );
    await store.control('pause');
    location.pathname = '/jobs';
    request.mockResolvedValueOnce(
      snapshot({ dataset: { ...dataset, state: 'transferring', paused: 1 }, job: null }),
    );
    await store.refresh();
    expect(store.selection).toBe(dataset.id);
    expect(request.mock.lastCall?.[0]).toBe('/api/jobs/workbench?summary=1&job_id=dataset-a');
    request
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce(
        snapshot({ dataset: { ...dataset, state: 'transferring' }, job: null }),
      );
    await store.control('start');
    expect(request.mock.calls.filter(([, options]) => options?.method === 'POST')).toEqual(
      ['start', 'pause', 'start'].map((action) => [
        '/api/jobs/datasets/dataset-a/control',
        { method: 'POST', scope: expect.objectContaining({ id: 'alpha' }), body: { action } },
      ]),
    );
  });
  it('shows selected-instance rates in MB/s and pauses via the existing workbench API', async () => {
    request.mockResolvedValueOnce(snapshot());
    const store = useHeaderStatus();
    await store.refresh();
    request.mockResolvedValueOnce(liveSnapshot());
    await store.refreshLive();
    expect(store.enabled).toBe(true);
    expect(store.download).toBe(38.6);
    expect(store.output).toBe(2.4);
    request.mockResolvedValueOnce({}).mockResolvedValueOnce(snapshot({ paused: true }));
    await store.control('pause');
    expect(request).toHaveBeenCalledWith(
      '/api/jobs/workbench',
      expect.objectContaining({
        method: 'POST',
        body: { action: 'pause', job_id: 'job-a' },
        scope: expect.objectContaining({ id: 'alpha' }),
      }),
    );
    expect(store.enabled).toBe(false);
    expect(store.label).toBe('收尾中');
  });
  it('uses dataset metrics from the selected instance and clears them on an instance switch', async () => {
    location.pathname = '/workbench';
    const store = useHeaderStatus();
    const dataset = {
      id: 'dataset-a',
      state: 'scanning',
      completed_bytes: 0,
      transfer_started_at: null,
      finished_at: null,
    } as NonNullable<HeaderStatus['dataset']>;
    request.mockResolvedValueOnce(snapshot({ dataset, job: null }));
    await store.refresh();
    expect(store.download).toBeNull();
    expect(store.output).toBeNull();
    request.mockResolvedValueOnce(
      snapshot({
        job: null,
        dataset,
        dataset_metrics: { download_bps: 2000000, output_mbps: 3.2 },
      }),
    );
    await store.refresh();
    expect(store.download).toBe(2);
    expect(store.output).toBe(0.4);
    request.mockResolvedValueOnce(
      snapshot({ job: null, dataset, dataset_metrics: { download_bps: 0, output_mbps: 0 } }),
    );
    useInstances().select('beta');
    expect(store.download).toBeNull();
    expect(store.output).toBeNull();
    await vi.waitFor(() => expect(store.selection).toBe(dataset.id));
    expect(store.download).toBe(0);
    expect(store.output).toBe(0);
  });
  it('selecting a task only previews it; empty, offline and stale states cannot start', async () => {
    const store = useHeaderStatus();
    request.mockResolvedValue(snapshot({ selected_job_id: null, job: null, paused: true }));
    await store.refresh();
    await store.control('start');
    expect(store.canStart).toBe(false);
    request.mockResolvedValue(snapshot());
    await store.refresh();
    request.mockResolvedValue(
      snapshot({ selected_job_id: 'job-a', job: { ...snapshot().job!, id: 'job-b' } }),
    );
    await store.choose('job-b');
    expect(store.enabled).toBe(false);
    expect(store.canStart).toBe(true);
    expect(request.mock.calls.every(([, options]) => options?.method !== 'POST')).toBe(true);
    store.now = time + 31;
    expect(store.canStart).toBe(false);
    request.mockResolvedValue(snapshot({ online: false }));
    await store.refresh();
    expect(store.canPause).toBe(false);
    expect(store.canStop).toBe(false);
    expect(store.output).toBeNull();
  });
  it('discards a late response from the previous instance', async () => {
    let old!: (value: HeaderStatus) => void;
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          old = resolve;
        }),
    );
    const store = useHeaderStatus();
    const pending = store.refresh();
    request.mockResolvedValueOnce(
      snapshot({
        selected_job_id: null,
        job: null,
        paused: true,
        transfer_summary: { time, transferring: 0, measured: 0, speed: 0 },
      }),
    );
    useInstances().select('beta');
    await vi.waitFor(() => expect(store.data?.job).toBeNull());
    old(snapshot());
    await pending;
    expect(store.selection).toBe('');
    expect(store.download).toBeNull();
    expect(store.enabled).toBe(false);
  });
  it('uses account-state rules for cooldowns, excludes aliases and expires old samples', async () => {
    const cooling = {
      id: 'cool',
      name: '',
      known: true,
      state: 'cooldown',
      tasks: [],
      reasons: [{ code: 'account_cooldown', label: '', until: time + 100 }],
    };
    request.mockResolvedValue(
      snapshot({
        account_summary: {
          sample_time: time,
          accounts: [
            cooling,
            { ...cooling, id: 'alias', shared_with: 'cool' },
            {
              ...cooling,
              id: 'busy',
              tasks: [{ task_id: 't', title: '', stage: 'downloading', transfer_reserved: true }],
            },
            { ...cooling, id: 'manual', state: 'manual' },
          ],
        },
      }),
    );
    const store = useHeaderStatus();
    await store.refresh();
    request.mockResolvedValueOnce(liveSnapshot());
    await store.refreshLive();
    expect(store.cooling).toBe(1);
    store.now = time + 21;
    expect(store.cooling).toBe(1);
    request.mockRejectedValueOnce(new Error('读取超时'));
    await store.refresh();
    expect(store.label).toBe('已启动');
    expect(store.download).toBeNull();
    expect(store.output).toBe(2.4);
    expect(store.canPause).toBe(false);
    store.now = time + 91;
    expect(store.label).toBe('待更新');
    expect(store.download).toBeNull();
    expect(store.output).toBeNull();
    expect(store.cooling).toBeNull();
  });

  it('shows zero while a transfer has no measured sample yet', async () => {
    request.mockResolvedValueOnce(snapshot()).mockResolvedValueOnce(liveSnapshot(0));
    const store = useHeaderStatus();
    await store.refresh();
    await store.refreshLive();
    expect(store.download).toBe(0);
  });

  it('uses the successful response receipt for freshness', async () => {
    request.mockResolvedValueOnce(
      snapshot({
        transfer_summary: { time: time - 120, transferring: 1, measured: 1, speed: 38600000 },
      }),
    );
    const store = useHeaderStatus();
    await store.refresh();
    expect(store.fresh).toBe(true);
    expect(store.download).toBeNull();
  });
});
