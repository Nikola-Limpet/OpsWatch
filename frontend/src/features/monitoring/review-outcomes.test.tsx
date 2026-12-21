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
  expect(fetcher).not.toHaveBeenCalled();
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

it('loads only on demand, compares periods and keeps missing measurements visible', async () => {
  const period = {
    reviews: {
      total: 7,
      finished: 5,
      with_findings: 1,
      limited: 2,
      stopped: 2,
      failed_delivery: 0,
      measured: 0,
      timed: 0,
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
    ratings: { confirmed: 0, false_positive: 0 },
    repairs: { total: 3, merged: 1 },
    fixes: { total: 2, pushed: 1 },
    scans: { complete: 2, partial: 1, stopped: 0 },
  };
  const fetcher = vi.fn(async () =>
    Response.json({
      current: {
        ...period,
        reviews: {
          ...period.reviews,
          measured: 2,
          timed: 2,
          timed_findings: 1,
          median_to_findings_ms: 240000,
          p95_to_findings_ms: 240000,
          calls: 5,
          median_ms: 1500,
          p95_ms: 5400,
        },
        ratings: { confirmed: 7, false_positive: 2 },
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
  expect(
    table.getByRole('row', {
      name: 'Request to findings · median 4.0 min Unmeasured',
    }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'Median runtime 1.5 s Unmeasured' }),
  ).toBeVisible();
  expect(
    table.getByRole('row', { name: 'False positives 2 of 9 Unrated' }),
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
