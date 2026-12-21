import type {
  Investigation,
  PullRequestReview,
  Repair,
  RepositoryScan,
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

function linkedPullRequests(data: Snapshot) {
  const linkedRepairs = new Map<string, Repair>();
  for (const repair of data.repairs) {
    const key = prKey(repair.pr_url);
    if (!key || !['pr_open', 'closed', 'merged'].includes(repair.status))
      continue;
    const previous = linkedRepairs.get(key);
    if (!previous || repair.updated > previous.updated)
      linkedRepairs.set(key, repair);
  }
  return linkedRepairs;
}

// Agent work tracks investigations and repairs, even when a separate review
// has been requested for the PR that a repair produced.
export function agentWork(data: Snapshot) {
  const latest = latestRepairs(data.repairs);
  const linked = linkedPullRequests(data);
  const jobs = [...data.repairs, ...(data.investigations ?? [])];
  return jobs.map((job) => {
    const active = workActive(job);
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
    return {
      job,
      active,
      current,
      review: job.status === 'pr_open' && (!key || linked.get(key) === job),
      blocked: current && repairBlocked(job),
    };
  });
}

export function reviewWorkerOnline(data: Snapshot) {
  return (data.review_worker ?? data.repair_worker)?.status === 'running';
}

export function automaticReviewWarnings(
  settings: Snapshot['auto_reviews'],
  online: boolean,
) {
  if (!settings?.enabled) return [];
  const scan = settings.last_scan;
  const warnings: string[] = [];
  if (!online)
    warnings.push(
      'Automatic reviews will resume when the review worker reconnects.',
    );
  if (scan?.failed) {
    // Account discovery is atomic. Its failure count is based on the last
    // known inventory and does not identify individual failed repositories.
    const noun = scan.failed === 1 ? 'repository' : 'repositories';
    warnings.push(
      settings.account
        ? `The GitHub account scan failed for @${settings.account}. New and updated PRs may be missing.`
        : `The automatic PR scan failed for ${scan.failed} ${noun}.`,
      'Check GitHub access. The worker will retry.',
    );
  }
  if (scan?.limit_reached)
    warnings.push(
      `Automatic reviews paused at the shared limit of ${settings.max_per_day} per 24 hours. Eligible PRs will be checked again when a slot opens.`,
    );
  return warnings;
}

export function fixInProgress(job: PullRequestReview) {
  return (
    !!job.fix?.job &&
    !['pushed', 'blocked', 'cancelled', 'interrupted'].includes(
      job.fix.job.status,
    )
  );
}

export function reviewInProgress(job: PullRequestReview) {
  return (
    workActive(job) ||
    (!job.pr_state && job.comment_status === 'pending') ||
    fixInProgress(job)
  );
}

export function scanInProgress(job: RepositoryScan) {
  return ['queued', 'preparing', 'scanning'].includes(job.status);
}

export function scanWork(data: Snapshot) {
  const latest = new Map<string, RepositoryScan>();
  for (const job of data.repository_scans ?? []) {
    const previous = latest.get(job.repository);
    if (!previous || Number(job.id.slice(3)) > Number(previous.id.slice(3)))
      latest.set(job.repository, job);
  }
  return [...latest.values()].filter(
    (job) =>
      job.status !== 'complete' ||
      job.by_severity?.critical ||
      job.by_severity?.high,
  );
}

// A force-push can restore a previously reviewed commit. Prefer the server's
// explicit match over a legacy job. IDs stay stable when a receipt arrives.
function preferReview(job: PullRequestReview, previous: PullRequestReview) {
  if (job.superseded !== previous.superseded) return job.superseded === false;
  const rank = (id: string) => Number(/^PR-(\d+)$/.exec(id)?.[1]);
  return (
    (rank(job.id) - rank(previous.id) || job.updated - previous.updated) > 0
  );
}

// A favorable verdict on the visible portion cannot clear the entire PR.
function withCoverage(job: PullRequestReview): PullRequestReview {
  const progress = job.review_progress;
  const filtered =
    progress && (progress.omitted_files > 0 || progress.masked_lines > 0);
  if (!job.coverage_limited && !filtered) return job;
  return {
    ...job,
    coverage_limited: true,
    status: job.status === 'passed' ? 'partial' : job.status,
  };
}

function reviewSettlement(job: PullRequestReview, linked?: Repair): PullRequestReview['pr_state'] {
  if (linked?.status === 'merged') return 'merged';
  if (job.pr_state) return job.pr_state;
  if (linked?.status !== 'closed') return null;
  // A repair can still say closed after GitHub confirms a reopen.
  return (job.open_observed_at ?? 0) > linked.updated ? null : 'closed';
}

export function reviewWork(data: Snapshot) {
  const reviews = (data.pr_reviews ?? []).map(withCoverage);
  const linkedRepairs = linkedPullRequests(data);
  const latest = new Map<string, PullRequestReview>();
  for (const job of reviews) {
    const key = prKey(job.pr_url);
    if (!key || job.superseded) continue;
    const previous = latest.get(key);
    if (!previous || preferReview(job, previous)) latest.set(key, job);
  }
  return reviews.map((job) => {
    const key = prKey(job.pr_url);
    const linked = key ? linkedRepairs.get(key) : undefined;
    // A retained delivery can outlive the newer verdict in a limited snapshot.
    const current = !!key && latest.get(key) === job;
    // A newer verdict supersedes findings. Delivery stays independent until
    // the review worker confirms the PR has closed or merged.
    const settled = reviewSettlement(job, linked);
    const open = current && !settled;
    const pending = !job.pr_state && job.comment_status === 'pending';
    const failed = !job.pr_state && job.comment_status === 'failed';
    const needsReview = [
      'partial',
      'changes_requested',
      'blocked',
      'interrupted',
    ].includes(job.status);
    return {
      job,
      current,
      settled: workActive(job) ? null : settled,
      linked,
      active: pending || fixInProgress(job) || (current && workActive(job)),
      attention: failed || (open && needsReview),
      deliveryOnly: (pending || failed) && (!open || job.status === 'passed'),
    };
  });
}

// Count only missing receipts here. A visible failed comment already contributes
// one item to the queue, even when that review also has findings.
export function reviewDeliveryFailures(data: Snapshot) {
  const visible =
    data.pr_reviews?.filter(
      (job) => !job.pr_state && job.comment_status === 'failed',
    ).length ?? 0;
  const total = data.review_failed_deliveries ?? visible;
  const omitted = Math.max(0, total - visible);
  const notice = omitted
    ? `GitHub comment failures · ${total} total · ${omitted} outside the available history.`
    : null;
  return { omitted, notice };
}
