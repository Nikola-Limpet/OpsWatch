import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import { choose } from '../../test/select';
import type { FindingAssessment, PullRequestReview } from '../../types';
import { ReviewsPage } from './reviews';

const id = '5'.repeat(64);
function dashboard(
  local: boolean,
  decision: FindingAssessment['decision'] = null,
) {
  const job: PullRequestReview = {
    id: 'PR-0001',
    repository: 'cart',
    number: 9,
    pr_url: 'https://github.com/owner/cart/pull/9',
    status: 'changes_requested',
    updated: 19,
    local_metrics: local
      ? {
          model: 'gpt-6.1-sol',
          calls: 2,
          usage_calls: 1,
          input_tokens: 500,
          cached_input_tokens: 30,
          output_tokens: 52,
          queue_wait_ms: 7200000,
          elapsed_ms: 90000,
          timed_calls: 2,
          total_call_ms: 130000,
          slowest_call_ms: 78000,
          to_findings_ms: 7290000,
        }
      : undefined,
    reviews: [
      {
        role: 'bugs',
        round: 1,
        verdict: 'changes_requested',
        summary: 'Review ready.',
        findings: [
          '[Low][Testing] cart.ts:4 — Cover the cart.',
          '[High][Security] cart.ts:8 — Restrict access.',
        ],
        assessments: local
          ? [
              { id: '4'.repeat(64), decision: null },
              { id, decision },
            ]
          : undefined,
      },
    ],
  };
  return { ...snapshotFixture(), local_outcomes: local, pr_reviews: [job] };
}

function show(local = true) {
  const client = new QueryClient();
  client.setQueryData(['snapshot'], dashboard(local));
  const meta = document.createElement('meta');
  meta.name = 'opswatch-csrf';
  meta.content = 'local-token';
  document.head.append(meta);
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ReviewsPage />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return userEvent.setup();
}

afterEach(() => {
  document.querySelector('meta[name="opswatch-csrf"]')?.remove();
  vi.unstubAllGlobals();
});

it('keeps feedback and local analytics off the relay', () => {
  const fetcher = vi.fn();
  vi.stubGlobal('fetch', fetcher);
  show(false);
  expect(
    screen.queryByRole('button', { name: 'Compare local outcomes' }),
  ).toBeNull();
  expect(screen.queryByRole('group', { name: 'Local rating' })).toBeNull();
  expect(screen.queryByRole('combobox', { name: 'Finding rating' })).toBeNull();
  expect(
    screen.queryByRole('button', { name: 'Review time and usage' }),
  ).toBeNull();
  expect(fetcher).not.toHaveBeenCalled();
});

it('separates time in the queue from runtime and labels partial usage', async () => {
  const user = show();
  await user.click(
    screen.getByRole('button', { name: 'Review time and usage' }),
  );
  expect(
    screen.getByText('Queue wait · 2.0 h · Runtime · 1.5 min'),
  ).toBeVisible();
  expect(
    screen.getByText('Token usage reported for 1 of 2 calls'),
  ).toBeVisible();
  expect(screen.getByText('Requested model · gpt-6.1-sol')).toBeVisible();
  expect(
    screen.getByText('2 timed calls · Mean 1.1 min · Slowest 1.3 min'),
  ).toBeVisible();
  expect(
    screen.getByText('500 input tokens (30 cached) · 52 output tokens'),
  ).toBeVisible();
});

it('keeps the correct finding after filtering and allows clearing a local rating', async () => {
  const writes: RequestInit[] = [];
  let decision: FindingAssessment['decision'] = null;
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/snapshot')
      return Response.json(dashboard(true, decision));
    if (path !== '/api/reviews/feedback') throw new Error('Unexpected request');
    writes.push(options);
    decision = JSON.parse(String(options.body)).decision;
    return Response.json({ decision });
  });
  const user = show();
  await choose(
    screen.getByRole('combobox', { name: 'Finding category' }),
    'Security',
    user,
  );
  const rating = () => screen.getByRole('button', { name: 'False positive' });
  await user.click(rating());
  await waitFor(() => expect(rating()).toHaveAttribute('aria-pressed', 'true'));
  expect(writes[0].method).toBe('POST');
  expect(new Headers(writes[0].headers).get('X-OpsWatch-CSRF')).toBe(
    'local-token',
  );
  expect(JSON.parse(String(writes[0].body))).toEqual({
    id,
    decision: 'false_positive',
    previous: null,
  });
  await user.click(rating());
  await waitFor(() =>
    expect(rating()).toHaveAttribute('aria-pressed', 'false'),
  );
  expect(JSON.parse(String(writes[1].body))).toEqual({
    id,
    decision: null,
    previous: 'false_positive',
  });
  expect(screen.getByText('Restrict access.')).toBeVisible();
});

it('removes each assessed item from Needs rating and can bring it back', async () => {
  let decision: FindingAssessment['decision'] = null;
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/snapshot')
      return Response.json(dashboard(true, decision));
    if (path !== '/api/reviews/feedback') throw new Error('Unexpected request');
    const body = JSON.parse(String(options.body));
    expect(body.id).toBe(id);
    decision = body.decision;
    return Response.json({ decision });
  });
  const user = show();
  const filter = () => screen.getByRole('combobox', { name: 'Finding rating' });
  await choose(filter(), 'Needs rating', user);
  expect(screen.getAllByRole('group', { name: 'Local rating' })).toHaveLength(2);
  await user.click(screen.getAllByRole('button', { name: 'Confirmed' })[0]);
  await waitFor(() => expect(screen.queryByText('Restrict access.')).toBeNull());
  expect(screen.getByText('Cover the cart.')).toBeVisible();
  await choose(filter(), 'False positives', user);
  expect(screen.getByText('No matching reviews')).toBeVisible();
  await choose(filter(), 'Confirmed findings', user);
  expect(screen.getByText('Restrict access.')).toBeVisible();
  await user.click(screen.getByRole('button', { name: 'Confirmed' }));
  expect(await screen.findByText('No matching reviews')).toBeVisible();
  await choose(filter(), 'Needs rating', user);
  expect(screen.getAllByRole('group', { name: 'Local rating' })).toHaveLength(2);
});

it('resyncs a conflicting rating without replaying it or claiming a save', async () => {
  const fetcher = vi.fn(async (path: string) =>
    path === '/api/snapshot'
      ? Response.json(dashboard(true, 'confirmed'))
      : Response.json({ error: 'This rating changed.' }, { status: 409 }),
  );
  vi.stubGlobal('fetch', fetcher);
  const user = show();
  await user.click(
    screen.getAllByRole('button', { name: 'False positive' })[0],
  );
  expect(await screen.findByText('This rating changed.')).toBeVisible();
  expect(
    screen.getAllByRole('button', { name: 'Confirmed' })[0],
  ).toHaveAttribute('aria-pressed', 'true');
  expect(fetcher.mock.calls.map(([path]) => path)).toEqual([
    '/api/reviews/feedback',
    '/api/snapshot',
  ]);
});

function unmeasuredPeriod() {
  return {
    reviews: {
      total: 7,
      finished: 5,
      with_findings: 1,
      limited: 2,
      stopped: 2,
      failed_delivery: 0,
      measured: 0,
      timed: 0,
      timed_queue: 0,
      timed_findings: 0,
      sized: 0,
      median_ms: null,
      p95_ms: null,
      calls: 0,
      batches: 0,
      citation_retries: 0,
      citation_successes: 0,
      over_budget: 0,
      truncated: false,
    },
    ratings: { confirmed: 0, false_positive: 0, rated: 0, precision: null },
    repairs: { total: 3, merged: 1 },
    fixes: { total: 2, pushed: 1 },
    scans: { complete: 2, partial: 1, stopped: 0 },
  };
}

it('retries an unavailable comparison without changing its period', async () => {
  const period = unmeasuredPeriod();
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ current: period, previous: period }))
    .mockResolvedValueOnce(Response.json({ error: 'Unavailable' }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ current: period, previous: period }));
  vi.stubGlobal('fetch', fetcher);
  const user = show();
  await user.click(
    screen.getByRole('button', { name: 'Compare local outcomes' }),
  );
  expect(await screen.findByText('Previous 7 days')).toBeVisible();
  await choose(
    screen.getByRole('combobox', { name: 'Comparison period' }),
    '30 days',
    user,
  );
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Could not refresh outcomes.',
  );
  expect(screen.queryByRole('table')).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(2);
  await user.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await screen.findByText('Previous 30 days')).toBeVisible();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
    '/api/outcomes?days=7',
    '/api/outcomes?days=30',
    '/api/outcomes?days=30',
  ]);
});

it('loads only on demand, compares periods and keeps missing measurements visible', async () => {
  const period = unmeasuredPeriod();
  const fetcher = vi.fn(async () =>
    Response.json({
      current: {
        ...period,
        reviews: {
          ...period.reviews,
          stopped_by_reason: { timeout: 1, superseded: 1 },
          file_coverage: {
            reviews: 4, files: 17, omitted_files: 3, lock_files: 2,
            binary_files: 0, generated_files: 0, filtered_files: 0, unclassified_files: 1,
          },
          by_model: {
            'gpt-6.1-sol': {
              calls: 3, jobs: 1, usage_calls: 3, input_tokens: 450, output_tokens: 30,
            },
            unattributed: {
              calls: 2, jobs: 1, usage_calls: 0, input_tokens: 0, output_tokens: 0,
              timed_calls: 2, total_call_ms: 8000, slowest_call_ms: 6500,
              nightly_calls: 2, calls_on_stopped_reviews: 2,
            },
          },
          measured: 2,
          timed: 2,
          timed_queue: 2,
          median_queue_wait_ms: 30000,
          p95_queue_wait_ms: 60000,
          usage_calls: 3,
          input_tokens: 450,
          cached_input_tokens: 12,
          output_tokens: 30,
          timed_findings: 1,
          timed_receipts: 2,
          median_to_receipt_ms: 44000,
          p95_to_receipt_ms: 174700,
          reviews_with_full_usage: 1,
          median_review_tokens: 332,
          p95_review_tokens: 332,
          nightly_calls: 2,
          routed_calls: 5,
          median_to_findings_ms: 240000,
          p95_to_findings_ms: 240000,
          calls: 5,
          median_ms: 1500,
          p95_ms: 5400,
        },
        ratings: { confirmed: 7, false_positive: 2, rated: 9, precision: 7 / 9 },
      },
      previous: period,
    }),
  );
  vi.stubGlobal('fetch', fetcher);
  const user = show();
  expect(fetcher).not.toHaveBeenCalled();
  await user.click(
    screen.getByRole('button', { name: 'Compare local outcomes' }),
  );
  const table = within(await screen.findByRole('table'));
  expect(table.getByText('Timed out · 1')).toBeVisible();
  expect(table.getByText('Revision changed · 1')).toBeVisible();
  expect(table.getByText('3 of 17 files · 4 measured reviews')).toBeVisible();
  expect(table.getByText('2 lockfiles · 1 unclassified')).toBeVisible();
  expect(table.getByText('gpt-6.1-sol')).toBeVisible();
  expect(table.getByText('480 reported tokens')).toBeVisible();
  expect(table.getByText('Unattributed')).toBeVisible();
  expect(table.getByText(/2 via Nightly/)).toBeVisible();
  expect(table.getByText('2 timed calls · Mean 4.0 s · Slowest 6.5 s')).toBeVisible();
  expect(table.getByText('2 calls on stopped reviews')).toBeVisible();
  expect(table.queryByText('0 reported tokens')).toBeNull();
  expect(
    table.getByRole('row', { name: 'Queue wait · median 30.0 s Unmeasured' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'Calls reporting usage 3 of 5 Unmeasured' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'Reported input tokens 450 Unmeasured' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', {
      name: 'Request to findings · median 4.0 min Unmeasured',
    }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'Median runtime 1.5 s Unmeasured' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', {
      name: 'Request to GitHub receipt · median 44.0 s Unmeasured',
    }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'Tokens per review · p95 332 Unmeasured' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', {
      name: 'Nightly calls without receipts 2 of 5 Unmeasured',
    }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'False positives 2 of 9 Unrated' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', {
      name: 'Precision on rated findings 77.8% · 9 rated Unmeasured',
    }),
  ).toBeVisible();
  await choose(
    screen.getByRole('combobox', { name: 'Comparison period' }),
    '30 days',
    user,
  );
  expect(await screen.findByText('Previous 30 days')).toBeVisible();
  expect(fetcher).toHaveBeenNthCalledWith(
    1,
    '/api/outcomes?days=7',
    expect.anything(),
  );
  expect(fetcher).toHaveBeenNthCalledWith(
    2,
    '/api/outcomes?days=30',
    expect.anything(),
  );
});
