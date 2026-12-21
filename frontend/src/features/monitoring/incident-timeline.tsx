import { AlertTriangle, CheckCircle2, Info } from 'lucide-react';
import { Hint } from '@/components/hint';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Badge, safeURL, timestamp } from '../../components';
import type {
  DeploymentRevision,
  Health,
  IncidentTimeline,
  TimelineStep,
} from '../../types';

export function verificationTone(status?: string | null): Health {
  switch (status) {
    case 'verified':
    case 'passed':
      return 'healthy';
    case 'probe_failed':
    case 'failed':
    case 'rolled_back':
    case 'recurred':
      return 'critical';
    case 'coverage_incomplete':
    case 'monitor_stopped':
    case 'manual_verification_required':
    case 'manual':
    case 'warning':
      return 'warning';
    default:
      return 'unknown';
  }
}

export function CommitSha({ sha }: { readonly sha?: string | null }) {
  if (!sha) return <span className="muted">Not recorded</span>;
  return (
    <Hint label={sha}>
      <code className="mono">{sha.slice(0, 8)}</code>
    </Hint>
  );
}

export function RevisionValue({
  revision,
  empty = 'Unavailable',
}: {
  readonly revision?: DeploymentRevision | null;
  readonly empty?: string;
}) {
  if (!revision || (!revision.deployment_id && !revision.commit_sha))
    return <span className="muted">{empty}</span>;
  return (
    <span className="timeline-revision">
      {revision.deployment_id ? (
        <code className="mono">{revision.deployment_id}</code>
      ) : null}
      {revision.deployment_id && revision.commit_sha ? ' · ' : null}
      {revision.commit_sha ? <CommitSha sha={revision.commit_sha} /> : null}
      {revision.state ? <span className="muted"> ({revision.state})</span> : null}
    </span>
  );
}

function stepIdentifiers(step: TimelineStep) {
  const ids = step.identifiers || {};
  const pills: { key: string; label: string; value: string; full?: string; href?: string }[] = [];
  if (typeof ids.repair_ref === 'string')
    pills.push({ key: 'repair', label: 'Repair', value: ids.repair_ref });
  if (typeof ids.reviewed_commit === 'string')
    pills.push({
      key: 'reviewed',
      label: 'Reviewed',
      value: ids.reviewed_commit.slice(0, 8),
      full: ids.reviewed_commit,
    });
  if (typeof ids.merge_commit === 'string')
    pills.push({
      key: 'merge',
      label: 'Merge',
      value: ids.merge_commit.slice(0, 8),
      full: ids.merge_commit,
    });
  if (typeof ids.deployment_id === 'string')
    pills.push({ key: 'deploy', label: 'Deployment', value: ids.deployment_id });
  if (typeof ids.commit_sha === 'string')
    pills.push({
      key: 'deploy-sha',
      label: 'Revision',
      value: ids.commit_sha.slice(0, 8),
      full: ids.commit_sha,
    });
  if (typeof ids.last_working_deployment_id === 'string')
    pills.push({
      key: 'working',
      label: 'Last working',
      value: ids.last_working_deployment_id,
      full:
        typeof ids.last_working_commit_sha === 'string'
          ? `${ids.last_working_deployment_id} · ${ids.last_working_commit_sha}`
          : ids.last_working_deployment_id,
    });
  if (typeof ids.pr_url === 'string') {
    const href = safeURL(ids.pr_url);
    if (
      href &&
      /^https:\/\/github\.com\/[\w-]+\/[\w.-]+\/pull\/[1-9]\d*\/?$/.test(href)
    ) {
      const number = href.match(/\/pull\/(\d+)/)?.[1];
      pills.push({
        key: 'pr',
        label: 'PR',
        value: number ? `#${number}` : 'Pull request',
        href,
      });
    }
  }
  return pills;
}

export function IncidentTimelineSection({
  timeline,
  timezone,
  onSelect,
}: {
  readonly timeline?: IncidentTimeline | null;
  readonly timezone: string;
  readonly onSelect?: (ref: string) => void;
}) {
  if (!timeline) return null;
  const recurrence = timeline.recurrence;
  const linkedIncident =
    timeline.prior_incident_ref && timeline.prior_incident_ref !== timeline.incident_ref
      ? timeline.prior_incident_ref
      : recurrence && recurrence.incident_ref !== timeline.incident_ref
        ? recurrence.incident_ref
        : recurrence && recurrence.prior_incident_ref !== timeline.incident_ref
          ? recurrence.prior_incident_ref
          : null;
  const lastWorking =
    recurrence?.last_known_working_revision ?? timeline.last_known_working_revision;
  const tone = verificationTone(timeline.status);
  return (
    <section
      className="detail-section timeline-section"
      aria-label="Incident timeline"
    >
      <div className="section-heading">
        <h3>Incident timeline</h3>
        <Badge status={tone} label={timeline.label} />
      </div>
      {timeline.summary ? <p>{timeline.summary}</p> : null}
      {recurrence ? (
        <Alert variant="destructive" className="timeline-callout">
          <AlertTriangle aria-hidden="true" />
          <AlertDescription className="timeline-callout-body">
            <p>
              <strong>
                {recurrence.after_verified_recovery
                  ? 'Failure recurred after verified recovery.'
                  : 'Same failure returned after an earlier repair.'}
              </strong>{' '}
              Linked to{' '}
              <code className="mono">{recurrence.prior_repair_ref}</code> and{' '}
              <code className="mono">{recurrence.prior_incident_ref}</code>.
            </p>
            {lastWorking ? (
              <p>
                Last known working revision:{' '}
                <RevisionValue revision={lastWorking} />
                {lastWorking.observed_at
                  ? ` · ${lastWorking.source === 'verified_recovery' ? 'verified' : 'observed'} ${timestamp(lastWorking.observed_at, timezone)}`
                  : null}
              </p>
            ) : null}
            {recurrence.auto_repair_paused ? (
              <p>
                Duplicate automatic repair attempts are paused while you review
                this recurrence.
              </p>
            ) : null}
            {linkedIncident && onSelect ? (
              <div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => onSelect(linkedIncident)}
                >
                  Open linked incident {linkedIncident}
                </Button>
              </div>
            ) : null}
          </AlertDescription>
        </Alert>
      ) : null}
      {!recurrence && timeline.manual_verification_required ? (
        <Alert className="timeline-callout">
          <Info aria-hidden="true" />
          <AlertDescription>
            Manual verification required. A quiet log stream alone cannot confirm
            that the failing operation works in {timeline.environment}.
          </AlertDescription>
        </Alert>
      ) : null}
      {!recurrence && timeline.status === 'verified' ? (
        <Alert className="timeline-callout timeline-callout-verified">
          <CheckCircle2 aria-hidden="true" />
          <AlertDescription>
            Deployment revision, fresh probes, and source coverage confirmed
            recovery
            {timeline.verified_at
              ? ` at ${timestamp(timeline.verified_at, timezone)}`
              : ''}
            .
          </AlertDescription>
        </Alert>
      ) : null}
      <dl className="timeline-facts">
        <div>
          <dt>Target · Environment</dt>
          <dd>
            <span className="mono">{timeline.target}</span> ·{' '}
            {timeline.environment}
          </dd>
        </div>
        <div>
          <dt>Incident · Repair</dt>
          <dd>
            <code className="mono">{timeline.incident_ref}</code>
            {timeline.repair_ref ? (
              <>
                {' '}
                · <code className="mono">{timeline.repair_ref}</code>
              </>
            ) : null}
          </dd>
        </div>
        <div>
          <dt>Reviewed commit</dt>
          <dd>
            <CommitSha sha={timeline.reviewed_commit} />
            {timeline.merge_commit &&
            timeline.merge_commit !== timeline.reviewed_commit ? (
              <span className="muted">
                {' '}
                · merge <CommitSha sha={timeline.merge_commit} />
              </span>
            ) : null}
          </dd>
        </div>
        <div>
          <dt>Provider deployment revision</dt>
          <dd>
            <RevisionValue
              revision={timeline.provider_revision}
              empty={
                timeline.status === 'unknown'
                  ? 'Provider link unavailable'
                  : 'Awaiting deployment'
              }
            />
          </dd>
        </div>
      </dl>
      <ol
        className="timeline-steps"
        aria-label="Incident verification timeline"
      >
        {timeline.steps.map((step) => {
          const stepTone = verificationTone(step.status);
          const pills = stepIdentifiers(step);
          return (
            <li
              key={step.key}
              className="timeline-step"
              data-step-status={stepTone}
            >
              <span className={`dot ${stepTone}`} aria-hidden="true" />
              <div className="timeline-step-body">
                <div className="timeline-step-head">
                  <strong>{step.title}</strong>
                  <Badge status={stepTone} label={step.label} />
                  {step.at ? (
                    <time>{timestamp(step.at, timezone)}</time>
                  ) : null}
                </div>
                <p>{step.detail}</p>
                {pills.length ? (
                  <div className="timeline-step-ids">
                    {pills.map((pill) =>
                      pill.href ? (
                        <a
                          key={pill.key}
                          className="timeline-id-pill"
                          href={pill.href}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          <span>{pill.label}</span>{' '}
                          <code className="mono">{pill.value}</code>
                        </a>
                      ) : pill.full ? (
                        <Hint key={pill.key} label={pill.full}>
                          <span className="timeline-id-pill">
                            <span>{pill.label}</span>{' '}
                            <code className="mono">{pill.value}</code>
                          </span>
                        </Hint>
                      ) : (
                        <span key={pill.key} className="timeline-id-pill">
                          <span>{pill.label}</span>{' '}
                          <code className="mono">{pill.value}</code>
                        </span>
                      ),
                    )}
                  </div>
                ) : null}
              </div>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
