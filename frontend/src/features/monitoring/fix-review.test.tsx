import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { choose } from '../../test/select';
import { snapshotFixture } from '../../test/fixtures';
import type { PullRequestReview, ReviewFix, Snapshot } from '../../types';
import { ReviewsPage } from './reviews';
import { reviewInProgress } from './work-status';

const review: PullRequestReview = {
  id: 'PR-0010',
  repository: 'store',
  number: 37,
  pr_url: 'https://github.com/example/store/pull/37',
  status: 'changes_requested',
  head_sha: 'a'.repeat(40),
  superseded: false,
  updated: 33,
  fix: { available: true, checks: 3, job: null },
  reviews: [
    {
      role: 'bugs',
      round: 1,
      verdict: 'changes_requested',
      summary: 'Review complete.',
      findings: ['[High][Reliability] api.ts:9 — Handle timeout.'],
    },
  ],
};
const fix: ReviewFix = {
  id: 'FX-0001',
  status: 'queued',
  summary: '',
  updated: 40,
};

function mount(job: PullRequestReview, change: Partial<Snapshot> = {}) {
  const data: Snapshot = {
    ...snapshotFixture(),
    review_repositories: [{ id: 'store', github: 'example/store' }],
    pr_reviews: [job],
    ...change,
  };
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  client.setQueryData(['snapshot'], data);
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ReviewsPage />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return data;
}

let csrf: HTMLMetaElement;
beforeEach(() => {
  csrf = document.createElement('meta');
  csrf.name = 'opswatch-csrf';
  csrf.content = 'token';
  document.head.append(csrf);
});
afterEach(() => {
  csrf.remove();
  vi.unstubAllGlobals();
});

const button = () =>
  screen.queryByRole('button', { name: /Fix and push|Try fix again/ });

it('starts one fix from the saved review and shows its progress', async () => {
  const posts: [string, unknown][] = [];
  let data: Snapshot | undefined;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (path: string, options: RequestInit) => {
      if (options.method === 'POST') {
        posts.push([path, JSON.parse(String(options.body))]);
        return Response.json(fix, { status: 202 });
      }
      return Response.json({
        ...data,
        pr_reviews: [
          { ...review, fix: { available: false, checks: 3, job: fix } },
        ],
      });
    }),
  );
  data = mount(review);
  expect(button()).toHaveAccessibleDescription(
    /pushes one commit to this PR\. 3 local checks and two reviews must pass/,
  );
  await userEvent.click(button()!);
  expect(await screen.findByText(/Fix queued/)).toBeVisible();
  await waitFor(() => expect(button()).toBeNull());
  expect(posts).toEqual([['/api/reviews/PR-0010/fix', {}]]);
});

it('says when no local checks will run', () => {
  mount({ ...review, fix: { available: true, checks: 0, job: null } });
  expect(button()).toHaveAccessibleDescription(/no local checks set up/);
});

it('needs a running repair worker', () => {
  mount(review, { repair_worker: { status: 'stale' } });
  expect(button()).toBeDisabled();
  expect(button()).toHaveAccessibleDescription(/Start the repair worker/);
});

it('stays hidden when an older local service sends no fix details', () => {
  mount({ ...review, fix: undefined });
  expect(button()).toBeNull();
});

it('links the pushed commit and stops polling', () => {
  const pushed: ReviewFix = {
    ...fix,
    status: 'pushed',
    commit_url: `https://github.com/example/store/commit/${'b'.repeat(40)}`,
  };
  const job = { ...review, fix: { available: false, checks: 3, job: pushed } };
  mount(job);
  expect(screen.getByRole('link', { name: /View fix commit/ })).toHaveAttribute(
    'href',
    pushed.commit_url,
  );
  expect(button()).toBeNull();
  expect(reviewInProgress(job)).toBe(false);
});

it('explains a stopped fix, rejects an unsafe link and offers a retry', () => {
  mount({
    ...review,
    fix: {
      available: true,
      checks: 3,
      job: {
        ...fix,
        status: 'blocked',
        failed_check: 'Check 2 of 3 (bun)',
        commit_url: 'javascript:alert(1)',
      },
    },
  });
  expect(screen.getByText(/Nothing was pushed/)).toBeVisible();
  expect(screen.getByText('Failed check: Check 2 of 3 (bun)')).toBeVisible();
  expect(screen.queryByRole('link', { name: /View fix commit/ })).toBeNull();
  expect(button()).toHaveTextContent('Try fix again');
});

it('settles an unlinked merged PR and retains the stopped fix in history', async () => {
  mount({
    ...review,
    pr_state: 'merged',
    comment_status: 'failed',
    fix: {
      available: true,
      checks: 0,
      job: {
        ...fix,
        status: 'blocked',
        error: 'The pull request is no longer open. Nothing was pushed.',
      },
    },
  });
  expect(screen.getByText(/0 active · 0 need attention/)).toBeVisible();
  expect(screen.getByText('PR merged')).toBeVisible();
  expect(button()).toBeNull();
  expect(screen.queryByText(/Nothing was pushed/)).toBeNull();
  await userEvent.click(screen.getByRole('button', { name: /Review history/ }));
  expect(screen.getByText(/Nothing was pushed/)).toBeVisible();
  expect(screen.getByText('Handle timeout.')).toBeVisible();
  expect(button()).toBeNull();
});

it('searches structured findings while keeping older reports readable', async () => {
  mount({
    ...review,
    reviews: [
      {
        ...review.reviews![0],
        findings: [
          '[High][Reliability] api.ts:9 — Handle timeout. Fix: Retry once. Verify: Simulate a timeout.',
          'Medium — src/app.py:12–17 — Recheck on submit.',
          'Older plain report.',
          '[Medium][Testing] src/test.py:4 — Add coverage.',
          'Last finding.',
        ],
      },
    ],
  });
  expect(screen.getByText('Retry once.')).toBeVisible();
  expect(screen.getByText('Simulate a timeout.')).toBeVisible();
  expect(screen.getByText('Older plain report.')).toBeVisible();
  await choose(
    screen.getByRole('combobox', { name: 'Finding severity' }),
    'Medium',
  );
  expect(screen.getByText('src/app.py:12–17')).toBeVisible();
  expect(screen.getByText('src/test.py:4')).toBeVisible();
  expect(screen.queryByText('Handle timeout.')).toBeNull();
  await userEvent.type(
    screen.getByRole('searchbox', { name: 'Search findings' }),
    'app.py',
  );
  expect(screen.getByText('src/app.py:12–17')).toBeVisible();
  expect(screen.queryByText('src/test.py:4')).toBeNull();
});

it('polls queued and running reviews while rechecking a previously closed PR', () => {
  const job = { ...review, pr_state: 'closed' as const };
  expect(reviewInProgress({ ...job, status: 'queued' })).toBe(true);
  expect(reviewInProgress({ ...job, status: 'reviewing' })).toBe(true);
  expect(
    reviewInProgress({ ...job, status: 'blocked', comment_status: 'pending' }),
  ).toBe(false);
});

it('restores attention and fix actions after a confirmed reopen despite an older closed repair', async () => {
  mount(
    { ...review, pr_state: null, open_observed_at: 2 },
    {
      repairs: [
        {
          id: 'RF-0001',
          incident: 'OW-0001',
          status: 'closed',
          pr_url: review.pr_url,
          updated: 1,
        },
      ],
    },
  );
  await choose(
    screen.getByLabelText('Filter agent reviews'),
    'Needs attention',
  );
  expect(screen.queryByText('PR closed')).toBeNull();
  expect(button()).toBeEnabled();
});

it('keeps a newer linked closure ahead of an older open observation', () => {
  mount(
    { ...review, open_observed_at: 1 },
    {
      repairs: [
        {
          id: 'RF-0001',
          incident: 'OW-0001',
          status: 'closed',
          pr_url: review.pr_url,
          updated: 2,
        },
      ],
    },
  );
  expect(screen.getByText('PR closed')).toBeVisible();
  expect(button()).toBeNull();
});

it.each(['closed', 'merged'] as const)(
  'keeps a live fix visible under Active when the PR is %s',
  async (state) => {
    mount({
      ...review,
      pr_state: state,
      fix: { available: false, checks: 3, job: { ...fix, status: 'coding' } },
    });
    await choose(screen.getByLabelText('Filter agent reviews'), 'Active');
    const history = screen.getByRole('button', { name: /Review history/ });
    expect(history).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText('The agent is fixing the findings.')).toBeVisible();
    expect(button()).toBeNull();
    await userEvent.click(history);
    expect(screen.getByText('The agent is fixing the findings.')).toBeVisible();
    expect(screen.getByText('Handle timeout.')).toBeVisible();
  },
);
