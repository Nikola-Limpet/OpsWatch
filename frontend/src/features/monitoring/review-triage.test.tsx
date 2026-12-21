import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import { choose } from '../../test/select';
import type { PullRequestReview } from '../../types';
import { ReviewsPage } from './reviews';
import { filterReview, noFilters, rankedFindings } from './review-triage';

const job: PullRequestReview = {
  id: 'PR-0001',
  repository: 'store',
  number: 27,
  pr_url: 'https://github.com/example/store/pull/27',
  status: 'changes_requested',
  updated: 33,
  reviews: [
    {
      role: 'bugs',
      round: 1,
      verdict: 'changes_requested',
      summary: 'Review complete.',
      findings: [
        'Old report',
        '[Low][Security] app.ts:4 — Check access.',
        '[High][Reliability] api.ts:9 — Handle timeout.',
      ],
    },
  ],
};

it('ranks findings and combines filters on one finding while preserving legacy reports', async () => {
  const user = userEvent.setup();
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity } },
  });
  client.setQueryData(['snapshot'], {
    ...snapshotFixture(),
    pr_reviews: [job],
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ReviewsPage />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  expect(screen.getAllByRole('listitem').map((row) => row.textContent)).toEqual(
    [
      expect.stringContaining('High · Reliability'),
      expect.stringContaining('Low · Security'),
      'Bug reviewOld report',
    ],
  );
  await choose(
    screen.getByRole('combobox', { name: 'Finding category' }),
    'Security',
    user,
  );
  expect(screen.queryByText('Handle timeout.')).toBeNull();
  expect(screen.getByText('Check access.')).toBeVisible();
  await choose(
    screen.getByRole('combobox', { name: 'Finding severity' }),
    'High',
    user,
  );
  expect(screen.getByText('No matching reviews')).toBeVisible();
  await user.click(
    screen.getByRole('button', { name: 'Clear finding filters' }),
  );
  await user.type(
    screen.getByRole('searchbox', { name: 'Search findings' }),
    'OLD',
  );
  expect(screen.getByText('Old report')).toBeVisible();
  expect(screen.queryByText('Check access.')).toBeNull();
});

it('includes credential warnings in Security without treating them as rated findings', () => {
  const warning = {
    ...job,
    reviews: [],
    review_progress: {
      files: 1,
      completed: 1,
      batches: 1,
      omitted_files: 1,
      masked_lines: 0,
      flagged_files: 1,
    },
  };
  const filters = { ...noFilters, category: 'Security' };
  expect(filterReview(warning, filters)).toEqual(warning);
  expect(filterReview(warning, { ...filters, severity: 'High' })).toBeNull();
  expect(filterReview({ ...job, reviews: [] }, filters)).toBeNull();
});

it.each(['incomplete', 'finding'] as const)(
  'surfaces %s security checks without model text',
  (access) => {
    const review: PullRequestReview = {
      ...job,
      reviews: [
        {
          role: 'quality',
          round: 1,
          verdict: 'blocked',
          summary: 'Check access',
          findings: [],
          security: { access, privacy: 'reviewed', delivery: 'unaffected' },
        },
      ],
    };
    expect(
      filterReview(review, { ...noFilters, category: 'Security' }),
    ).toEqual(review);
  },
);

it('combines both reviewers before filtering while keeping redacted evidence distinct', () => {
  const detail =
    'src/api.py:8 — Missing guard. Fix: Restore guard. Verify: Check both accounts.';
  const reviews = [
    {
      ...job.reviews![0],
      findings: ['[High][Correctness] ' + detail, 'x:1 [redacted]'],
    },
    {
      ...job.reviews![0],
      role: 'quality' as const,
      findings: ['[Medium][Security] ' + detail, 'x:1 [redacted]'],
    },
  ];
  const combined = rankedFindings(reviews);
  expect(combined).toHaveLength(3);
  expect(combined[0].raw).toBe('[High][Security] ' + detail);
  expect(combined[0].roles.size).toBe(2);
  const matches = filterReview(
    { ...job, reviews },
    {
      category: 'Security',
      severity: 'High',
      search: 'GUARD',
    },
  );
  expect(rankedFindings(matches?.reviews).map((item) => item.raw)).toEqual([
    combined[0].raw,
  ]);
});

it('accepts legacy reviews without a findings array', () => {
  const legacy = JSON.parse(JSON.stringify(job));
  delete legacy.reviews[0].findings;
  expect(rankedFindings(legacy.reviews)).toEqual([]);
  expect(filterReview(legacy, { ...noFilters, search: 'anything' })).toBeNull();
});
