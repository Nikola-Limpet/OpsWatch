import { Disclosure } from '@/components/disclosure';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Field, FieldLabel } from '@/components/ui/field';
import { Progress } from '@/components/ui/progress';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { AppLink } from '@/components/app-link';
import { CopyableCode } from '@/components/copy-button';
import { Hint } from '@/components/hint';
import { SelectMenu } from '@/components/select-menu';
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';
import { ChevronDown, GitPullRequest } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { action } from '../../api';
import { Mascot, workPose } from '../../brand';
import { age, Badge, External } from '../../components';
import type { PullRequestReview, Repair, Snapshot } from '../../types';
import { NightlyThreadLinks } from './nightly-threads';
import { CopyFixBrief } from './copy-fix-brief';
import { FixReviewButton, ReviewFixStatus } from './fix-review';
import { trustedPullRequest } from './repair-outcome';
import { ReviewFindings } from './review-findings';
import { ReviewTiming } from './review-outcomes';
import { awaitingSnapshot, RepositorySetup } from './review-setup';
import { automaticReviewWarnings, fixInProgress, workActive } from './work-status';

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

type Notice = {
  readonly text: string;
  readonly warning?: boolean;
  /** Announce a review that started while the form was open. */
  readonly live?: boolean;
};

/** The one thing that keeps a review from being queued, most urgent first. */
function reviewNotice({
  fresh,
  awaiting,
  duplicate,
  selected,
  number,
  valid,
}: {
  readonly fresh: boolean;
  readonly awaiting: boolean;
  readonly duplicate?: PullRequestReview;
  readonly selected: string;
  readonly number: string;
  readonly valid: boolean;
}): Notice | null {
  if (awaiting)
    return { text: 'Waiting for the first update from your computer.' };
  if (!fresh)
    return {
      warning: true,
      text: 'Refresh after the monitor or review worker reconnects to queue a review.',
    };
  if (duplicate)
    return {
      live: true,
      text: `Review ${duplicate.id} is ${duplicate.status === 'queued' ? 'queued' : 'in progress'}.`,
    };
  if (number && !valid)
    return {
      warning: true,
      text: 'Enter a PR number from 1 to 999,999,999.',
    };
  if (!selected) return { text: 'Choose a repository to queue a review.' };
  if (!number) return { text: 'Enter a PR number to queue a review.' };
  return null;
}

/** A PR chosen by a link. Each request opens the form, even for the same PR. */
export type ReviewSetup = {
  readonly repository: string;
  readonly number: string;
  readonly request: number;
};

export function ReviewForm({
  data,
  fresh,
  onQueued,
  online,
  setup,
}: {
  readonly data: Snapshot;
  readonly fresh: boolean;
  readonly onQueued: () => void;
  readonly online: boolean;
  readonly setup: ReviewSetup;
}) {
  const client = useQueryClient();
  const [applied, setApplied] = useState(setup);
  const [repository, setRepository] = useState(setup.repository);
  const [number, setNumber] = useState(setup.number);
  const [pasteError, setPasteError] = useState('');
  // Results come first once there are some. A prepared request stays visible.
  const [open, setOpen] = useState(
    () => !!setup.number || !data.pr_reviews?.length,
  );
  const field = useRef<HTMLInputElement>(null);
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
    },
  });
  if (setup !== applied) {
    setApplied(setup);
    setRepository(setup.repository);
    setNumber(setup.number);
    setPasteError('');
    setOpen(true);
  }
  const { reset } = queue;
  const { request } = setup;
  useEffect(() => {
    if (!request) return;
    if (!client.isMutating({ mutationKey: ['pr-review'] })) reset();
    field.current?.scrollIntoView({
      block: 'center',
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
        ? 'auto'
        : 'smooth',
    });
    field.current?.focus({ preventScroll: true });
  }, [request, reset, client]);

  const repositories = data.review_repositories ?? [];
  const selected = repositories.some((repo) => repo.id === repository)
    ? repository
    : '';
  function pasteTarget(event: React.ClipboardEvent<HTMLInputElement>) {
    const value = event.clipboardData.getData('text').trim();
    if (!value.includes('/')) return;
    event.preventDefault();
    if (!pending) queue.reset();
    const match =
      /^https:\/\/github\.com\/([a-z0-9_-]+\/[a-z0-9_.-]+)\/pull\/([1-9]\d{0,8})(?:\/(?:files|commits|checks)?)?(?:[?#][^\s]*)?$/i.exec(
        value,
      );
    const repo =
      match &&
      repositories.find(
        (item) => item.github.toLowerCase() === match[1].toLowerCase(),
      );
    if (!repo || !match) {
      setNumber('');
      setPasteError(
        match
          ? 'That repository is outside the current review scope.'
          : 'Paste a GitHub pull request URL or enter a PR number.',
      );
      return;
    }
    setPasteError('');
    setRepository(repo.id);
    setNumber(match[2]);
  }
  const valid = /^[1-9]\d{0,8}$/.test(number);
  const duplicate = data.pr_reviews?.find(
    (job) =>
      job.repository === selected &&
      String(job.number) === number &&
      workActive(job),
  );
  const awaiting = awaitingSnapshot(data);
  const ready = fresh && !pending && !duplicate && !!selected && valid;
  const notice = reviewNotice({
    fresh,
    awaiting,
    duplicate,
    selected,
    number,
    valid,
  });
  return (
    <Collapsible open={open} onOpenChange={setOpen} className="pr-review-setup">
      <h3>
        <CollapsibleTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            className="disclosure-trigger pr-review-trigger"
          >
            <GitPullRequest data-icon="inline-start" aria-hidden="true" />
            Review a pull request
            <ChevronDown data-icon="inline-end" aria-hidden="true" />
          </Button>
        </CollapsibleTrigger>
      </h3>
      <AutomaticReviewStatus settings={data.auto_reviews} online={online} />
      <CollapsibleContent>
        <form
          className="pr-review-form"
          aria-label="Review a pull request"
          onSubmit={(event) => {
            event.preventDefault();
            if (ready) {
              queue.mutate(
                { repository: selected, number: Number(number) },
                { onSuccess: onQueued },
              );
            }
          }}
        >
          <p className="muted">
            Both agents check each batch for bugs, security and code quality.
            Large PRs use more Codex calls but still take one review slot. Manual
            reviews stay local. You can paste a GitHub PR link into the number
            field.
          </p>
          <div className="pr-review-fields">
            <Field>
              <FieldLabel htmlFor="review-repository">Repository</FieldLabel>
              <SelectMenu
                id="review-repository"
                aria-label="Repository"
                value={selected}
                disabled={!repositories.length}
                placeholder={
                  repositories.length
                    ? 'Choose a repository'
                    : 'No repositories available'
                }
                onValueChange={(value) => {
                  setPasteError('');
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
                ref={field}
                disabled={!repositories.length}
                required
                inputMode="numeric"
                aria-invalid={
                  !!pasteError || Boolean(number && !valid) || undefined
                }
                onPaste={pasteTarget}
                value={number}
                onChange={(event) => {
                  setPasteError('');
                  setNumber(event.target.value);
                  if (!pending) queue.reset();
                }}
              />
            </Field>
            <Button
              type="submit"
              disabled={!ready}
              aria-describedby={
                ready || pending ? undefined : 'review-notice'
              }
            >
              <GitPullRequest data-icon="inline-start" aria-hidden="true" />
              {pending ? 'Queuing…' : 'Queue review'}
            </Button>
          </div>
          {queue.error &&
          queue.variables?.repository === selected &&
          queue.variables.number === Number(number) ? (
            <p role="alert" className="error">
              {queue.error.message}
            </p>
          ) : null}
          {pasteError ? (
            <p role="alert" className="warning" id="review-notice">
              {pasteError}
            </p>
          ) : !repositories.length && !awaiting ? (
            <RepositorySetup id="review-notice" />
          ) : notice && !pending ? (
            <p
              id="review-notice"
              role={notice.live ? 'status' : undefined}
              className={notice.warning ? 'warning' : 'muted'}
            >
              {notice.text}
            </p>
          ) : null}
        </form>
      </CollapsibleContent>
    </Collapsible>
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
          <CopyableCode text={job.head_sha} label="Copy commit SHA">
            <Hint label={job.head_sha}>
              <code>{job.head_sha.slice(0, 8)}</code>
            </Hint>
          </CopyableCode>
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
      {job.status === 'reviewing' ? (
        <span>{batches * 2} planned reviewer calls</span>
      ) : null}
    </div>
  );
}

function coverageNotice(progress: PullRequestReview['review_progress']) {
  const omitted = progress?.omitted_files ?? 0;
  const masked = progress?.masked_lines ?? 0;
  const generated = progress?.generated_files ?? 0;
  const locks = progress?.lock_files ?? 0;
  const binary = progress?.binary_files ?? 0;
  const filtered = progress?.filtered_files ?? 0;
  const other = Math.max(0, omitted - generated - locks - binary - filtered);
  const details = [
    generated && `${generated} generated ${generated === 1 ? 'asset' : 'assets'} omitted`,
    locks && `${locks} ${locks === 1 ? 'lockfile' : 'lockfiles'} omitted`,
    binary && `${binary} binary ${binary === 1 ? 'file' : 'files'} omitted`,
    filtered && `${filtered} ${filtered === 1 ? 'file' : 'files'} filtered locally`,
    other && `${other} ${other === 1 ? 'file' : 'files'} omitted`,
    masked && `${masked} ${masked === 1 ? 'line' : 'lines'} masked`,
  ].filter(Boolean);
  return details.length
    ? details.join(' and ')
    : 'Partial review. Sensitive lines or files, binary data, or generated code were omitted';
}

function ReviewDetails({ job }: { readonly job: PullRequestReview }) {
  const limited = job.status === 'partial' || job.coverage_limited;
  const head = job.head_sha;
  const scanCommit =
    job.review_progress?.lock_files && head && /^[0-9a-f]{40}(?:[0-9a-f]{24})?$/i.test(head)
      ? `opswatch scan-repo . --commit ${head}`
      : null;
  return (
    <>
      <NightlyThreadLinks job={job} />
      <BatchProgress job={job} />
      {job.review_progress?.corrections ? (
        <p className="agent-summary">One additional reviewer call requested to correct a line citation.</p>
      ) : null}
      {job.review_progress?.flagged_files ? (
        <p className="agent-summary">
          <span className="warning">
            Possible credential material in {job.review_progress.flagged_files}{' '}
            changed {job.review_progress.flagged_files === 1 ? 'file' : 'files'}
            . Inspect additions privately before merging.
          </span>
        </p>
      ) : null}
      {limited ? (
        <p className="agent-summary">
          <span className="warning">
            {coverageNotice(job.review_progress)}. Check the hidden changes
            manually.
            {job.review_progress?.lock_files
              ? ' Scan the reviewed commit locally to check its dependency versions.'
              : ''}
          </span>
        </p>
      ) : null}
      {scanCommit ? (
        <p className="agent-summary">
          In a local copy of this repository that has the commit, run{' '}
          <CopyableCode text={scanCommit} label="Copy scan command">
            <code className="wrap-anywhere">{scanCommit}</code>
          </CopyableCode>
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
      {job.local_metrics && <ReviewTiming metrics={job.local_metrics} />}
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

function ReviewBody({
  job,
  deliveryOnly,
  settled,
  history,
}: {
  readonly job: PullRequestReview;
  readonly deliveryOnly: boolean;
  readonly settled: boolean;
  readonly history: boolean;
}) {
  const status = <ReviewFixStatus job={job} />;
  if (deliveryOnly) return status;
  const details = <ReviewDetails job={job} />;
  if (!settled) return <>{details}{status}</>;

  const live = fixInProgress(job);
  return (
    <>
      {live && status}
      <Disclosure
        key={String(history)}
        defaultOpen={history}
        label={`Review history · ${labels[job.status]}`}
      >
        {details}
        {!live && status}
      </Disclosure>
    </>
  );
}

export function PullRequestReviewRow({
  job,
  current,
  settled,
  history,
  deliveryOnly,
  data,
  linked,
  onSetUp,
}: {
  readonly job: PullRequestReview;
  readonly current: boolean;
  readonly settled: PullRequestReview['pr_state'];
  readonly history: boolean;
  readonly deliveryOnly: boolean;
  readonly data: Snapshot;
  readonly linked?: Repair;
  readonly onSetUp: (target: Omit<ReviewSetup, 'request'>) => void;
}) {
  const github = data.review_repositories?.find(
    (repo) => repo.id === job.repository,
  )?.github;
  const { pr, comment } = reviewLinks(job, github);
  const delivery = deliveryOnly ? job.comment_status : null;
  const actionable = current && !delivery && !workActive(job) && !settled;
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
      <ReviewBody
        job={job}
        deliveryOnly={!!delivery}
        settled={!!settled}
        history={history}
      />
      <div className="agent-actions">
        {linked ? (
          <Button asChild variant="outline">
            <AppLink
              href={`/incidents?ref=${encodeURIComponent(linked.incident)}`}
            >
              Inspect incident {linked.incident}
            </AppLink>
          </Button>
        ) : null}
        {pr && actionable ? (
          <>
            <FixReviewButton
              job={job}
              workerOnline={data.repair_worker?.status === 'running'}
            />
            <CopyFixBrief pr={pr} job={job} />
            <Button asChild variant="outline">
              <AppLink
                keepScroll
                href={`/reviews?${new URLSearchParams({ repository: job.repository, number: String(job.number) })}`}
                onClick={(event) => {
                  // A modified click opens a separate tab. Leave this one alone.
                  if (
                    event.metaKey ||
                    event.ctrlKey ||
                    event.shiftKey ||
                    event.altKey
                  )
                    return;
                  onSetUp({
                    repository: job.repository,
                    number: String(job.number),
                  });
                }}
              >
                Set up another review
              </AppLink>
            </Button>
          </>
        ) : null}
        <External href={comment} primary={!settled && !(actionable && job.fix?.available)}>
          View GitHub review
        </External>
        <External href={pr}>View PR</External>
      </div>
    </article>
  );
}
