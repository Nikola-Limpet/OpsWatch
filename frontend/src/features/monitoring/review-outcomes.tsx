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

interface Period {
  reviews: {
    total: number;
    finished: number;
    with_findings: number;
    limited: number;
    stopped: number;
    failed_delivery: number;
    measured: number;
    timed: number;
    median_ms: number | null;
    p95_ms: number | null;
    timed_findings: number;
    median_to_findings_ms: number | null;
    p95_to_findings_ms: number | null;
    prompt_bytes: number;
    sized: number;
    calls: number;
    batches: number;
    citation_retries: number;
    citation_successes: number;
    over_budget: number;
    truncated: boolean;
  };
  ratings: { confirmed: number; false_positive: number };
  repairs: { total: number; merged: number };
  verification: { tracked: number; verified: number; recurred: number; rolled_back: number } | null;
  fixes: { total: number; pushed: number };
  scans: { complete: number; partial: number; stopped: number };
}

type Outcomes = { current: Period; previous: Period };
const periods = [
  { value: '7', label: '7 days' },
  { value: '30', label: '30 days' },
];

function runtime(ms: number | null) {
  if (ms == null) return 'Unmeasured';
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  return `${(ms / 60000).toFixed(1)} min`;
}

function measurements({ reviews: r, ratings, repairs, verification, fixes, scans }: Period) {
  const rated = ratings.confirmed + ratings.false_positive;
  return {
    'Reviews finished': `${r.finished} of ${r.total}`,
    'With findings': r.with_findings,
    'Limited coverage': r.limited,
    'Stopped reviews': r.stopped,
    'Failed deliveries': r.failed_delivery,
    'Timed completions': r.timed,
    'Median runtime': runtime(r.median_ms),
    '95th percentile': runtime(r.p95_ms),
    'Timed reviews with findings': r.timed_findings,
    'Request to findings · median': runtime(r.median_to_findings_ms),
    'Request to findings · p95': runtime(r.p95_to_findings_ms),
    'Review prompt size': r.sized
      ? `${(r.prompt_bytes / 1024).toFixed(1)} KiB in ${r.sized} jobs`
      : 'Unmeasured',
    'Reviewer calls': r.measured
      ? `${r.calls} in ${r.measured} jobs`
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
    'Review fixes pushed': `${fixes.pushed} of ${fixes.total}`,
    'Incident repairs merged': `${repairs.merged} of ${repairs.total}`,
    'Verified recoveries': verification
      ? `${verification.verified} of ${repairs.merged} merged` : 'Untracked',
    'Recurrences': verification?.recurred ?? 'Untracked',
    'Rollbacks': verification?.rolled_back ?? 'Untracked',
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
        Jobs use the request date. Ratings and scans use their last update.
        Ratings cover only findings you marked locally. They never change a
        verdict or trigger a fix.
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
      ) : query.data ? (
        <Comparison data={query.data} days={days} />
      ) : (
        <p role="status">Loading local outcomes…</p>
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
