import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { snapshotFixture } from '../../test/fixtures';
import { healthFor } from '../../components/monitoring-summary';
import type { Snapshot } from '../../types';
import {
  ProjectsPage,
  IncidentsPage,
  QueriesPage,
  OverviewPage,
  RepairsPage,
} from './pages';

function mount(page: React.ReactNode, data = snapshotFixture()) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  client.setQueryData(['snapshot'], data);
  return {
    ...render(
      <QueryClientProvider client={client}>{page}</QueryClientProvider>,
    ),
    client,
  };
}
afterEach(() => vi.unstubAllGlobals());

describe('React project monitoring workspace', () => {
  it('distinguishes a limited snapshot from an empty query history', () => {
    mount(<QueriesPage />, { ...snapshotFixture(), history_limited: true });
    expect(screen.getByText(/Cloud history is limited/)).toBeVisible();
    expect(screen.queryByText(/No query samples recorded/)).toBeNull();
  });
  it('collapses project rows without changing monitored totals', async () => {
    const user = userEvent.setup();
    mount(<ProjectsPage />);
    await user.click(screen.getByRole('button', { name: 'Collapse all' }));
    expect(
      screen.queryByRole('button', { name: 'Configure Store API' }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /Monitored/ })).toHaveTextContent(
      '2',
    );
    expect(
      screen.getByText('2 monitored services across 1 project'),
    ).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Expand all' }));
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
  });
  it('keeps paused services in Inactive and supports keyboard tab selection', async () => {
    const user = userEvent.setup();
    mount(<ProjectsPage />);
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: 'Configure Store database' }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: /Inactive/ }));
    expect(
      screen.getByRole('button', { name: 'Configure Store database' }),
    ).toBeVisible();
    expect(
      screen.getByRole('button', { name: 'Configure Demo API' }),
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: 'Configure Store API' }),
    ).not.toBeInTheDocument();
    await user.keyboard('{ArrowLeft}');
    expect(screen.getByRole('tab', { name: /Monitored/ })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
  });

  it('composes project-name, provider and health filters and pauses the whole project', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const calls: { path: string; body: unknown; headers: Headers }[] = [];
    document.head.innerHTML =
      '<meta name="opswatch-csrf" content="test-token" />';
    vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        calls.push({
          path,
          body: JSON.parse(String(init.body)),
          headers: new Headers(init.headers),
        });
        const saved = structuredClone(data);
        saved.projects[0].services.forEach((s) => {
          s.enabled = false;
        });
        data.projects = saved.projects;
        return new Response(JSON.stringify({ targets: ['api', 'web', 'db'] }));
      }
      return new Response(JSON.stringify(data));
    });
    mount(<ProjectsPage />, data);
    await user.type(
      screen.getByRole('searchbox', { name: 'Search projects or services' }),
      'Store',
    );
    await user.selectOptions(
      screen.getByRole('combobox', { name: 'Filter by provider' }),
      'Railway',
    );
    await user.selectOptions(
      screen.getByRole('combobox', { name: 'Filter by health' }),
      'attention',
    );
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: 'Configure Store web' }),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole('button', { name: 'Pause all 3 services in Store' }),
    );
    await screen.findByText(/Paused monitoring for 3 services/);
    expect(calls).toHaveLength(1);
    expect(calls[0].path).toBe('/api/projects/store/monitoring');
    expect(calls[0].body).toEqual({ enabled: false });
    expect(calls[0].headers.get('X-OpsWatch-CSRF')).toBe('test-token');
    expect(calls[0].headers.get('X-OpsWatch-Request-ID')).toMatch(
      /^[\da-f-]{36}$/,
    );
  });

  it('preserves service details after pausing and keeps saved evidence readable', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    document.head.innerHTML =
      '<meta name="opswatch-csrf" content="test-token" />';
    vi.stubGlobal('fetch', async (_path: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        data.projects[0].services[0].enabled = false;
        return new Response(JSON.stringify({ targets: ['api'] }));
      }
      return new Response(JSON.stringify(data));
    });
    mount(<ProjectsPage />, data);
    await user.click(
      screen.getByRole('button', { name: 'Configure Store API' }),
    );
    const details = screen.getByRole('complementary', {
      name: 'Service details',
    });
    await user.click(
      within(details).getByRole('switch', { name: 'Monitoring for Store API' }),
    );
    await screen.findByText(/Paused monitoring for 1 service/);
    expect(
      within(details).getByRole('heading', { name: 'Store API' }),
    ).toBeVisible();
    expect(within(details).getByRole('switch')).toHaveAttribute(
      'aria-checked',
      'false',
    );
    await user.click(
      within(details).getByRole('button', { name: 'View recorded evidence' }),
    );
    const dialog = screen.getByRole('dialog', { name: 'Store API' });
    await user.click(within(dialog).getByText(/Show evidence/));
    expect(within(dialog).getByText(/"latency_ms": 890/)).toBeVisible();
  });

  it('pages projects while search still finds services on a later page', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.projects = Array.from({ length: 12 }, (_, index) => ({
      id: `p${index}`,
      name: `Project ${String(index).padStart(2, '0')}`,
      enabled_count: 1,
      services: [
        { ...data.services[1], id: `s${index}`, name: `Service ${index}` },
      ],
    }));
    mount(<ProjectsPage />, data);
    expect(
      screen.queryByRole('button', { name: 'Configure Service 10' }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Next project page' }));
    expect(
      screen.getByRole('button', { name: 'Configure Service 10' }),
    ).toBeVisible();
    await user.type(screen.getByRole('searchbox'), 'Project 11');
    expect(
      screen.getByRole('button', { name: 'Configure Service 11' }),
    ).toBeVisible();
    expect(
      screen.getByText(/1 monitored service across 1 project/),
    ).toBeVisible();
  });
});

describe('incident evidence and recorded queries', () => {
  it('groups collection errors only when the provider account is shared', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.services[1] = { ...data.services[0], id: 'web', name: 'Store web' };
    data.services.push({
      ...data.services[0],
      id: 'separate',
      name: 'Separate account',
      account: 'team-account',
    });
    data.incidents = [
      {
        ...data.incidents[0],
        kind: 'monitoring',
        evidence: { error: 'Provider token expired' },
        repair: { available: false, reason: 'Review provider credentials.' },
      },
      {
        ...data.incidents[0],
        ref: 'OW-0002',
        target: 'web',
        kind: 'monitoring',
        evidence: { error: 'Provider token expired' },
      },
      {
        ...data.incidents[0],
        ref: 'OW-0003',
        target: 'separate',
        kind: 'monitoring',
        evidence: { error: 'Provider token expired' },
      },
    ];
    mount(<IncidentsPage />, data);
    expect(screen.getByText(/3 matching incidents · 2 issues/)).toBeVisible();
    await user.click(
      screen.getByRole('button', {
        name: 'View Railway collection incident OW-0001',
      }),
    );
    const detail = screen.getByRole('complementary', {
      name: 'Selected incident',
    });
    expect(
      within(detail).getByRole('heading', { name: 'Affected services' }),
    ).toBeVisible();
    expect(
      within(detail).getByRole('button', { name: 'Store web OW-0002' }),
    ).toBeVisible();
    expect(
      within(detail).queryByRole('button', { name: /Separate account/ }),
    ).not.toBeInTheDocument();
    expect(
      within(detail).getByText(
        /does not establish that the application is down/,
      ),
    ).toBeVisible();
    expect(
      within(detail).queryByRole('button', { name: 'Start fix' }),
    ).not.toBeInTheDocument();
  });

  it('labels resolved application events as quiet and retains the failure and recovery evidence', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.incidents[0] = {
      ...data.incidents[0],
      status: 'resolved',
      kind: 'application error',
      evidence: {
        message: 'Connection pool exhausted',
        recovery: { quiet_seconds: 600 },
      },
    };
    mount(<IncidentsPage />, data);
    await user.click(screen.getByRole('radio', { name: 'History' }));
    await user.selectOptions(
      screen.getByRole('combobox', { name: 'Filter incident status' }),
      'resolved',
    );
    const detail = screen.getByRole('complementary', {
      name: 'Selected incident',
    });
    expect(within(detail).getByText('Quiet')).toBeVisible();
    expect(
      within(detail).getByText(
        /Production recovery and a code fix have not been verified/,
      ),
    ).toBeVisible();
    expect(within(detail).getByText('Connection pool exhausted')).toBeVisible();
    await user.click(within(detail).getByText('Recovery observation'));
    expect(within(detail).getByText(/"quiet_seconds": 600/)).toBeVisible();
    expect(
      within(detail).queryByRole('button', { name: 'Start fix' }),
    ).not.toBeInTheDocument();
  });
  it('uses the latest repair attempt when filtering active incidents', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.repairs = [
      {
        id: 'new-attempt',
        incident: 'OW-0001',
        status: 'queued',
        updated: 1_793_000_100,
      },
      {
        id: 'old-attempt',
        incident: 'OW-0001',
        status: 'blocked',
        updated: 1_793_000_000,
      },
    ];
    mount(<IncidentsPage />, data);
    await user.click(screen.getByRole('radio', { name: /Agent active/ }));
    expect(
      screen.getByRole('button', { name: 'View Store API incident OW-0001' }),
    ).toBeVisible();
    expect(
      screen.getByRole('complementary', { name: 'Selected incident' }),
    ).toHaveTextContent('new-attempt');
  });

  it('renders evidence as text, removes unsafe links, and blocks a new repair on stale data', async () => {
    const data = snapshotFixture();
    data.monitor.status = 'stale';
    mount(<IncidentsPage />, data);
    expect(screen.getByText('<script>unsafe</script>')).toBeVisible();
    expect(
      screen.queryByRole('link', { name: /Unsafe link/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Start fix' }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/Fresh monitor readings are required/),
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: 'Copy command' }),
    ).not.toBeInTheDocument();
    expect(document.querySelector('script')).toBeNull();
  });

  it('starts an eligible repair once and displays the returned durable progress', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const posts: string[] = [];
    document.head.innerHTML =
      '<meta name="opswatch-csrf" content="test-token" />';
    vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        posts.push(path);
        return new Response(
          JSON.stringify({
            id: 'repair-1',
            incident: 'OW-0001',
            status: 'queued',
            updated: 1_793_000_001,
          }),
        );
      }
      return new Response(JSON.stringify(data));
    });
    mount(<IncidentsPage />, data);
    await user.click(screen.getByRole('button', { name: 'Start fix' }));
    await waitFor(() => expect(screen.getByText(/repair-1/)).toBeVisible());
    expect(
      screen.queryByRole('button', { name: 'Start fix' }),
    ).not.toBeInTheDocument();
    expect(posts).toEqual(['/api/incidents/OW-0001/fix']);
    expect(screen.getByRole('list', { name: 'Repair progress' })).toBeVisible();
  });

  it('displays interval query measurements without executing SQL', async () => {
    const user = userEvent.setup();
    const data: Snapshot = snapshotFixture();
    data.queries = [
      {
        name: 'Orders',
        kind: 'query performance',
        title: 'Orders',
        checked: 1_793_000_000,
        healthy: false,
        evidence: {
          interval_mean_ms: 2820.25,
          interval_calls: 7,
          query: 'select * from orders where state = $1',
        },
      },
    ];
    mount(<QueriesPage />, data);
    expect(screen.getByText('2,820.25 ms')).toBeVisible();
    await user.click(screen.getByText(/View SQL/));
    expect(
      screen.getByText('select * from orders where state = $1'),
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: /execute|run SQL/i }),
    ).not.toBeInTheDocument();
  });

  it('shows recorded overview samples and exposes their service evidence', async () => {
    const user = userEvent.setup();
    mount(<OverviewPage />);
    expect(
      screen.getByRole('progressbar', {
        name: 'Store API response in milliseconds',
      }),
    ).toHaveAttribute('value', '890');
    expect(
      screen.getByText(/Each bar shows one recorded sample/),
    ).toBeVisible();
    await user.click(
      screen.getByRole('button', { name: 'View Store API evidence' }),
    );
    expect(screen.getByRole('dialog', { name: 'Store API' })).toBeVisible();
    expect(
      screen.getByRole('link', { name: /OW-0001 Slow API response/ }),
    ).toHaveAttribute('href', '/incidents?ref=OW-0001');
  });

  it('keeps draft PR review work and older incident links accessible', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.repairs = [
      {
        id: 'review-1',
        incident: 'OW-0009',
        status: 'pr_open',
        updated: 1_793_000_000,
        service: 'Store API',
        title: 'Repair older connection failure',
        summary: 'Draft PR opened after checks passed.',
        pr_url: 'https://github.com/example/store/pull/9',
      },
    ];
    mount(<RepairsPage />, data);
    await user.selectOptions(
      screen.getByRole('combobox', { name: 'Filter agent work' }),
      'review',
    );
    expect(
      screen.getByRole('link', { name: 'Review PR' }),
    ).toHaveAttribute('href', 'https://github.com/example/store/pull/9');
    expect(
      screen.getByRole('link', { name: 'Inspect incident' }),
    ).toHaveAttribute('href', '/incidents?ref=OW-0009');
    await user.selectOptions(
      screen.getByRole('combobox', { name: 'Filter agent work' }),
      'active',
    );
    expect(
      screen.queryByRole('link', { name: 'Review PR' }),
    ).not.toBeInTheDocument();
  });

  it('shows why validation blocked a fix while preserving the agent summary', () => {
    const data = snapshotFixture();
    data.repairs = [{
      id: 'RF-0009', incident: 'OW-0001', status: 'blocked',
      updated: 1_793_000_000, summary: 'Fixed relative logo URLs.',
      blocked_phase: 'validating', failed_check: 'bun run test --run',
      error: '52 tests failed across eight files.',
    }];
    mount(<RepairsPage />, data);
    expect(screen.getByText('Fixed relative logo URLs.')).toBeVisible();
    expect(screen.getByText('Validation failed')).toBeVisible();
    expect(screen.getByText('bun run test --run')).toBeVisible();
    expect(screen.getByText('Stopped during validation.')).toBeVisible();
    expect(screen.getByText('52 tests failed across eight files.').compareDocumentPosition(
      screen.getByText('Fixed relative logo URLs.'),
    ) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText('52 tests failed across eight files.')).toBeVisible();
    const progress = screen.getByRole('list', { name: 'Repair progress' });
    expect(within(progress).getByText('Validate').closest('li')).toHaveAttribute('aria-current', 'step');
    expect(screen.queryByRole('link', { name: 'Review PR' })).not.toBeInTheDocument();
  });

  it('shows merged repairs as finished and removes them from the review queue', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.repairs = [{
      id: 'RF-0009', incident: 'OW-0001', status: 'merged', updated: 1_793_000_000,
      pr_url: 'https://github.com/example/store/pull/214',
    }];
    mount(<RepairsPage />, data);
    expect(screen.getByText('PR merged')).toBeVisible();
    await user.selectOptions(screen.getByLabelText('Filter agent work'), 'completed');
    expect(screen.getByText('RF-0009')).toBeVisible();
    await user.selectOptions(screen.getByLabelText('Filter agent work'), 'review');
    expect(screen.queryByText('RF-0009')).not.toBeInTheDocument();
  });

  it('shows covered attempts as linked PRs instead of blocked work', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.repairs = [{
      id: 'RF-0006', incident: 'OW-0001', status: 'superseded', updated: 1_793_000_000,
      superseded_by: 'RF-0009', summary: 'Original attempt stopped at validation.',
      error: 'Previous test failure', pr_url: 'https://github.com/example/store/pull/214',
    }];
    mount(<RepairsPage />, data);
    expect(screen.getByText('Covered by PR')).toBeVisible();
    expect(screen.getByText(/Covered by RF-0009/)).toBeVisible();
    expect(screen.getByRole('link', { name: 'Review PR' })).toHaveAttribute('href', data.repairs[0].pr_url);
    await user.selectOptions(screen.getByLabelText('Filter agent work'), 'blocked');
    expect(screen.queryByText('RF-0006')).not.toBeInTheDocument();
  });

  it('links a covered incident to the PR without offering another repair', () => {
    const data = snapshotFixture();
    data.repairs = [{
      id: 'RF-0006', incident: 'OW-0001', status: 'superseded', updated: 1_793_000_000,
      superseded_by: 'RF-0009', summary: 'Original validation failed.',
      pr_url: 'https://github.com/example/store/pull/214',
    }];
    mount(<IncidentsPage />, data);
    const detail = screen.getByRole('complementary', { name: 'Selected incident' });
    expect(within(detail).getByText(/Covered by RF-0009/)).toBeVisible();
    expect(within(detail).getByRole('link', { name: 'Review PR' })).toHaveAttribute('href', data.repairs[0].pr_url);
    expect(within(detail).queryByRole('button', { name: /Start fix|Retry fix/ })).not.toBeInTheDocument();
  });
});

describe('repair lifecycle', () => {
  const job = {
    id: 'RF-0012', incident: 'OW-0001', status: 'interrupted', updated: 20,
    interrupted_phase: 'coding',
  };
  const url = 'https://github.com/example/store/pull/27';

  it('shows the validation failure above unverified notes in the incident', () => {
    const data = snapshotFixture();
    data.repairs = [{
      ...job, status: 'blocked', blocked_phase: 'validating', failed_check: 'npm test',
      error: 'Integration tests failed', summary: 'Fixed it',
    }];
    mount(<IncidentsPage />, data);
    const detail = within(screen.getByRole('complementary', { name: 'Selected incident' }));
    expect(detail.getByText('npm test')).toBeVisible();
    expect(detail.getByText('Integration tests failed').compareDocumentPosition(
      detail.getByText('Fixed it'),
    ) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(detail.getByRole('button', { name: 'Retry fix' })).toBeEnabled();
  });

  it.each([
    { ...job, status: 'closed', pr_url: url },
    job,
  ])('limits $status retries to explicit local review', (repair) => {
    const data = snapshotFixture();
    data.repairs = [repair];
    mount(<IncidentsPage />, data);
    expect(screen.getByText('opswatch retry-repair RF-0012 --reviewed')).toBeVisible();
    expect(screen.queryByRole('button', { name: /Start fix|Retry fix/ })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Review PR' })).toBeNull();
    expect(healthFor(data, false).review).toBe(0);
  });

  it.each([
    { ...job, interrupted_phase: 'publishing' },
    { ...job, legacy_destination: true },
    { ...job, status: 'closed', pr_url: 'https://github.com.evil.invalid/example/app/pull/9' },
    { ...job, status: 'pr_open', pr_url: 'https://user@github.com/example/app/pull/9' },
    { ...job, status: 'blocked', prior_pr: 'RF-0001', retry_of: 'RF-0001' },
    { ...job, status: 'cancel_requested' },
  ])('does not suggest unsafe actions for $status', (repair) => {
    const data = snapshotFixture();
    data.repairs = [repair];
    mount(<IncidentsPage />, data);
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
    expect(screen.queryByRole('button', { name: /Start fix|Retry fix/ })).toBeNull();
    expect(screen.queryByRole('link', { name: /Review PR|View PR/ })).toBeNull();
  });

  it.each([
    ['blocked', false], ['blocked', true], ['cancelled', false], ['cancelled', true],
  ] as const)('keeps a safe legacy %s retry available with newer failure %s', (status, newer) => {
    const data = snapshotFixture();
    // The server sends no review flags for ordinary unpublished attempts,
    // including those saved before repository destinations were recorded.
    data.repairs = [{ id: job.id, incident: job.incident, updated: 20, status }];
    if (newer) data.repairs.push({
      id: 'RF-0013', incident: job.incident, updated: 21, status: 'blocked', blocked_phase: 'validating',
    });
    mount(<IncidentsPage />, data);
    expect(screen.getByRole('button', { name: 'Retry fix' })).toBeEnabled();
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
  });

  it.each(['blocked', 'cancelled'])('offers only local review after a %s reviewed retry', (status) => {
    const data = snapshotFixture();
    data.repairs = [
      { ...job, retried_by: 'RF-0013', reviewable: false },
      { id: 'RF-0013', incident: job.incident, retry_of: job.id, status, reviewable: true, updated: 21 },
    ];
    mount(<IncidentsPage />, data);
    expect(screen.getByText('opswatch retry-repair RF-0013 --reviewed')).toBeVisible();
    expect(screen.queryByText('opswatch retry-repair RF-0012 --reviewed')).toBeNull();
    expect(screen.queryByRole('button', { name: /Start fix|Retry fix/ })).toBeNull();
  });

  it.each([
    { ...job, status: 'cancelled', retry_of: 'RF-0003', reviewable: false },
    { ...job, status: 'blocked', blocked_phase: 'publishing', reviewable: false },
    { ...job, status: 'interrupted', reviewable: false },
  ])('keeps unverified $status publication out of both retry paths', (attempt) => {
    const data = snapshotFixture();
    data.repairs = [attempt];
    mount(<IncidentsPage />, data);
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
    expect(screen.queryByRole('button', { name: /Start fix|Retry fix/ })).toBeNull();
    expect(screen.getByText(/Inspect the branch and GitHub PRs/)).toBeVisible();
  });

  it('counts cancellation as active and a retried interruption only as history', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.repairs = [
      { ...job, retried_by: 'RF-0013' },
      { ...job, id: 'RF-0013', retry_of: job.id, updated: 10, status: 'cancel_requested' },
    ];
    expect(healthFor(data, false)).toMatchObject({ active: 1, blocked: 0, review: 0 });
    mount(<RepairsPage />, data);
    const filter = screen.getByLabelText('Filter agent work');
    await user.selectOptions(filter, 'active');
    expect(screen.getByText('Stopping fix')).toBeVisible();
    await user.selectOptions(filter, 'blocked');
    expect(screen.getByText('No matching agent work')).toBeVisible();
    await user.selectOptions(filter, 'completed');
    expect(screen.getByText('Retried as RF-0013.')).toBeVisible();
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
  });

  it('keeps a resolved closed PR in history without retry instructions', async () => {
    const data = snapshotFixture();
    data.incidents[0].status = 'resolved';
    data.repairs = [{ ...job, status: 'closed', pr_url: url }];
    mount(<RepairsPage />, data);
    await userEvent.selectOptions(screen.getByLabelText('Filter agent work'), 'completed');
    expect(screen.getByText('PR closed')).toBeVisible();
    expect(screen.getByRole('link', { name: 'View PR' })).toHaveAttribute('href', url);
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
  });
});
