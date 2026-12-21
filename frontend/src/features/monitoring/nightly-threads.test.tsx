import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import type { PullRequestReview } from '../../types';
import { NightlyThreadLinks } from './nightly-threads';
import { RepairOutcome } from './repair-outcome';
import { ReviewsPage } from './reviews';

const environment = '11111111-1111-1111-1111-111111111111';
const path = (index: number) =>
  `${environment}/mcp%3A22222222-2222-2222-2222-22222222222${index}`;

it('opens separate desktop destinations for the PR reviewers and the fix', () => {
  const review: PullRequestReview = {
    id: 'PR-0042',
    repository: 'store',
    number: 37,
    pr_url: 'https://github.com/example/store/pull/37',
    status: 'changes_requested',
    updated: 33,
    nightly_threads: { bugs: path(1), quality: path(2) },
    fix: {
      available: false,
      checks: 3,
      job: {
        id: 'FX-0007',
        status: 'coding',
        summary: '',
        updated: 40,
        nightly_threads: { coding: path(3) },
      },
    },
  };
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity } },
  });
  client.setQueryData(['snapshot'], {
    ...snapshotFixture(),
    review_repositories: [{ id: 'store', github: 'example/store' }],
    pr_reviews: [review],
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ReviewsPage />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  for (const [i, name] of [
    'Bug review thread for PR-0042',
    'Quality & security thread for PR-0042',
    'Coding thread for FX-0007',
  ].entries()) {
    const link = screen.getByRole('link', {
      name: `Open ${name} in T3 Code Nightly`,
    });
    expect(link).toHaveAttribute('href', `t3code://threads/${path(i + 1)}`);
    expect(link).not.toHaveAttribute('target');
  }
});

it('retains the first repair review when a second round starts', () => {
  render(
    <RepairOutcome
      job={{
        id: 'RF-0012',
        incident: 'OW-0001',
        status: 'reviewing',
        updated: 45,
        nightly_threads: { coding: path(1), bugs: path(2), bugs2: path(3) },
      }}
    />,
  );
  expect(
    screen.getByRole('link', { name: /Bug review · Round 1/ }),
  ).toHaveAttribute('href', `t3code://threads/${path(2)}`);
  expect(
    screen.getByRole('link', { name: /Bug review · Round 2/ }),
  ).toHaveAttribute('href', `t3code://threads/${path(3)}`);
});

it('renders no controls for legacy jobs, untrusted URLs, or prompt parameters', () => {
  const { container, rerender } = render(
    <NightlyThreadLinks job={{ id: 'RF-0001' }} />,
  );
  expect(container).toBeEmptyDOMElement();
  for (const coding of [
    'javascript:alert(1)',
    't3code://new',
    path(1) + '?prompt=test',
    path(1) + '#x',
    path(1) + '/..',
  ]) {
    rerender(
      <NightlyThreadLinks
        job={{ id: 'RF-0001', nightly_threads: { coding } }}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  }
});
