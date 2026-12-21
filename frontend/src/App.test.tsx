import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory } from '@tanstack/react-router';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { App, createAppRouter, redirectLegacyHash } from './App';
import { snapshotFixture } from './test/fixtures';

describe('React dashboard routing and freshness', () => {
  it('keeps local service warnings visible when a late confirmation is dismissed', async () => {
    const client = new QueryClient();
    const data = snapshotFixture();
    data.monitor.restart_required = true;
    data.automation = { telegram_unavailable: true };
    client.setQueryData(['snapshot'], data);
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/projects'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    await screen.findByText(/Some saved monitoring settings are not active/);
    await act(async () => {
      window.dispatchEvent(new CustomEvent('opswatch:late-confirmation'));
    });
    expect(screen.getByText(/confirmed the request late/)).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByText(/confirmed the request late/)).toBeNull();
    expect(screen.getByText(/Telegram commands are unavailable/)).toBeVisible();
    expect(screen.getByText(/Some saved monitoring settings are not active/)).toBeVisible();
  });
  it('keeps the current navigation destination selected for saved detail URLs', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    client.setQueryData(['snapshot'], snapshotFixture());
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/projects?ref=OW-0024'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    await screen.findByRole('heading', { level: 1, name: 'Projects' });
    expect(
      screen.getByRole('link', { name: 'Projects' }),
    ).toHaveAttribute('aria-current', 'page');
    expect(
      screen.getByRole('link', { name: 'Reports' }),
    ).not.toHaveAttribute('aria-current');
  });
  it('navigates between real React monitoring pages from the app sidebar', async () => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    client.setQueryData(['snapshot'], snapshotFixture());
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/projects'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Projects' }),
    ).toBeVisible();
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
    await user.click(screen.getByRole('link', { name: 'Database queries' }));
    expect(
      await screen.findByRole('heading', {
        level: 1,
        name: 'Database queries',
      }),
    ).toBeVisible();
    expect(screen.getByText(/No query samples recorded/)).toBeVisible();
    expect(router.state.location.pathname).toBe('/queries');
  });
  it('keeps PR requests, navigation counts and worker status separate from agent work', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    const data = snapshotFixture();
    data.review_repositories = [{ id: 'store', github: 'example/store' }];
    data.pr_reviews = [
      {
        id: 'PR-0007',
        repository: 'store',
        number: 7,
        status: 'reviewing',
        pr_url: 'https://github.com/example/store/pull/7',
        updated: 10,
      },
    ];
    data.review_worker = { status: 'running' };
    data.repair_worker = { status: 'stale' };
    client.setQueryData(['snapshot'], data);
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/agents'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    await screen.findByRole('heading', { level: 1, name: 'Agent work' });
    const work = screen.getByRole('link', { name: 'Agent work' });
    const reviews = screen.getByRole('link', { name: 'Agent reviews' });
    expect(work.parentElement).toHaveTextContent(/^Agent work$/);
    expect(reviews.parentElement).toHaveTextContent(/^Agent reviews1$/);
    expect(screen.queryByText('PR-0007')).toBeNull();
    expect(screen.queryByLabelText('PR number')).toBeNull();
    await userEvent.click(reviews);
    await screen.findByRole('heading', { level: 1, name: 'Agent reviews' });
    expect(router.state.location.pathname).toBe('/reviews');
    expect(reviews).toHaveAttribute('aria-current', 'page');
    expect(work).not.toHaveAttribute('aria-current');
    expect(screen.getByText('PR-0007')).toBeVisible();
    expect(screen.getByText(/Review worker online/)).toBeVisible();
    expect(screen.queryByText(/Repair worker/)).toBeNull();
    await act(() => router.navigate({
      to: '/reviews',
      search: { repository: 'store', number: 7 },
    }));
    expect(screen.getByLabelText('PR number')).toHaveValue('7');
    expect(screen.getByLabelText('Repository')).toHaveTextContent('example/store');
    expect(screen.getByRole('button', { name: 'Queue review' })).toBeDisabled();
  });
  it('counts outstanding comment deliveries even after a newer manual pass', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    const data = snapshotFixture();
    const review = {
      repository: 'store',
      number: 8,
      status: 'changes_requested' as const,
      automatic: true,
      pr_url: 'https://github.com/example/store/pull/8',
      updated: 20,
    };
    const latest = {
      ...review, id: 'PR-0003', automatic: false, status: 'passed' as const,
    };
    data.pr_reviews = [
      latest,
      { ...review, id: 'PR-0002', comment_status: 'pending' },
      { ...review, id: 'PR-0001', comment_status: 'failed' },
    ];
    client.setQueryData(['snapshot'], data);
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/reviews'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    const reviews = await screen.findByRole('link', { name: 'Agent reviews' });
    expect(reviews.parentElement).toHaveTextContent(/^Agent reviews2$/);
    await act(async () => {
      client.setQueryData(['snapshot'], { ...data, review_failed_deliveries: 4 });
    });
    await waitFor(() =>
      expect(reviews.parentElement).toHaveTextContent(/^Agent reviews5$/),
    );
    expect(screen.getByText(/Review worker online/)).toHaveTextContent(
      '1 active · 4 need attention',
    );
    expect(screen.getByText(/4 total · 3 outside the available history/)).toBeVisible();
    await act(async () => {
      client.setQueryData(['snapshot'], {
        ...data,
        pr_reviews: [
          latest,
          { ...review, id: 'PR-0002', comment_status: 'posted', updated: 50 },
          { ...review, id: 'PR-0001', comment_status: 'skipped', updated: 60 },
        ],
      });
    });
    await waitFor(() =>
      expect(reviews.parentElement).toHaveTextContent(/^Agent reviews$/),
    );
  });
  it('retains the last snapshot while reporting refresh failure and disabling changes', async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    client.setQueryData(['snapshot'], snapshotFixture());
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/projects'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    await screen.findByRole('button', { name: 'Configure Store API' });
    await act(async () => {
      try {
        await client.fetchQuery({
          queryKey: ['snapshot'],
          queryFn: async () => {
            throw new Error('Network unavailable');
          },
          retry: false,
          staleTime: 0,
        });
      } catch {}
    });
    await waitFor(() =>
      expect(
        screen.getByText(/Showing the last received snapshot/),
      ).toBeVisible(),
    );
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
    expect(
      screen.getByRole('switch', { name: 'Monitoring for Store API' }),
    ).toBeDisabled();
    expect(screen.getByText('Dashboard disconnected')).toBeVisible();
  });
  it('keeps the review tab and scan in the URL without losing a draft', async () => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    const data = snapshotFixture();
    data.review_repositories = [{ id: 'store', github: 'example/store' }];
    data.repository_scans = [
      {
        id: 'SC-0002', repository: 'store', status: 'complete', updated: 20,
        base: 'main', finding_count: 0, by_severity: {},
      },
      {
        id: 'SC-0001', repository: 'store', status: 'complete', updated: 10,
        base: 'main', finding_count: 1, by_severity: { high: 1 },
      },
    ];
    client.setQueryData(['snapshot'], data);
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/reviews?tab=security'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    const security = await screen.findByRole('tab', {
      name: /Repository security/,
    });
    expect(security).toHaveAttribute('aria-selected', 'true');
    await user.click(screen.getByRole('tab', { name: 'PR reviews' }));
    await waitFor(() => expect(router.state.location.search).toEqual({}));
    // With no reviews yet, the request form starts open.
    await user.type(screen.getByLabelText('PR number'), '41');
    await user.click(security);
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ tab: 'security' }),
    );
    await user.click(screen.getByLabelText('Scan history'));
    await user.click(await screen.findByRole('option', { name: /SC-0001/ }));
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        tab: 'security',
        repository: 'store',
        scan: 'SC-0001',
      }),
    );
    expect(screen.getByText(/Viewing an earlier scan/)).toBeVisible();
    await user.click(screen.getByRole('tab', { name: 'PR reviews' }));
    expect(screen.getByLabelText('PR number')).toHaveValue('41');
  });
  it('sets up another review in place and focuses the prepared PR number', async () => {
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    const data = snapshotFixture();
    data.review_repositories = [{ id: 'store', github: 'example/store' }];
    data.pr_reviews = [
      {
        id: 'PR-0001', repository: 'store', number: 27, updated: 33,
        status: 'changes_requested',
        pr_url: 'https://github.com/example/store/pull/27',
        reviews: [{
          role: 'bugs', round: 1, verdict: 'changes_requested',
          summary: 'Missing empty-list guard.', findings: ['app.ts:37 · guard'],
        }],
      },
    ];
    client.setQueryData(['snapshot'], data);
    const router = createAppRouter(
      createMemoryHistory({ initialEntries: ['/reviews'] }),
    );
    render(
      <QueryClientProvider client={client}>
        <App router={router} />
      </QueryClientProvider>,
    );
    await user.type(
      await screen.findByRole('searchbox', { name: 'Search findings' }),
      'guard',
    );
    expect(screen.queryByLabelText('PR number')).toBeNull();
    await user.click(screen.getByRole('link', { name: 'Set up another review' }));
    const field = await screen.findByLabelText('PR number');
    await waitFor(() => expect(field).toHaveFocus());
    expect(field).toHaveValue('27');
    expect(screen.getByLabelText('Repository')).toHaveTextContent('example/store');
    expect(router.state.location.search).toEqual({
      repository: 'store',
      number: 27,
    });
    expect(
      screen.getByRole('searchbox', { name: 'Search findings' }),
    ).toHaveValue('guard');
  });
  it('translates saved hash links to their React route without discarding an incident ref', () => {
    window.history.replaceState({}, '', '/?ref=OW-0024#services');
    redirectLegacyHash();
    expect(window.location.pathname).toBe('/projects');
    expect(window.location.search).toBe('?ref=OW-0024');
    expect(window.location.hash).toBe('');
    window.history.replaceState({}, '', '/#incidents');
    redirectLegacyHash();
    expect(window.location.pathname).toBe('/incidents');
    window.history.replaceState({}, '', '/');
  });
});
