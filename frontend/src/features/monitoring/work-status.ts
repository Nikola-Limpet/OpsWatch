import type {
  Investigation,
  PullRequestReview,
  Repair,
  Snapshot,
} from '../../types';

export type AgentJob = Investigation | Repair | PullRequestReview;

export function workActive(job?: AgentJob) {
  return (
    !!job &&
    [
      'queued',
      'running',
      'preparing',
      'coding',
      'validating',
      'reviewing',
      'publishing',
      'cancel_requested',
    ].includes(job.status)
  );
}

// PR reconciliation can update an old attempt after its replacement was
// queued. Repair references follow insertion order, unlike updated timestamps.
export function latestRepairs(jobs: Repair[]) {
  const latest = new Map<string, Repair>();
  const rank = (job: Repair) => Number(/^RF-(\d+)$/.exec(job.id)?.[1]);
  for (const job of jobs) {
    const previous = latest.get(job.incident);
    if (
      !previous ||
      (rank(job) - rank(previous) || job.updated - previous.updated) > 0
    )
      latest.set(job.incident, job);
  }
  return latest;
}
export function repairBlocked(job: Repair) {
  return (
    !job.retried_by &&
    !job.superseded_by &&
    ['blocked', 'interrupted'].includes(job.status)
  );
}

function prKey(url?: string | null) {
  return url?.trim().replace(/\/$/, '').toLowerCase();
}

// A review records a verdict for one commit. Only the repair worker reconciles
// GitHub's open, merged or closed state. Keep historical reviews out of counts.
export function agentWork(data: Snapshot) {
  const latest = latestRepairs(data.repairs);
  const reviews = data.pr_reviews ?? [];
  const linkedRepairs = new Map<string, Repair>();
  for (const repair of data.repairs) {
    const key = prKey(repair.pr_url);
    if (!key || !['pr_open', 'closed', 'merged'].includes(repair.status))
      continue;
    const previous = linkedRepairs.get(key);
    if (!previous || repair.updated > previous.updated)
      linkedRepairs.set(key, repair);
  }
  const latestReviews = new Map<string, PullRequestReview>();
  for (const review of reviews) {
    const key = prKey(review.pr_url);
    if (!key) continue;
    const previous = latestReviews.get(key);
    if (!previous || review.updated > previous.updated)
      latestReviews.set(key, review);
  }
  const jobs: AgentJob[] = [
    ...data.repairs,
    ...(data.investigations ?? []),
    ...reviews,
  ];
  return jobs.map((job) => {
    const active = workActive(job);
    if ('number' in job) {
      const key = prKey(job.pr_url);
      const linked = key ? linkedRepairs.get(key) : undefined;
      const current = !!key && latestReviews.get(key) === job;
      const actionable = current && (!linked || linked.status === 'pr_open');
      return {
        job,
        active,
        current,
        linked,
        review: actionable && job.status === 'changes_requested',
        blocked: actionable && ['blocked', 'interrupted'].includes(job.status),
      };
    }
    if ('session_id' in job)
      return {
        job,
        active,
        current: true,
        review: false,
        blocked: ['failed', 'interrupted'].includes(job.status),
      };
    const current = latest.get(job.incident) === job;
    const key = prKey(job.pr_url);
    // If the PR needs changes, surface the actual findings and a link back
    // to the incident in the review queue instead of a second PR-ready row.
    const review =
      job.status === 'pr_open' &&
      (!key ||
        (linkedRepairs.get(key) === job &&
          latestReviews.get(key)?.status !== 'changes_requested'));
    return {
      job,
      active,
      current,
      review,
      blocked: current && repairBlocked(job),
    };
  });
}
