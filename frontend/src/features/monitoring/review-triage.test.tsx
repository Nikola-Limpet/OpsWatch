import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import { choose } from '../../test/select';
import type { PullRequestReview } from '../../types';
import { ReviewsPage } from './reviews';
import { ReviewFindings } from './review-findings';
import {
  filterReview,
  groupFindings,
  noFilters,
  rankedFindings,
} from './review-triage';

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

it('filters identical masked findings by their own rating and skips ineligible reports', () => {
  const masked = '[High][Security] api.ts:9 — [redacted]';
  const first = { id: 'a'.repeat(64), decision: null };
  const second = { id: 'b'.repeat(64), decision: 'confirmed' as const };
  const role = { ...job.reviews![0], findings: [masked, masked], assessments: [first, second] };
  const review = { ...job, reviews: [role] };
  const pending = { ...noFilters, category: 'Security', rating: 'pending' };
  expect(filterReview(review, pending)?.reviews?.[0]).toMatchObject({
    findings: [masked],
    assessments: [first],
  });
  expect(filterReview(review, { ...pending, rating: 'confirmed' })?.reviews?.[0])
    .toMatchObject({ findings: [masked], assessments: [second] });
  expect(filterReview(review, { ...pending, rating: 'false_positive' })).toBeNull();
  expect(filterReview(job, pending)).toBeNull();
});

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
      ...noFilters,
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

it('shares one location while keeping both fixes, ratings and independent filter matches', async () => {
  const user = userEvent.setup();
  const reviews = [
    {
      ...job.reviews![0],
      findings: [
        '[Medium][Correctness] cart.ts:7 — Cents drift. Fix: Use integers. Verify: Add totals.',
      ],
      assessments: [
        { id: 'a'.repeat(64), decision: 'false_positive' as const },
      ],
    },
    {
      ...job.reviews![0],
      role: 'quality' as const,
      findings: [
        '[High][Correctness] cart.ts:7 — Wrong total. Fix: Round once. Verify: Test cents.',
      ],
      assessments: [{ id: 'b'.repeat(64), decision: 'confirmed' as const }],
    },
  ];
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ReviewFindings reviews={reviews} reviewing={false} />
    </QueryClientProvider>,
  );
  expect(screen.getAllByRole('listitem')).toHaveLength(1);
  expect(screen.getAllByText('cart.ts:7')).toHaveLength(1);
  expect(screen.getByText('Wrong total.')).toBeVisible();
  expect(screen.getByText('Cents drift.')).toBeVisible();
  expect(screen.getByText('Round once.')).toBeVisible();
  expect(
    screen.getByRole('button', { name: 'Confirmed', pressed: true }),
  ).toBeVisible();
  expect(
    screen.getByRole('button', { name: 'False positive', pressed: true }),
  ).toBeVisible();
  await user.click(
    screen.getByRole('button', {
      name: 'Fix and verification',
      expanded: false,
    }),
  );
  expect(screen.getByText('Use integers.')).toBeVisible();
  expect(screen.getByText('Add totals.')).toBeVisible();

  const filtered = filterReview(
    { ...job, reviews },
    { ...noFilters, search: 'drift' },
  );
  const remaining = groupFindings(filtered!.reviews!);
  expect(remaining).toHaveLength(1);
  expect(remaining[0].related).toBeUndefined();
  expect(remaining[0].primary.assessment).toEqual(reviews[0].assessments[0]);
});

it.each(['[redacted]', '[omitted]', '[line omitted]'])(
  'does not group masked evidence, other locations, categories or the same reviewer (%s)',
  (marker) => {
    const original = '[Medium][Testing] app.ts:8 — Missing check.';
    const masked = `[High][Security] app.ts:9 — ${marker}`;
    const reviews = [
      { ...job.reviews![0], findings: [original, original + ' More.', masked] },
      {
        ...job.reviews![0],
        role: 'quality' as const,
        findings: [
          '[High][Security] app.ts:8 — Missing gate.',
          '[High][Testing] app.ts:10 — Missing check.',
          masked,
        ],
      },
    ];
    expect(groupFindings(reviews)).toHaveLength(6);
  },
);
