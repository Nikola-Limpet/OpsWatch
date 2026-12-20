import { Button } from '@/components/ui/button';
import {
  NativeSelect,
  NativeSelectOption,
} from '@/components/ui/native-select';
import { useRef, useState } from 'react';
import { ArrowRight } from 'lucide-react';
import { PullRequestLink, RepairOutcome } from './repair-outcome';
import { useSnapshot } from '../../api';
import { agentWork } from './work-status';
import {
  ReviewForm,
  type ReviewFormHandle,
  reviewTarget,
  PullRequestReviewRow,
} from './pull-request-review';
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
  jobPresentation,
  RepairProgress,
} from '../../components';

export function RepairsPage() {
  const query = useSnapshot();
  const data = query.data;
  const [filter, setFilter] = useState('all');
  const form = useRef<ReviewFormHandle>(null);
  if (!data) return null;
  const jobs = agentWork(data)
    .filter(({ job, active, review, blocked }) => {
      switch (filter) {
        case 'active':
          return active;
        case 'review':
          return review;
        case 'pr_reviews':
          return 'number' in job;
        case 'blocked':
          return blocked;
        case 'completed':
          return !active && job.status !== 'pr_open';
        default:
          return true;
      }
    })
    .sort(
      (a, b) =>
        Number(b.active) - Number(a.active) || b.job.updated - a.job.updated,
    );
  const fresh = !query.isError && data.monitor.status === 'running';
  const workerOnline =
    !query.isError && data.repair_worker?.status === 'running';
  const incidents = [...data.incidents, ...(data.repair_incidents || [])];
  return (
    <section className="panel agent-workspace">
      <div className="panel-header">
        <div>
          <h2>Investigations, repairs &amp; reviews</h2>
          <p>
            {jobs.length} matching attempts ·{' '}
            {workerOnline
              ? 'Repair worker heartbeat is current'
              : 'Repair worker is not confirmed online'}{' '}
            · Active attempts and recent outcomes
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
          <NativeSelectOption value="pr_reviews">
            Local PR reviews
          </NativeSelectOption>
          <NativeSelectOption value="blocked">
            Blocked or interrupted
          </NativeSelectOption>
          <NativeSelectOption value="completed">
            Finished attempts
          </NativeSelectOption>
        </NativeSelect>
      </div>
      <ReviewForm
        ref={form}
        data={data}
        fresh={fresh || workerOnline}
        onQueued={() => setFilter('pr_reviews')}
      />
      {jobs.map(({ job, current, linked }) => {
        if ('number' in job)
          return (
            <PullRequestReviewRow
              key={job.id}
              job={job}
              current={current}
              data={data}
              linked={linked}
              showRepairActions={filter === 'review'}
            />
          );
        if ('session_id' in job)
          return (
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
                  <a
                    href={`/incidents?ref=${encodeURIComponent(job.incident)}`}
                  >
                    Inspect incident <ArrowRight data-icon="inline-end" />
                  </a>
                </Button>
              </div>
            </article>
          );
        const target = reviewTarget(job, data);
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
            <RepairOutcome
              job={job}
              incident={
                fresh &&
                current &&
                !data.investigations?.some(
                  (item) =>
                    item.incident === job.incident && investigationActive(item),
                )
                  ? data.incidents.find((item) => item.ref === job.incident)
                  : undefined
              }
            />
            <RepairProgress job={job} />
            <div className="agent-actions">
              <Button asChild variant="outline">
                <a href={`/incidents?ref=${encodeURIComponent(job.incident)}`}>
                  Inspect incident
                  <ArrowRight data-icon="inline-end" />
                </a>
              </Button>
              {target ? (
                <Button
                  variant="outline"
                  onClick={() => form.current?.prefill(target)}
                >
                  Use in local review
                </Button>
              ) : null}
              <PullRequestLink job={job} />
            </div>
          </article>
        );
      })}
      {!jobs.length ? (
        <Empty title="No matching agent work" mascot="repairing">
          {filter === 'all'
            ? 'Open an incident to investigate it or start a fix. Validated repairs need both code reviews to pass before the worker opens a draft PR.'
            : 'Choose another filter to see other attempts.'}
        </Empty>
      ) : null}
    </section>
  );
}
