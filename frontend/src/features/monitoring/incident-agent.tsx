import { Button } from '@/components/ui/button';
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';
import { ArrowRight } from 'lucide-react';
import { AppLink } from '@/components/app-link';
import { action } from '../../api';
import { Badge } from '../../components';
import type { Incident, Investigation, Snapshot } from '../../types';

export function investigationActive(job?: Investigation) {
  return Boolean(job && ['queued', 'running'].includes(job.status));
}
export function InvestigationStatus({ job }: { job: Investigation }) {
  const labels: Record<string, string> = {
    queued: 'Queued',
    running: 'Investigating',
    succeeded: 'Findings ready',
    failed: 'Needs attention',
    interrupted: 'Interrupted',
    cancelled: 'Cancelled',
  };
  return (
    <Badge
      status={
        job.status === 'succeeded'
          ? 'healthy'
          : investigationActive(job)
            ? 'unknown'
            : 'warning'
      }
      label={labels[job.status] || job.status}
    />
  );
}
export function InvestigationLink({ job }: { job: Investigation }) {
  return (
    <Button asChild variant="outline">
      <AppLink href={`/studio?session=${encodeURIComponent(job.session_id)}`}>
        Open investigation{' '}
        <ArrowRight data-icon="inline-end" aria-hidden="true" />
      </AppLink>
    </Button>
  );
}
export function useIncidentInvestigation(item: Incident, data: Snapshot) {
  const client = useQueryClient();
  const job = data.investigations?.find(
    (candidate) => candidate.incident === item.ref,
  );
  const active = investigationActive(job);
  const mutationKey = ['incident-work', item.ref, 'investigate'];
  const pending = useIsMutating({ mutationKey }) > 0;
  const start = useMutation({
    mutationKey,
    retry: false,
    mutationFn: () =>
      action<{
        session: { id: string };
        job: { id: string; status: string; updated: number };
      }>('/api/studio/actions', {
        action: 'incident_investigate',
        payload: { incident_ref: item.ref },
      }),
    onSuccess: (result) => {
      const queued: Investigation = {
        id: result.job.id,
        incident: item.ref,
        session_id: result.session.id,
        status: result.job.status,
        updated: result.job.updated,
        summary: '',
        title: item.title,
      };
      client.setQueryData<Snapshot>(['snapshot'], (previous) =>
        previous
          ? {
              ...previous,
              investigations: [
                queued,
                ...(previous.investigations || []).filter(
                  (candidate) => candidate.id !== queued.id,
                ),
              ],
            }
          : previous,
      );
      void client.invalidateQueries({ queryKey: ['studio', 'overview'] });
    },
  });
  return { start, job, active, pending };
}
