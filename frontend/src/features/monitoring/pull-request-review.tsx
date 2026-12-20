import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Field, FieldLabel } from '@/components/ui/field';
import { Hint } from '@/components/hint';
import { SelectMenu } from '@/components/select-menu';
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';
import { GitPullRequest } from 'lucide-react';
import { useImperativeHandle, useRef, useState, type Ref } from 'react';
import { action } from '../../api';
import { Mascot, workPose } from '../../brand';
import { age, Badge } from '../../components';
import type { PullRequestReview, Repair, Snapshot } from '../../types';
import { PullRequestLink, trustedPullRequest } from './repair-outcome';
import { ReviewFindings } from './review-findings';
import { workActive } from './work-status';

type ReviewTarget = { repository: string; number: number };

export function reviewTarget(job: Repair, data: Snapshot): ReviewTarget | null {
  if (job.status !== 'pr_open') return null;
  const url = trustedPullRequest(job);
  if (!url) return null;
  const [, owner, name, , number] = new URL(url).pathname.split('/');
  const repo = data.review_repositories?.find(
    (item) => item.github.toLowerCase() === `${owner}/${name}`.toLowerCase(),
  );
  return repo && number.length <= 9
    ? { repository: repo.id, number: Number(number) }
    : null;
}

export type ReviewFormHandle = { prefill(target: ReviewTarget): void };

function AutomaticReviewStatus({
  settings,
  online,
}: {
  readonly settings: Snapshot['auto_reviews'];
  readonly online: boolean;
}) {
  if (!settings?.enabled) return null;
  if (!online)
    return (
      <p className="warning">
        Automatic reviews will resume when the repair worker reconnects.
      </p>
    );

  const scan = settings.last_scan;
  const limit = `${settings.max_per_day} per 24 hours`;
  const warnings = [];
  if (scan?.failed) {
    const noun = scan.failed === 1 ? 'repository' : 'repositories';
    warnings.push(
      `The automatic PR scan failed for ${scan.failed} ${noun}. Check GitHub access. The worker will retry.`,
    );
  }
  if (scan?.limit_reached)
    warnings.push(
      `Automatic reviews paused at the shared limit of ${limit}. Eligible PRs will be checked again when a slot opens.`,
    );
  if (warnings.length)
    return (
      <output className="warning" aria-label="Automatic PR reviews">
        {warnings.join(' ')}
      </output>
    );

  const minutes = settings.interval_seconds / 60;
  return (
    <p className="muted">
      While online, the worker checks for new non-draft PRs every{' '}
      {minutes === 1 ? 'minute' : `${minutes} minutes`}. Automatic and manual
      reviews share a limit of {limit}.
    </p>
  );
}

function ReviewNotice({
  fresh,
  duplicate,
  invalidNumber,
}: {
  readonly fresh: boolean;
  readonly duplicate?: PullRequestReview;
  readonly invalidNumber: boolean;
}) {
  if (!fresh)
    return (
      <p className="warning">
        Refresh after the monitor or repair worker reconnects to queue a review.
      </p>
    );
  if (duplicate)
    return (
      <output>
        Review {duplicate.id} is{' '}
        {duplicate.status === 'queued' ? 'queued' : 'in progress'}.
      </output>
    );
  if (invalidNumber)
    return <p className="warning">Enter a PR number from 1 to 999,999,999.</p>;
  return null;
}

export function ReviewForm({
  data,
  fresh,
  onQueued,
  ref,
}: {
  readonly data: Snapshot;
  readonly fresh: boolean;
  readonly onQueued: () => void;
  readonly ref: Ref<ReviewFormHandle>;
}) {
  const client = useQueryClient();
  const [repository, setRepository] = useState('');
  const [number, setNumber] = useState('');
  const input = useRef<HTMLInputElement>(null);
  const mutationKey = ['pr-review'];
  const pending = useIsMutating({ mutationKey }) > 0;
  const queue = useMutation({
    mutationKey,
    retry: false,
    mutationFn: (target: ReviewTarget) =>
      action<PullRequestReview>('/api/reviews', target),
    onSuccess: (job) => {
      client.setQueryData<Snapshot>(['snapshot'], (previous) => {
        if (!previous) return previous;
        const reviews = previous.pr_reviews ?? [];
        // A poll can beat a slow relay confirmation.
        if (
          reviews.some((row) => row.id === job.id && row.updated >= job.updated)
        )
          return previous;
        return {
          ...previous,
          pr_reviews: [job, ...reviews.filter((row) => row.id !== job.id)],
        };
      });
      onQueued();
    },
  });

  useImperativeHandle(ref, () => ({
    prefill(target) {
      setRepository(target.repository);
      setNumber(String(target.number));
      if (!pending) queue.reset();
      input.current?.focus();
    },
  }));

  const repositories = data.review_repositories ?? [];
  if (!repositories.length) return null;
  const selected = repositories.some((repo) => repo.id === repository)
    ? repository
    : '';
  const valid = /^[1-9]\d{0,8}$/.test(number);
  const duplicate = data.pr_reviews?.find(
    (job) =>
      job.repository === selected &&
      String(job.number) === number &&
      workActive(job),
  );
  const ready = fresh && !pending && !duplicate && !!selected && valid;
  return (
    <form
      className="pr-review-form"
      aria-label="Review a pull request"
      onSubmit={(event) => {
        event.preventDefault();
        if (ready)
          queue.mutate({ repository: selected, number: Number(number) });
      }}
    >
      <div>
        <h3>Review a pull request</h3>
        <p className="muted">
          Two local agents check an open PR’s diff for bugs and code quality.
          They leave GitHub unchanged.
        </p>
      </div>
      <div className="pr-review-fields">
        <Field>
          <FieldLabel htmlFor="review-repository">Repository</FieldLabel>
          <SelectMenu
            id="review-repository"
            value={selected}
            placeholder="Choose a repository"
            onValueChange={(value) => {
              setRepository(value);
              if (!pending) queue.reset();
            }}
            options={repositories.map((repo) => ({
              value: repo.id,
              label: repo.github,
            }))}
          />
        </Field>
        <Field data-invalid={Boolean(number && !valid) || undefined}>
          <FieldLabel htmlFor="review-number">PR number</FieldLabel>
          <Input
            id="review-number"
            ref={input}
            required
            inputMode="numeric"
            aria-invalid={Boolean(number && !valid) || undefined}
            value={number}
            onChange={(event) => {
              setNumber(event.target.value);
              if (!pending) queue.reset();
            }}
          />
        </Field>
        <Button type="submit" disabled={!ready}>
          <GitPullRequest data-icon="inline-start" aria-hidden="true" />
          {pending ? 'Queueing…' : 'Queue review'}
        </Button>
      </div>
      <AutomaticReviewStatus
        settings={data.auto_reviews}
        online={fresh && data.repair_worker?.status === 'running'}
      />
      {queue.error ? (
        <p role="alert" className="error">
          {queue.error.message}
        </p>
      ) : null}
      <ReviewNotice
        fresh={fresh}
        duplicate={duplicate}
        invalidNumber={number !== '' && !valid}
      />
    </form>
  );
}

const labels = {
  queued: 'Queued',
  reviewing: 'Reviewing code',
  passed: 'Reviews passed',
  changes_requested: 'Changes requested',
  blocked: 'Review blocked',
  interrupted: 'Interrupted',
};

function reviewTone(job: PullRequestReview) {
  if (job.status === 'passed') return 'healthy';
  return workActive(job) ? 'unknown' : 'warning';
}

export function PullRequestReviewRow({
  job,
  current,
  data,
  linked,
  showRepairActions,
}: {
  readonly job: PullRequestReview;
  readonly current: boolean;
  readonly data: Snapshot;
  readonly linked?: Repair;
  readonly showRepairActions: boolean;
}) {
  const github = data.review_repositories?.find(
    (repo) => repo.id === job.repository,
  )?.github;
  return (
    <article className="agent-row">
      <div className="agent-row-heading">
        <div className="agent-identity">
          <Mascot pose={workPose(job.status)} size={44} />
          <div>
            <span className="agent-service">
              {current ? 'Local PR review' : 'Earlier PR review'}
              {linked?.status === 'merged' ? ' · PR merged' : null}
              {linked?.status === 'closed' ? ' · PR closed' : null}
            </span>
            <h3>
              {github || job.repository} #{job.number}
            </h3>
          </div>
        </div>
        <Badge status={reviewTone(job)} label={labels[job.status]} />
      </div>
      <div className="agent-row-meta">
        <span className="mono">{job.id}</span>
        {job.automatic ? <span>Queued automatically</span> : null}
        {job.head_sha ? (
          <span>
            Commit{' '}
            <Hint label={job.head_sha}>
              <code>{job.head_sha.slice(0, 8)}</code>
            </Hint>
          </span>
        ) : null}
        <span>Updated {age(job.updated)}</span>
      </div>
      {job.error ? (
        <p className="agent-summary">
          <span className="warning">{job.error}</span>
        </p>
      ) : null}
      <ReviewFindings
        reviews={job.reviews}
        reviewing={job.status === 'reviewing'}
      />
      <div className="agent-actions">
        {showRepairActions && linked ? (
          <Button asChild variant="outline">
            <a href={`/incidents?ref=${encodeURIComponent(linked.incident)}`}>
              Inspect incident {linked.incident}
            </a>
          </Button>
        ) : null}
        <PullRequestLink job={showRepairActions && linked ? linked : job} />
      </div>
    </article>
  );
}
