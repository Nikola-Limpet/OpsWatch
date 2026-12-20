import { Button } from '@/components/ui/button';
import {
  NativeSelect,
  NativeSelectOption,
} from '@/components/ui/native-select';
import { useState } from 'react';
import { ArrowRight } from 'lucide-react';
import { useSnapshot } from '../../api';
import { Mascot, workPose } from '../../brand';
import {
  InvestigationLink,
  InvestigationStatus,
  investigationActive,
} from './incident-agent';
import {
  age,
  Badge,
  Empty,
  External,
  jobPresentation,
  RepairProgress,
} from '../../components';

export function RepairsPage() {
  const query = useSnapshot();
  const data = query.data;
  const [filter, setFilter] = useState('all');
  if (!data) return null;
  const jobs = data.repairs.filter(
    (job) =>
      filter === 'all' ||
      (filter === 'active'
        ? jobPresentation(job).active
        : filter === 'review'
          ? job.status === 'pr_open'
          : filter === 'blocked'
            ? ['blocked', 'interrupted'].includes(job.status)
            : [
                'pr_open',
                'merged',
                'blocked',
                'interrupted',
                'cancelled',
                'superseded',
              ].includes(job.status)),
  );
  const investigations = (data.investigations || []).filter(
    (job) =>
      filter === 'all' ||
      (filter === 'active'
        ? investigationActive(job)
        : filter === 'review'
          ? false
          : filter === 'blocked'
            ? ['failed', 'interrupted'].includes(job.status)
            : !investigationActive(job)),
  );
  const fresh = !query.isError && data.monitor.status === 'running';
  const workerOnline = fresh && data.repair_worker?.status === 'running';
  const incidents = [...data.incidents, ...(data.repair_incidents || [])];
  return (
    <section className="panel agent-workspace">
      <div className="panel-header">
        <div>
          <h2>Investigations &amp; repairs</h2>
          <p>
            {jobs.length + investigations.length} matching attempts ·{' '}
            {workerOnline
              ? 'Worker heartbeat is current'
              : 'Worker is not confirmed online'}{' '}
            · Active attempts and the latest 100 outcomes
          </p>
        </div>
        <NativeSelect
          aria-label="Filter agent work"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        >
          <NativeSelectOption value="all">All work</NativeSelectOption>
          <NativeSelectOption value="active">Active</NativeSelectOption>
          <NativeSelectOption value="review">
            Pull requests to review
          </NativeSelectOption>
          <NativeSelectOption value="blocked">
            Blocked or interrupted
          </NativeSelectOption>
          <NativeSelectOption value="completed">
            Finished attempts
          </NativeSelectOption>
        </NativeSelect>
      </div>
      {investigations.map((job) => (
        <article className="agent-row" key={job.id}>
          <div className="agent-row-heading">
            <div className="agent-identity">
              <Mascot pose={workPose(job.status)} size={44} />
              <div>
                <span className="agent-service">
                  {job.service || 'Incident investigation'}
                </span>
                <h3>{job.title || job.incident}</h3>
              </div>
            </div>
            <InvestigationStatus job={job} />
          </div>
          <div className="agent-row-meta">
            <span className="mono">{job.incident}</span>
            <span>Updated {age(job.updated)}</span>
          </div>
          <p className="agent-summary">
            {job.summary ||
              'The local agent will save its investigation and proposed next steps.'}
          </p>
          <div className="agent-actions">
            <InvestigationLink job={job} />
            <Button asChild variant="outline">
              <a href={`/incidents?ref=${encodeURIComponent(job.incident)}`}>
                Inspect incident <ArrowRight data-icon="inline-end" />
              </a>
            </Button>
          </div>
        </article>
      ))}
      {jobs.map((job) => {
        const status = jobPresentation(job);
        const incident = incidents.find((item) => item.ref === job.incident);
        return (
          <article className="agent-row" key={job.id}>
            <div className="agent-row-heading">
              <div className="agent-identity">
                <Mascot pose={workPose(job.status)} size={44} />
                <div>
                  <span className="agent-service">
                    {job.service ||
                      data.services.find(
                        (service) => service.id === incident?.target,
                      )?.name ||
                      incident?.target ||
                      'Recorded service'}
                  </span>
                  <h3>{job.title || incident?.title || job.incident}</h3>
                </div>
              </div>
              <Badge status={status.tone} label={status.label} />
            </div>
            <div className="agent-row-meta">
              <span className="mono">{job.id}</span>
              <span className="mono">{job.incident}</span>
              <span>Updated {age(job.updated)}</span>
            </div>
            <p className="agent-summary">
              {job.superseded_by
                ? `Covered by ${job.superseded_by}. Original attempt: `
                : ''}
              {job.summary || 'The worker has not recorded an outcome yet.'}
            </p>
            {job.failed_check ? (
              <p className="agent-summary">
                Required check failed: <code>{job.failed_check}</code>
              </p>
            ) : null}
            {job.error ? (
              <details className="agent-failure">
                <summary>
                  {job.superseded_by
                    ? 'View original failure details'
                    : 'View failure details'}
                </summary>
                <pre>{job.error}</pre>
              </details>
            ) : null}
            <RepairProgress job={job} />
            <div className="agent-actions">
              <Button asChild variant="outline">
                <a href={`/incidents?ref=${encodeURIComponent(job.incident)}`}>
                  Inspect incident
                  <ArrowRight data-icon="inline-end" />
                </a>
              </Button>
              <External primary href={job.pr_url}>
                Review PR
              </External>
            </div>
          </article>
        );
      })}
      {!jobs.length && !investigations.length ? (
        <Empty title="No matching agent work" mascot="repairing">
          Open an incident to investigate it or start a fix. The repair worker
          validates changes in an isolated workspace and opens a draft PR for
          review. Recorded attempts appear here.
        </Empty>
      ) : null}
    </section>
  );
}
