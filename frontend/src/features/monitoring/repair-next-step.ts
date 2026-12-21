import type { Repair } from '../../types';

function blockedStep(job: Repair) {
  switch (job.blocked_phase) {
    case 'preparing':
      return job.failed_check
        ? 'Run the setup command locally and fix it before retrying.'
        : 'Check the repository mapping and GitHub access before retrying.';
    case 'coding':
      return 'Read the agent notes. Add the missing evidence or fix the cause they name.';
    case 'validating':
      return job.failed_check
        ? 'Run the failed check on the base branch. If it fails there too, fix that first.'
        : 'Inspect the saved worktree to see why validation stopped.';
    case 'reviewing': {
      const reviews = job.reviews ?? [];
      const round = Math.max(0, ...reviews.map((review) => review.round));
      const latest = reviews.filter((review) => review.round === round);
      if (latest.some((review) => review.verdict === 'blocked'))
        return 'A review did not finish, so this patch has no complete verdict. Read the reviewer’s reason.';
      if (latest.some((review) => review.verdict === 'changes_requested'))
        return 'Decide whether the remaining findings are valid. The patch is saved in the local worktree.';
      return 'Inspect the saved worktree to see why the review stopped.';
    }
    default:
      return null;
  }
}

/** One plain next step. This never grants an action that the server has not offered. */
export function repairNextStep(job: Repair, canRetry: boolean) {
  if (
    job.retried_by ||
    job.superseded_by ||
    job.legacy_destination ||
    job.reviewable === false
  )
    return null;
  if (job.status === 'coding') {
    if (job.failed_check)
      return 'The agent is correcting the failed check. Every check will run again before review.';
    if (job.reviews?.length)
      return 'The agent is addressing the findings. Every check and both reviews will run again.';
    return null;
  }
  if (job.status !== 'blocked') return null;
  const step = blockedStep(job);
  if (!step || !canRetry) return step;
  return `${step} A new fix starts from a fresh checkout and receives this outcome.`;
}
