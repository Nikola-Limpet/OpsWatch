import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Disclosure } from '@/components/disclosure';
import { SelectMenu } from '@/components/select-menu';
import { Button } from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { request } from '../../api';
import type { PullRequestReview, ReviewCallTiming } from '../../types';

interface ModelUsage extends ReviewCallTiming {
  calls: number;
  calls_on_stopped_reviews?: number;
  nightly_calls?: number;
  usage_calls: number;
  input_tokens: number;
  output_tokens: number;
}

interface FileCoverage {
  reviews: number;
  files: number;
  omitted_files: number;
  generated_files: number;
  lock_files: number;
  binary_files: number;
  filtered_files: number;
  unclassified_files: number;
}

const stopLabels = new Map([
  ['superseded', 'Revision changed'],
  ['interrupted', 'Interrupted'],
  ['auth', 'Sign-in required'],
  ['policy', 'Policy restriction'],
  ['ineligible', 'PR ineligible'],
  ['incomplete_diff', 'Incomplete diff'],
  ['over_budget', 'Batch limit'],
  ['filtered', 'No reviewable changes'],
  ['timeout', 'Timed out'],
  ['rejected', 'Provider rejected input'],
  ['invalid_response', 'Invalid reviewer report'],
  ['report_blocked', 'Review inconclusive'],
]);

function stopName(reason: string) {
  return stopLabels.get(reason) ?? 'Other or unknown';
}

interface Period {
  reviews: {
    total: number;
    finished: number;
    with_findings: number;
    limited: number;
    file_coverage?: FileCoverage | null;
    stopped: number;
    stopped_by_reason?: Record<string, number>;
    by_model?: Record<string, ModelUsage>;
    failed_delivery: number;
    measured: number;
    timed: number;
    timed_queue: number;
    median_queue_wait_ms: number | null;
    p95_queue_wait_ms: number | null;
    median_ms: number | null;
    p95_ms: number | null;
    timed_findings: number;
    median_to_findings_ms: number | null;
    p95_to_findings_ms: number | null;
    timed_receipts: number;
    median_to_receipt_ms: number | null;
    p95_to_receipt_ms: number | null;
    reviews_with_full_usage: number;
    median_review_tokens: number | null;
    p95_review_tokens: number | null;
    prompt_bytes: number;
    sized: number;
    calls: number;
    nightly_calls: number;
    routed_calls: number;
    usage_calls: number;
    input_tokens: number;
    cached_input_tokens: number;
    output_tokens: number;
    batches: number;
    citation_retries: number;
    citation_successes: number;
    over_budget: number;
    truncated: boolean;
  };
  ratings: {
    confirmed: number;
    false_positive: number;
    rated: number;
    precision: number | null;
  };
  repairs: { total: number; merged: number };
  verification: {
    tracked: number;
    verified: number;
    recurred: number;
    rolled_back: number;
  } | null;
  fixes: { total: number; pushed: number };
  scans: { complete: number; partial: number; stopped: number };
}

type Outcomes = { current: Period; previous: Period };
const periods = [
  { value: '7', label: '7 days' },
  { value: '30', label: '30 days' },
];

function runtime(ms?: number | null) {
  if (ms == null) return 'Unmeasured';
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  if (ms >= 3600000) return `${(ms / 3600000).toFixed(1)} h`;
  return `${(ms / 60000).toFixed(1)} min`;
}

function callTiming(timing: ReviewCallTiming) {
  const { timed_calls: count, total_call_ms: total, slowest_call_ms: slowest } = timing;
  if (!count || total == null || slowest == null) return null;
  return (
    <span className="block">
      {quantity(count, 'timed call')} · Mean {runtime(Math.round(total / count))}
      {' · '}Slowest {runtime(slowest)}
    </span>
  );
}

export function ReviewTiming({
  metrics: m,
}: {
  readonly metrics: NonNullable<PullRequestReview['local_metrics']>;
}) {
  return (
    <Disclosure label="Review time and usage">
      <div className="space-y-1 text-sm tabular-nums text-muted-foreground">
        {m.stop_reason && <p>Review stopped · {stopName(m.stop_reason)}</p>}
        {m.model && <p>Requested model · {m.model}</p>}
        <p>
          Queue wait · {runtime(m.queue_wait_ms)} · Runtime ·{' '}
          {runtime(m.elapsed_ms)}
        </p>
        {m.to_findings_ms != null && (
          <p>Request to findings · {runtime(m.to_findings_ms)}</p>
        )}
        {callTiming(m)}
        <p>
          {m.calls === 0
            ? 'No reviewer calls'
            : `Token usage reported for ${m.usage_calls ?? 0} of ${m.calls} calls`}
        </p>
        {m.usage_calls ? (
          <p>
            {m.input_tokens?.toLocaleString()} input tokens (
            {m.cached_input_tokens?.toLocaleString()} cached)
            {' · '}
            {m.output_tokens?.toLocaleString()} output tokens
          </p>
        ) : null}
        {m.nightly_calls ? (
          <p>
            Nightly ran {m.nightly_calls}{' '}
            {m.nightly_calls === 1 ? 'call' : 'calls'} without per-call token
            receipts.
          </p>
        ) : null}
      </div>
    </Disclosure>
  );
}

function quantity(n: number, noun: string) {
  return `${n.toLocaleString()} ${noun}${n === 1 ? '' : 's'}`;
}

function fileSummary(coverage?: FileCoverage | null) {
  if (!coverage) return 'Unmeasured';
  const reasons = [
    coverage.generated_files && `${coverage.generated_files} generated`,
    coverage.lock_files && quantity(coverage.lock_files, 'lockfile'),
    coverage.binary_files && `${coverage.binary_files} binary`,
    coverage.filtered_files && `${coverage.filtered_files} filtered`,
    coverage.unclassified_files && `${coverage.unclassified_files} unclassified`,
  ].filter(Boolean);
  return (
    <>
      <span className="block">
        {coverage.omitted_files.toLocaleString()} of {quantity(coverage.files, 'file')}
        {' · '}{quantity(coverage.reviews, 'measured review')}
      </span>
      {reasons.join(' · ')}
    </>
  );
}

function stopSummary(reviews: Period['reviews']) {
  if (!reviews.stopped) return 'None';
  const reasons = Object.entries(reviews.stopped_by_reason ?? {});
  if (!reasons.length) return 'Unmeasured';
  reasons.sort((a, b) => b[1] - a[1]);
  return (
    <ul className="space-y-1">
      {reasons.map(([reason, count]) => (
        <li key={reason}>{stopName(reason)} · {count}</li>
      ))}
    </ul>
  );
}

function modelSummary(reviews: Period['reviews']) {
  const groups = Object.entries(reviews.by_model ?? {});
  if (!groups.length) return 'Unmeasured';
  return (
    <ul className="space-y-2 wrap-anywhere">
      {groups.map(([model, usage]) => (
        <li key={model}>
          <span className="block font-medium">
            {model === 'unattributed' ? 'Unattributed' : model}
          </span>
          {quantity(usage.calls, 'call')} · {usage.usage_calls} reporting
          {usage.nightly_calls ? ` · ${usage.nightly_calls} via Nightly` : null}
          {callTiming(usage)}
          {usage.calls_on_stopped_reviews ? (
            <span className="block">
              {quantity(usage.calls_on_stopped_reviews, 'call')} on stopped reviews
            </span>
          ) : null}
          {usage.usage_calls > 0 && (
            <span className="block">
              {quantity(usage.input_tokens + usage.output_tokens, 'reported token')}
            </span>
          )}
        </li>
      ))}
    </ul>
  );
}

function measurements({
  reviews: r,
  ratings,
  repairs,
  verification,
  fixes,
  scans,
}: Period) {
  const rated = ratings.rated ?? ratings.confirmed + ratings.false_positive;
  return {
    'Reviews finished': `${r.finished} of ${r.total}`,
    'With findings': r.with_findings,
    'Limited coverage': r.limited,
    'Files omitted': fileSummary(r.file_coverage),
    'Stopped reviews': r.stopped,
    'Why reviews stopped': stopSummary(r),
    'Failed deliveries': r.failed_delivery,
    'Timed queue waits': r.timed_queue,
    'Queue wait · median': runtime(r.median_queue_wait_ms),
    'Queue wait · p95': runtime(r.p95_queue_wait_ms),
    'Timed completions': r.timed,
    'Median runtime': runtime(r.median_ms),
    'Runtime · p95': runtime(r.p95_ms),
    'Timed reviews with findings': r.timed_findings,
    'Request to findings · median': runtime(r.median_to_findings_ms),
    'Request to findings · p95': runtime(r.p95_to_findings_ms),
    'Timed GitHub posts': r.timed_receipts ?? 0,
    'Request to GitHub receipt · median': runtime(r.median_to_receipt_ms),
    'Request to GitHub receipt · p95': runtime(r.p95_to_receipt_ms),
    'Review prompt size': r.sized
      ? `${(r.prompt_bytes / 1024).toFixed(1)} KiB in ${r.sized} jobs`
      : 'Unmeasured',
    'Reviewer calls': r.measured
      ? `${r.calls} in ${r.measured} jobs`
      : 'Unmeasured',
    'Calls reporting usage': r.calls
      ? `${r.usage_calls ?? 0} of ${r.calls}`
      : 'Unmeasured',
    'Calls by requested model': modelSummary(r),
    'Reported input tokens': r.usage_calls
      ? r.input_tokens.toLocaleString()
      : 'Unmeasured',
    'Of which cached': r.usage_calls
      ? r.cached_input_tokens.toLocaleString()
      : 'Unmeasured',
    'Reported output tokens': r.usage_calls
      ? r.output_tokens.toLocaleString()
      : 'Unmeasured',
    'Reviews with full token usage': r.reviews_with_full_usage ?? 0,
    'Tokens per review · median':
      r.median_review_tokens?.toLocaleString() ?? 'Unmeasured',
    'Tokens per review · p95':
      r.p95_review_tokens?.toLocaleString() ?? 'Unmeasured',
    'Nightly calls without receipts': r.routed_calls
      ? `${r.nightly_calls} of ${r.routed_calls}`
      : 'Unmeasured',
    'Batches started': r.measured ? r.batches : 'Unmeasured',
    'Citations corrected': r.measured
      ? `${r.citation_successes} of ${r.citation_retries}`
      : 'Unmeasured',
    'Over budget': r.measured ? r.over_budget : 'Unmeasured',
    'Confirmed findings': rated
      ? `${ratings.confirmed} of ${rated}`
      : 'Unrated',
    'False positives': rated
      ? `${ratings.false_positive} of ${rated}`
      : 'Unrated',
    'Precision on rated findings': rated && ratings.precision != null
      ? `${(ratings.precision * 100).toFixed(1)}% · ${rated} rated`
      : 'Unmeasured',
    'Review fixes pushed': `${fixes.pushed} of ${fixes.total}`,
    'Incident repairs merged': `${repairs.merged} of ${repairs.total}`,
    'Verified recoveries': verification
      ? `${verification.verified} of ${repairs.merged} merged`
      : 'Untracked',
    Recurrences: verification?.recurred ?? 'Untracked',
    Rollbacks: verification?.rolled_back ?? 'Untracked',
    'Complete scans': scans.complete,
    'Partial scans': scans.partial,
    'Stopped scans': scans.stopped,
  };
}

function Comparison({
  data,
  days,
}: {
  readonly data: Outcomes;
  readonly days: string;
}) {
  const current = measurements(data.current);
  const previous = measurements(data.previous);
  return (
    <>
      {data.current.reviews.truncated || data.previous.reviews.truncated ? (
        <p className="callout warning">
          Review totals cover the latest 10,000 requests per period.
        </p>
      ) : null}
      <Table className="tabular-nums">
        <TableHeader>
          <TableRow>
            <TableHead scope="col">Outcome</TableHead>
            <TableHead scope="col" className="text-right whitespace-normal">
              Last {days} days
            </TableHead>
            <TableHead scope="col" className="text-right whitespace-normal">
              Previous {days} days
            </TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {(Object.keys(current) as (keyof typeof current)[]).map((label) => (
            <TableRow key={label}>
              <TableHead scope="row" className="h-auto py-2 whitespace-normal">
                {label}
              </TableHead>
              <TableCell className="text-right whitespace-normal">
                {current[label]}
              </TableCell>
              <TableCell className="text-right whitespace-normal text-muted-foreground">
                {previous[label]}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <p className="mt-3 text-xs text-muted-foreground">
        Jobs and ratings use the request date. Scans use their last update.
        Omitted files are counted once per finished review with file counts.
        GitHub receipt time includes queueing and delivery retries. Token totals
        cover reporting calls. Per-review figures include only finished reviews
        with a receipt for every call. Precision is the share of rated findings
        you confirmed. It excludes unrated findings. Local ratings never change
        a verdict or trigger a fix.
      </p>
    </>
  );
}

function OutcomeReport() {
  const [days, setDays] = useState('7');
  const query = useQuery({
    queryKey: ['outcomes', days],
    queryFn: () => request<Outcomes>(`/api/outcomes?days=${days}`),
    refetchInterval: 30_000,
    retry: false,
  });
  const report = query.data ? (
    <Comparison data={query.data} days={days} />
  ) : (
    <output>Loading local outcomes…</output>
  );
  return (
    <div className="max-w-2xl pb-3">
      <div className="my-2 flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium">Retained local history</h3>
        <SelectMenu
          aria-label="Comparison period"
          value={days}
          options={periods}
          onValueChange={setDays}
        />
      </div>
      {query.isError ? (
        <div className="callout warning" role="alert">
          Could not refresh outcomes.{' '}
          <Button
            type="button"
            variant="link"
            onClick={() => void query.refetch()}
          >
            Retry
          </Button>
        </div>
      ) : (
        report
      )}
    </div>
  );
}

export function ReviewOutcomes() {
  return (
    <div className="px-(--panel-x)">
      <Disclosure label="Compare local outcomes">
        <OutcomeReport />
      </Disclosure>
    </div>
  );
}
