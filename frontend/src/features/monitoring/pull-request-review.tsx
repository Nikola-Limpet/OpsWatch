import { Disclosure } from '@/components/disclosure';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Field, FieldLabel } from '@/components/ui/field';
import { Progress } from '@/components/ui/progress';
import { Hint } from '@/components/hint';
import { SelectMenu } from '@/components/select-menu';
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';
import { GitPullRequest } from 'lucide-react';
import { useState } from 'react';
import { action } from '../../api';
import { Mascot, workPose } from '../../brand';
import { age, Badge, External } from '../../components';
import type { PullRequestReview, Repair, Snapshot } from '../../types';
import { FixReviewButton, ReviewFixStatus } from './fix-review';
import { trustedPullRequest } from './repair-outcome';
import { ReviewFindings } from './review-findings';
import { automaticReviewWarnings, workActive } from './work-status';

type ReviewTarget = { repository: string; number: number };

export function reviewTarget(job: Repair, data: Snapshot): string | null {
  if (job.status !== 'pr_open') return null;
  const url = trustedPullRequest(job);
  if (!url) return null;
  const [, owner, name, , number] = new URL(url).pathname.split('/');
  const repo = data.review_repositories?.find(
    (item) => item.github.toLowerCase() === `${owner}/${name}`.toLowerCase(),
  );
  return repo && number.length <= 9
    ? `/reviews?${new URLSearchParams({ repository: repo.id, number })}`
    : null;
}

function AutomaticReviewStatus({
  settings,
  online,
}: {
  readonly settings: Snapshot['auto_reviews'];
  readonly online: boolean;
}) {
  if (!settings?.enabled) return null;
  const limit = `${settings.max_per_day} per 24 hours`;
  const warnings = automaticReviewWarnings(settings, online);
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
        Refresh after the monitor or review worker reconnects to queue a review.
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
  online,
  initialRepository,
  initialNumber,
}: {
  readonly data: Snapshot;
  readonly fresh: boolean;
  readonly onQueued: () => void;
  readonly online: boolean;
  readonly initialRepository?: string;
  readonly initialNumber?: number;
}) {
  const client = useQueryClient();
  const [repository, setRepository] = useState(initialRepository ?? '');
  const [number, setNumber] = useState(String(initialNumber ?? ''));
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

  const repositories = data.review_repositories ?? [];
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
          Both agents check each batch for bugs and code quality. Large PRs use
          more Codex calls but still take one review slot. Manual reviews stay
          local.
        </p>
      </div>
      <div className="pr-review-fields">
        <Field>
          <FieldLabel htmlFor="review-repository">Repository</FieldLabel>
          <SelectMenu
            id="review-repository"
            value={selected}
            disabled={!repositories.length}
            placeholder={
              repositories.length
                ? 'Choose a repository'
                : 'No repositories available'
            }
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
            disabled={!repositories.length}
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
      <AutomaticReviewStatus settings={data.auto_reviews} online={online} />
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
  partial: 'Partial review',
  changes_requested: 'Changes requested',
  blocked: 'Review blocked',
  interrupted: 'Interrupted',
};

function reviewTone(job: PullRequestReview) {
  if (job.status === 'passed') return 'healthy';
  return workActive(job) ? 'unknown' : 'warning';
}

const commentLabels = {
  pending: 'GitHub comment pending',
  posted: 'Comment posted on GitHub',
  failed: 'GitHub comment failed',
  skipped: 'GitHub comment skipped',
};

function reviewLinks(job: PullRequestReview, github?: string) {
  const pr = trustedPullRequest(job)?.replace(/\/$/, '');
  if (
    !github ||
    pr?.toLowerCase() !==
      `https://github.com/${github}/pull/${job.number}`.toLowerCase()
  )
    return {};
  if (job.comment_status !== 'posted' || !job.comment_url) return { pr };
  const anchor = job.comment_url.slice(pr.length);
  if (
    job.comment_url.slice(0, pr.length).toLowerCase() !== pr.toLowerCase() ||
    !/^#pullrequestreview-[1-9]\d*$/.test(anchor)
  )
    return { pr };
  return { pr, comment: job.comment_url };
}

function ReviewMetadata({
  job,
  deliveryOnly,
}: {
  readonly job: PullRequestReview;
  readonly deliveryOnly: boolean;
}) {
  return (
    <div className="agent-row-meta">
      <span className="mono">{job.id}</span>
      <span>
        {job.automatic ? 'Queued automatically' : 'Manual review · Local only'}
      </span>
      {!deliveryOnly && job.comment_status ? (
        <span
          className={job.comment_status === 'failed' ? 'warning' : undefined}
        >
          {commentLabels[job.comment_status]}
        </span>
      ) : null}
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
  );
}

function BatchProgress({ job }: { readonly job: PullRequestReview }) {
  const progress = job.review_progress;
  if (!progress || progress.batches <= 1) return null;
  const { completed, batches, files } = progress;
  const label = `${completed} of ${batches} batches reviewed by both agents`;
  return (
    <div className="agent-row-meta tabular-nums">
      {job.status === 'reviewing' ? (
        <Progress
          className="max-w-40"
          aria-label={`Review batches for ${job.id}`}
          value={(completed / batches) * 100}
          aria-valuetext={label}
        />
      ) : null}
      <span>{label}</span>
      <span>
        {files} changed {files === 1 ? 'file' : 'files'}
      </span>
    </div>
  );
}

function coverageNotice(progress: PullRequestReview['review_progress']) {
  const omitted = progress?.omitted_files ?? 0;
  const masked = progress?.masked_lines ?? 0;
  const details = [
    omitted && `${omitted} ${omitted === 1 ? 'file' : 'files'} omitted`,
    masked && `${masked} ${masked === 1 ? 'line' : 'lines'} masked`,
  ].filter(Boolean);
  return details.length
    ? details.join(' and ')
    : 'Partial review. Sensitive lines or files, binary data, or generated code were omitted';
}

function ReviewDetails({ job }: { readonly job: PullRequestReview }) {
  const limited = job.status === 'partial' || job.coverage_limited;
  return (
    <>
      <BatchProgress job={job} />
      {limited ? (
        <p className="agent-summary">
          <span className="warning">
            {coverageNotice(job.review_progress)}. Check the hidden changes
            manually.
          </span>
        </p>
      ) : null}
      {job.error ? (
        <p className="agent-summary">
          <span className="warning">{job.error}</span>
        </p>
      ) : null}
      <ReviewFindings
        limited={limited}
        reviews={job.reviews}
        reviewing={
          job.status === 'reviewing' && (job.review_progress?.batches ?? 1) <= 1
        }
      />
    </>
  );
}

function reviewBadge(
  job: PullRequestReview,
  delivery: PullRequestReview['comment_status'],
  settled: PullRequestReview['pr_state'],
) {
  if (delivery)
    return (
      <Badge
        status={delivery === 'failed' ? 'warning' : 'unknown'}
        label={commentLabels[delivery]}
      />
    );
  if (settled === 'merged') return <Badge status="healthy" label="PR merged" />;
  if (settled === 'closed') return <Badge status="unknown" label="PR closed" />;
  return <Badge status={reviewTone(job)} label={labels[job.status]} />;
}

export function PullRequestReviewRow({
  job,
  current,
  settled,
  history,
  deliveryOnly,
  data,
  linked,
}: {
  readonly job: PullRequestReview;
  readonly current: boolean;
  readonly settled: PullRequestReview['pr_state'];
  readonly history: boolean;
  readonly deliveryOnly: boolean;
  readonly data: Snapshot;
  readonly linked?: Repair;
}) {
  const github = data.review_repositories?.find(
    (repo) => repo.id === job.repository,
  )?.github;
  const { pr, comment } = reviewLinks(job, github);
  const delivery = deliveryOnly ? job.comment_status : null;
  const actionable = current && !delivery && !workActive(job) && !settled;
  const details = (
    <>
      {!delivery ? <ReviewDetails job={job} /> : null}
      <ReviewFixStatus job={job} />
    </>
  );
  const pose = settled === 'merged' ? 'complete' : settled;
  return (
    <article className="agent-row">
      <div className="agent-row-heading">
        <div className="agent-identity">
          <Mascot pose={workPose(delivery || pose || job.status)} size={44} />
          <div>
            <span className="agent-service">
              {current ? 'Local PR review' : 'Earlier PR review'}
            </span>
            <h3 className="wrap-anywhere">
              {github || job.repository} #{job.number}
            </h3>
          </div>
        </div>
        {reviewBadge(job, delivery, settled)}
      </div>
      <ReviewMetadata job={job} deliveryOnly={deliveryOnly} />
      {settled && !delivery ? (
        <Disclosure
          key={String(history)}
          defaultOpen={history}
          label={`Review history · ${labels[job.status]}`}
        >
          {details}
        </Disclosure>
      ) : (
        details
      )}
      <div className="agent-actions">
        {linked ? (
          <Button asChild variant="outline">
            <a href={`/incidents?ref=${encodeURIComponent(linked.incident)}`}>
              Inspect incident {linked.incident}
            </a>
          </Button>
        ) : null}
        {pr && actionable ? (
          <FixReviewButton
            job={job}
            workerOnline={data.repair_worker?.status === 'running'}
          />
        ) : null}
        <External
          href={comment}
          primary={!settled && !(actionable && job.fix?.available)}
        >
          View GitHub review
        </External>
        <External href={pr}>View PR</External>
      </div>
    </article>
  );
}
