import { Button } from '@/components/ui/button';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Wrench } from 'lucide-react';
import { action } from '../../api';
import { External } from '../../components';
import type { PullRequestReview, ReviewFix, Snapshot } from '../../types';
import { NightlyThreadLinks } from './nightly-threads';
import { fixInProgress } from './work-status';

const steps: Record<ReviewFix['status'], string> = {
  queued: 'Fix queued. It starts when the repair worker is free.',
  preparing: 'Preparing a separate copy of the PR branch.',
  coding: 'The agent is fixing the findings.',
  validating: 'Running the configured checks.',
  reviewing: 'Both agents are reviewing the fix.',
  publishing: 'Pushing the fix to the PR branch.',
  cancel_requested: 'Stopping the fix.',
  pushed: 'Fix pushed to the PR branch.',
  blocked: 'The fix stopped. Nothing was pushed.',
  cancelled: 'The fix was cancelled. Nothing was pushed.',
  interrupted: 'The fix was interrupted. Check the PR before trying again.',
};

function checksNote(checks: number) {
  if (!checks)
    return 'This repository has no local checks set up, so only the two reviews run before the push.';
  return `${checks} local ${checks === 1 ? 'check' : 'checks'} and two reviews must pass before the push.`;
}

export function ReviewFixStatus({ job }: { readonly job: PullRequestReview }) {
  const fix = job.fix?.job;
  if (!fix) return null;
  const failed = ['blocked', 'interrupted'].includes(fix.status);
  const commit =
    fix.status === 'pushed' &&
    /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/commit\/[a-f0-9]{40}$/.test(
      fix.commit_url ?? '',
    )
      ? fix.commit_url
      : null;
  return (
    <div className="agent-summary" role="status">
      <p>
        <span className="mono">{fix.id}</span>{' '}
        <span className={failed ? 'warning' : undefined}>
          {fix.status === 'blocked' &&
          fix.error?.includes('Nothing was pushed.')
            ? 'The fix stopped.'
            : steps[fix.status]}
        </span>{' '}
        {fix.review_note}
      </p>
      <NightlyThreadLinks job={fix} />
      {fix.failed_check ? <p>Failed check: {fix.failed_check}</p> : null}
      {fix.error ? <p className="warning">{fix.error}</p> : null}
      {fix.summary && !fixInProgress(job) ? (
        <p className="whitespace-pre-line wrap-anywhere">{fix.summary}</p>
      ) : null}
      {commit ? <External href={commit}>View fix commit</External> : null}
    </div>
  );
}

export function FixReviewButton({
  job,
  workerOnline,
}: {
  readonly job: PullRequestReview;
  readonly workerOnline: boolean;
}) {
  const client = useQueryClient();
  const start = useMutation({
    mutationKey: ['review-fix', job.id],
    retry: false,
    mutationFn: () =>
      action<ReviewFix>(`/api/reviews/${encodeURIComponent(job.id)}/fix`, {}),
    onSuccess: (fix) =>
      client.setQueryData<Snapshot>(
        ['snapshot'],
        (previous) =>
          previous && {
            ...previous,
            pr_reviews: previous.pr_reviews?.map((row) => {
              const saved = row.fix?.job;
              // A poll can beat a slow relay confirmation.
              if (
                row.id !== job.id ||
                !row.fix ||
                (saved?.id === fix.id && saved.updated >= fix.updated)
              )
                return row;
              return {
                ...row,
                fix: { ...row.fix, available: false, job: fix },
              };
            }),
          },
      ),
    onSettled: () => client.invalidateQueries({ queryKey: ['snapshot'] }),
  });
  if (!job.fix?.available) return null;
  const retry = !!job.fix.job;
  const note = `review-fix-note-${job.id}`;
  return (
    <>
      <Button
        disabled={start.isPending || !workerOnline}
        aria-describedby={note}
        onClick={() => start.mutate()}
      >
        <Wrench data-icon="inline-start" aria-hidden="true" />
        {start.isPending
          ? 'Starting…'
          : retry
            ? 'Try fix again'
            : 'Fix and push to PR'}
      </Button>
      <p id={note} className="muted basis-full order-last">
        {workerOnline
          ? `An agent on your computer works through all findings and pushes one commit to this PR. ${checksNote(job.fix.checks)}`
          : 'Start the repair worker on your computer to fix this PR.'}
      </p>
      {start.error ? (
        <p role="alert" className="error basis-full order-last">
          {start.error.message}
        </p>
      ) : null}
    </>
  );
}
