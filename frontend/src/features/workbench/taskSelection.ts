import { api } from '../../api';
import type { RequestScope } from '../../api/client';

export function saveTaskSelection(
  jobId: string | null,
  expectedJobId: string | null,
  target: RequestScope | string,
) {
  return api.request<{ selected_job_id: string | null }>('/api/jobs/workbench/selection', {
    method: 'PUT',
    body: { job_id: jobId, expected_job_id: expectedJobId },
    ...(typeof target === 'string' ? { headers: { 'X-Instance-ID': target } } : { scope: target }),
  });
}
