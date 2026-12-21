import { CopyableCode } from '@/components/copy-button';
import { Hint } from '@/components/hint';
import { Badge, External, safeURL } from '../../components';
import type { Incident, PullRequestReview, Repair } from '../../types';
import { RevisionValue, verificationTone } from './incident-timeline';
import { NightlyThreadLinks } from './nightly-threads';
import { repairNextStep } from './repair-next-step';
import { ReviewFindings } from './review-findings';

export function trustedPullRequest(job: Repair | PullRequestReview) {
  const url = safeURL(job.pr_url);
  return url &&
    /^https:\/\/github\.com\/[\w-]+\/[\w.-]+\/pull\/[1-9]\d*\/?$/.test(url)
    ? url
    : null;
}

export function PullRequestLink({
  job,
}: {
  readonly job: Repair | PullRequestReview;
}) {
  const href = trustedPullRequest(job);
  if (!href) return null;
  const review = ['pr_open', 'superseded'].includes(job.status);
  return (
    <External primary={job.status === 'pr_open'} href={href}>
      {review ? 'Review PR' : 'View PR'}
    </External>
  );
}

export function originalEvidence(item: Incident) {
  const evidence = { ...item.evidence };
  delete evidence.recovery;
  return (
    Object.keys(evidence).length > 0 &&
    !(
      Object.keys(evidence).length === 1 &&
      Object.hasOwn(evidence, 'quiet_seconds')
    )
  );
}

function reviewedRetry(job: Repair, incident?: Incident) {
  if (
    incident?.status !== 'open' ||
    ['security', 'monitoring'].includes(incident.kind) ||
    !incident.repair?.available ||
    !originalEvidence(incident) ||
    job.legacy_destination ||
    job.reviewable === false ||
    job.retried_by ||
    job.superseded_by ||
    !/^RF-\d{4,}$/.test(job.id)
  )
    return false;
  if (job.status === 'closed') return Boolean(trustedPullRequest(job));
  if (job.status === 'blocked' || job.status === 'cancelled') {
    // A failed reviewed retry needs fresh confirmation of every earlier PR.
    // Only the worker can see the private publication records.
    return job.reviewable === true && !!job.retry_of && !job.pr_url;
  }
  return (
    job.status === 'interrupted' &&
    !job.pr_url &&
    ['preparing', 'coding', 'validating', 'reviewing'].includes(
      job.interrupted_phase ?? '',
    )
  );
}

export function RepairOutcome({
  job,
  incident,
  current = true,
}: {
  job: Repair;
  incident?: Incident;
  /** Earlier attempts are history. Only the latest one needs a next step. */
  current?: boolean;
}) {
  const phase = job.blocked_phase || job.interrupted_phase;
  const phases: Record<string, string> = {
    preparing: 'workspace setup',
    coding: 'coding',
    validating: 'validation',
    reviewing: 'code review',
    publishing: 'PR publication',
  };
  const failed = ['blocked', 'interrupted'].includes(job.status);
  const review = reviewedRetry(job, incident);
  const canRetry =
    !review &&
    !job.retry_of &&
    incident?.status === 'open' &&
    incident.repair?.available === true;
  const nextStep = current ? repairNextStep(job, canRetry) : null;
  return (
    <>
      <NightlyThreadLinks job={job} />
      {job.superseded_by ? (
        <p className="agent-summary">Covered by {job.superseded_by}.</p>
      ) : null}
      {job.retry_of ? (
        <p className="agent-summary">Reviewed retry of {job.retry_of}.</p>
      ) : null}
      {job.prior_pr ? (
        <p className="agent-summary">Previous PR from {job.prior_pr}.</p>
      ) : null}
      {job.retried_by ? (
        <p className="agent-summary">Retried as {job.retried_by}.</p>
      ) : null}
      {phase || job.failed_check || job.error ? (
        <div className="agent-summary wrap-anywhere">
          {phase ? <p>Stopped during {phases[phase] ?? phase}.</p> : null}
          {job.failed_check ? (
            <p>
              Failed check · <code>{job.failed_check}</code>
            </p>
          ) : null}
          {job.error ? (
            <p className="whitespace-pre-wrap">{job.error}</p>
          ) : null}
        </div>
      ) : null}
      {nextStep ? (
        <p className="agent-summary">
          <strong>
            {job.status === 'blocked' ? 'Next step' : 'In progress'} ·{' '}
          </strong>
          <span>{nextStep}</span>
        </p>
      ) : null}
      {job.legacy_destination ? (
        <p className="agent-summary">
          This older repair has no verified destination. Inspect the branch and
          PR before deciding what to do next.
        </p>
      ) : review ? (
        <p className="agent-summary wrap-anywhere">
          Inspect the branch and GitHub PRs first. To retry after review, run
          locally{' '}
          <CopyableCode
            text={`opswatch retry-repair ${job.id} --reviewed`}
            label="Copy retry command"
          />
        </p>
      ) : (job.status === 'interrupted' || job.reviewable === false) &&
        !job.retried_by &&
        !job.superseded_by ? (
        <p className="agent-summary">
          Inspect the branch and GitHub PRs before taking further action.
        </p>
      ) : null}
      {job.summary && job.summary !== job.error ? (
        <p className="agent-summary">
          {failed ? <strong>Unverified agent notes · </strong> : null}
          <span className="whitespace-pre-wrap">{job.summary}</span>
        </p>
      ) : null}
      {job.check_count ? (
        <p className="agent-summary">
          {job.check_count} required{' '}
          {job.check_count === 1 ? 'check' : 'checks'} passed
        </p>
      ) : null}
      {job.reviews?.length && job.commit_sha ? (
        <p className="agent-summary">
          Reviews apply to the original repair commit{' '}
          <CopyableCode text={job.commit_sha} label="Copy commit SHA">
            <Hint label={job.commit_sha}>
              <code>{job.commit_sha.slice(0, 8)}</code>
            </Hint>
          </CopyableCode>
        </p>
      ) : null}
      {job.merge_commit_sha ? (
        <p className="agent-summary">
          Merge commit{' '}
          <Hint label={job.merge_commit_sha}>
            <code>{job.merge_commit_sha.slice(0, 8)}</code>
          </Hint>
          .
        </p>
      ) : null}
      {job.verification ? (
        <div className="agent-summary timeline-verification-inline">
          <div className="timeline-verification-inline-head">
            <Badge
              status={verificationTone(job.verification.status)}
              label={job.verification.label}
            />
            {job.verification.provider_revision ? (
              <RevisionValue revision={job.verification.provider_revision} />
            ) : null}
          </div>
          {job.verification.summary ? <p>{job.verification.summary}</p> : null}
          {job.verification.last_known_working_revision ? (
            <p>
              Last known working revision:{' '}
              <RevisionValue
                revision={job.verification.last_known_working_revision}
              />
            </p>
          ) : null}
        </div>
      ) : null}
      <ReviewFindings
        reviews={job.reviews}
        reviewing={job.status === 'reviewing'}
        round={job.review_round}
      />
    </>
  );
}
