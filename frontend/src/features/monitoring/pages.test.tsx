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
  ReviewsPage,
} from './pages';
import { ReviewFindings } from './review-findings';
import { choose } from '../../test/select';
import { TooltipProvider } from '@/components/ui/tooltip';

function mount(page: React.ReactNode, data: Snapshot = snapshotFixture()) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  client.setQueryData(['snapshot'], data);
  return {
    ...render(
      <QueryClientProvider client={client}>
        <TooltipProvider>{page}</TooltipProvider>
      </QueryClientProvider>,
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
  it('keeps paused services in Paused and supports keyboard tab selection', async () => {
    const user = userEvent.setup();
    mount(<ProjectsPage />);
    expect(
      screen.getByRole('button', { name: 'Configure Store API' }),
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: 'Configure Store database' }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: /Paused/ }));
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
    await choose(screen.getByRole('combobox', { name: 'Filter by provider' }), 'Railway', user);
    await choose(screen.getByRole('combobox', { name: 'Filter by health' }), 'Needs attention', user);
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
    await choose(screen.getByRole('combobox', { name: 'Filter incident status' }), 'Recovered or quiet', user);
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

  it('keeps the last latency visible without calling a missing query recovered', async () => {
    const data = snapshotFixture();
    data.queries = [{
      name: 'Orders',
      kind: 'query performance',
      title: 'No recent sample',
      checked: 1_793_000_000,
      healthy: null,
      stale: true,
      evidence: {
        interval_mean_ms: 350,
        sample_status: 'no_recent_sample',
        sample_reason: 'outside_sample',
        quiet: true,
      },
    }];
    mount(<QueriesPage />, data);
    await userEvent.click(screen.getByRole('button', { name: 'Stale 1' }));
    expect(screen.getByText(/No recent sample.*outside the latest/)).toBeVisible();
    expect(screen.getByText('Quiet')).toBeVisible();
    expect(screen.getByText('350 ms')).toBeVisible();
    expect(screen.queryByText('Healthy')).toBeNull();
  });

  it('distinguishes a quiet query from a measured recovery in incident history', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.incidents[0] = {
      ...data.incidents[0],
      status: 'resolved',
      kind: 'query performance',
      evidence: {
        interval_mean_ms: 750,
        recovery: { quiet_seconds: 900, sample_status: 'no_recent_sample' },
      },
    };
    mount(<IncidentsPage />, data);
    await user.click(screen.getByRole('radio', { name: 'History' }));
    await choose(screen.getByRole('combobox', { name: 'Filter incident status' }), 'Recovered or quiet', user);
    const detail = screen.getByRole('complementary', { name: 'Selected incident' });
    expect(within(detail).getByText('Quiet')).toBeVisible();
    expect(within(detail).getByText(/No recent sample.*speed is unverified/)).toBeVisible();
    expect(within(detail).queryByText(/Recovery was confirmed/)).toBeNull();
  });

  it('tracks stale SQL across reloads and links only the exact database and query', async () => {
    const data = snapshotFixture();
    const user = userEvent.setup();
    const query = {
      target: 'db',
      key: 'query:1',
      kind: 'query performance',
      name: 'Orders',
      checked: data.generated_at,
      healthy: false,
      title: 'Slow orders',
      evidence: {
        query: 'SELECT id FROM orders',
        interval_mean_ms: 20,
        interval_calls: 5,
      },
    };
    data.queries = [
      {
        ...query,
        stale: true,
        history: [
          [900, 4],
          [1800, 20],
        ],
      },
      { ...query, target: 'other', name: 'Other' },
      {
        ...query,
        key: 'query:2',
        evidence: { query: 'SELECT id FROM products' },
      },
    ];
    data.incidents = [
      { ...data.incidents[0], target: 'db', key: query.key, kind: query.kind },
    ];
    const view = mount(<QueriesPage />, data);
    for (const button of screen.getAllByText('View SQL')) {
      await user.click(button);
      expect(screen.queryByText(/Linked incidents/)).toBeNull();
    }
    await user.click(screen.getByRole('button', { name: 'Stale 1' }));
    await user.click(screen.getByRole('button', { name: /Track Orders/ }));
    view.unmount();
    mount(<QueriesPage />, data);
    await user.click(screen.getByRole('button', { name: 'Tracked 1' }));
    await user.click(screen.getByText('View SQL'));
    const sql = screen.getByRole('textbox', { name: 'SQL text' });
    expect(sql).toHaveValue(query.evidence.query);
    expect(sql).toHaveAttribute('readonly');
    expect(
      screen.getByText('View incident report →').closest('a'),
    ).toHaveAttribute('href', '/incidents?ref=OW-0001');
    expect(screen.getByText(/Peak 20 ms/)).toBeVisible();
    await user.type(screen.getByRole('searchbox'), 'products');
    expect(screen.getByText('No matching queries')).toBeVisible();
    localStorage.removeItem('opswatch-tracked-queries');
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
    ).toHaveAttribute('aria-valuetext', expect.stringMatching(/^890 /));
    expect(
      screen.getByText(/Each bar shows one recorded sample/),
    ).toBeVisible();
    await user.click(
      screen.getByRole('button', { name: 'View Store API evidence' }),
    );
    expect(screen.getByRole('dialog', { name: 'Store API' })).toBeVisible();
    await user.keyboard('{Escape}');
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: 'View Store API evidence' }),
      ).toHaveFocus(),
    );
    await user.click(
      screen.getByRole('button', { name: 'View Store API evidence' }),
    );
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
    await choose(screen.getByRole('combobox', { name: 'Filter agent work' }), 'Pull requests to review', user);
    expect(
      screen.getByRole('link', { name: 'Review PR' }),
    ).toHaveAttribute('href', 'https://github.com/example/store/pull/9');
    expect(
      screen.getByRole('link', { name: 'Inspect incident' }),
    ).toHaveAttribute('href', '/incidents?ref=OW-0009');
    await choose(screen.getByRole('combobox', { name: 'Filter agent work' }), 'Active', user);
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
    await choose(screen.getByLabelText('Filter agent work'), 'Finished attempts', user);
    expect(screen.getByText('RF-0009')).toBeVisible();
    await choose(screen.getByLabelText('Filter agent work'), 'Pull requests to review', user);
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
    await choose(screen.getByLabelText('Filter agent work'), 'Blocked or interrupted', user);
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
    await choose(filter, 'Active', user);
    expect(screen.getByText('Stopping fix')).toBeVisible();
    await choose(filter, 'Blocked or interrupted', user);
    expect(screen.getByText('No matching agent work')).toBeVisible();
    await choose(filter, 'Finished attempts', user);
    expect(screen.getByText('Retried as RF-0013.')).toBeVisible();
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
  });

  it('keeps a resolved closed PR in history without retry instructions', async () => {
    const data = snapshotFixture();
    data.incidents[0].status = 'resolved';
    data.repairs = [{ ...job, status: 'closed', pr_url: url }];
    mount(<RepairsPage />, data);
    await choose(screen.getByLabelText('Filter agent work'), 'Finished attempts');
    expect(screen.getByText('PR closed')).toBeVisible();
    expect(screen.getByRole('link', { name: 'View PR' })).toHaveAttribute('href', url);
    expect(screen.queryByText(/opswatch retry-repair/)).toBeNull();
  });
});

describe('Local code reviews', () => {
  const repair = {
    id: 'RF-0023',
    status: 'pr_open',
    updated: 32,
    incident: 'OW-0001',
    pr_url: 'https://github.com/example/store/pull/27',
  };
  const repositories = [{ id: 'store', github: 'example/store' }];
  const request = {
    id: 'PR-0001',
    repository: 'store',
    number: 27,
    pr_url: repair.pr_url,
    status: 'queued' as const,
    updated: 33,
  };
  const finding = {
    role: 'bugs' as const,
    round: 1,
    verdict: 'changes_requested' as const,
    summary: 'Missing empty-list guard.',
    findings: ['app.ts:37 · handle <empty>'],
  };
  const reviewProgress = {
    batches: 4,
    completed: 1,
    files: 18,
    omitted_files: 0,
    masked_lines: 0,
  };

  it('prefills only a scoped GitHub link and never submits on paste', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.review_repositories = repositories;
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    mount(<ReviewsPage />, data);
    const input = screen.getByLabelText('PR number');
    const queue = screen.getByRole('button', { name: 'Queue review' });
    await user.click(input);
    await user.paste('https://github.com/Example/Store/pull/27/files#diff-123');
    expect(screen.getByLabelText('Repository')).toHaveTextContent('example/store');
    expect(input).toHaveValue('27');
    expect(queue).toBeEnabled();
    await user.paste('https://github.com/other/store/pull/2');
    expect(input).toHaveValue('');
    expect(queue).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent(/outside the current review scope/);
    await user.paste('https://github.com.invalid/example/store/pull/2');
    expect(queue).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent(/Paste a GitHub/);
    await user.paste('28');
    expect(queue).toBeEnabled();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });

  it('shows local warnings and defensive coverage without clearing a partial review', async () => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.pr_reviews = [{
      ...request,
      status: 'partial',
      review_progress: { ...reviewProgress, completed: 4, masked_lines: 3, flagged_files: 1 },
      reviews: [{
        role: 'quality', round: 1, verdict: 'pass', findings: [],
        summary: 'Checked visible fields.',
        security: { access: 'reviewed', privacy: 'reviewed', delivery: 'unaffected' },
      }],
    }];
    mount(<ReviewsPage />, data);
    await choose(screen.getByLabelText('Finding category'), 'Security');
    const row = within(screen.getByRole('article'));
    expect(row.getByText('Partial review')).toBeVisible();
    expect(row.getByText(/Possible credential material in 1 changed file/)).toBeVisible();
    const checks = row.getByRole('group', { name: 'Security review of visible changes' });
    expect(checks).toHaveTextContent('Data handling · Reviewed');
    expect(checks).not.toHaveTextContent('Build and dependencies');
    expect(row.getByRole('link', { name: 'Set up another review' })).toHaveAttribute(
      'href', '/reviews?repository=store&number=27',
    );
  });

  it('copies only visible findings for the current, verified PR without starting work', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const head = 'a'.repeat(40);
    const current = {
      ...request,
      id: 'PR-0002',
      head_sha: head,
      status: 'changes_requested' as const,
      coverage_limited: true,
      reviews: [{
        ...finding,
        findings: ['[Low][Testing] a.ts:2 — Cover retry.', '[High][Security] b.ts:3 — Preserve masking.'],
      }],
    };
    data.review_repositories = repositories;
    data.pr_reviews = [current, { ...current, id: 'PR-0001', superseded: true }];
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    mount(<ReviewsPage />, data);
    expect(screen.getByRole('button', { name: 'Copy fix brief (2)' })).toBeVisible();
    await choose(screen.getByLabelText('Finding severity'), 'High', user);
    const copy = screen.getByRole('button', { name: 'Copy fix brief (1)' });
    await user.click(copy);
    expect(await screen.findByText('Fix brief copied')).toBeVisible();
    const brief = await navigator.clipboard.readText();
    expect(brief).toContain(head);
    expect(brief).toContain(request.pr_url);
    expect(brief).toContain('Partial review');
    expect(brief).toContain('Preserve masking.');
    expect(brief).not.toContain('Cover retry.');
    expect(fetch).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Clear finding filters' }));
    expect(screen.queryByText('Fix brief copied')).toBeNull();
  });

  it('updates paired batch progress without counting a large PR as multiple reviews', async () => {
    const data = snapshotFixture();
    const job = { ...request, status: 'reviewing' as const, review_progress: reviewProgress };
    data.pr_reviews = [job];
    const { client } = mount(<ReviewsPage />, data);
    await userEvent.click(
      screen.getByRole('button', { name: 'Review a pull request' }),
    );
    expect(screen.getByText(/Manual reviews stay local/)).toHaveTextContent(
      /Both agents check each batch.*one review slot/,
    );
    const row = within(screen.getByRole('article'));
    const bar = row.getByRole('progressbar', { name: /Review batches/ });
    expect(bar).toHaveAttribute('aria-valuenow', '25');
    expect(bar).toHaveAttribute('aria-valuetext', '1 of 4 batches reviewed by both agents');
    expect(row.getByText('18 changed files')).toBeVisible();
    expect(row.getByText('8 planned reviewer calls')).toBeVisible();
    expect(row.queryByText(/0 of 2 reviews/)).toBeNull();
    client.setQueryData(['snapshot'], {
      ...data,
      pr_reviews: [{ ...job, status: 'passed', review_progress: { ...reviewProgress, completed: 4 } }],
    });
    expect(await row.findByText('4 of 4 batches reviewed by both agents')).toBeVisible();
    expect(row.queryByRole('progressbar')).toBeNull();
    expect(row.getByText('Reviews passed')).toBeVisible();
    expect(row.queryByText(/hidden changes/)).toBeNull();
  });

  it('shows which content was filtered even after all batches completed', async () => {
    const data = snapshotFixture();
    data.pr_reviews = [{
      ...request,
      status: 'passed',
      review_progress: { ...reviewProgress, completed: 4, omitted_files: 1, masked_lines: 3 },
    }];
    mount(<ReviewsPage />, data);
    await choose(screen.getByLabelText('Filter agent reviews'), 'Needs attention');
    const row = within(screen.getByRole('article'));
    expect(row.getByText('Partial review')).toBeVisible();
    expect(row.getByText(/1 file omitted and 3 lines masked/)).toHaveTextContent(
      'Check the hidden changes manually.',
    );
    expect(row.queryByText(/passed/i)).toBeNull();
  });

  it('distinguishes omitted lockfiles and offers the exact local scan without starting a job', async () => {
    const user = userEvent.setup();
    const head = 'e'.repeat(40);
    const data = snapshotFixture();
    data.pr_reviews = [{
      ...request,
      head_sha: head,
      status: 'partial',
      coverage_limited: true,
      review_progress: {
        ...reviewProgress, completed: 4, omitted_files: 3, generated_files: 2, lock_files: 1, corrections: 1,
      },
    }];
    mount(<ReviewsPage />, data);
    const row = within(screen.getByRole('article'));
    expect(row.getByText(/2 generated assets omitted and 1 lockfile omitted/)).toHaveTextContent(
      'Scan the reviewed commit locally',
    );
    expect(row.getByText(/correct a line citation/)).toBeVisible();
    expect(row.queryByText(/3 files omitted/)).toBeNull();
    await user.click(row.getByRole('button', { name: 'Copy scan command' }));
    expect(await navigator.clipboard.readText()).toBe(`opswatch scan-repo . --commit ${head}`);
  });

  it.each([undefined, 'main', 'a'.repeat(40) + ' extra', 'a'.repeat(39)])(
    'never offers a command for an unverified commit value %s',
    (head) => {
      const data = snapshotFixture();
      data.pr_reviews = [{
        ...request,
        head_sha: head,
        status: 'partial',
        coverage_limited: true,
        review_progress: { ...reviewProgress, completed: 4, omitted_files: 1, lock_files: 1 },
      }];
      mount(<ReviewsPage />, data);
      expect(screen.getByText(/1 lockfile omitted/)).toBeVisible();
      expect(screen.queryByRole('button', { name: 'Copy scan command' })).toBeNull();
    },
  );

  it('separates binary changes from files excluded by local filtering', () => {
    const data = snapshotFixture();
    data.pr_reviews = [{
      ...request,
      status: 'partial',
      coverage_limited: true,
      review_progress: {
        ...reviewProgress, completed: 4, omitted_files: 3, binary_files: 2, filtered_files: 1,
      },
    }];
    mount(<ReviewsPage />, data);
    const row = within(screen.getByRole('article'));
    expect(row.getByText(/2 binary files omitted and 1 file filtered locally/)).toBeVisible();
    expect(row.queryByText(/3 files omitted/)).toBeNull();
  });

  it('retains the last completed batch and filtered line count after a blocked review', () => {
    const data = snapshotFixture();
    data.pr_reviews = [{
      ...request,
      status: 'blocked',
      error: 'A reviewer timed out.',
      review_progress: { ...reviewProgress, files: 1, masked_lines: 1 },
    }];
    mount(<ReviewsPage />, data);
    const row = within(screen.getByRole('article'));
    expect(row.getByText('Review blocked')).toBeVisible();
    expect(row.getByText('A reviewer timed out.')).toBeVisible();
    expect(row.getByText('1 of 4 batches reviewed by both agents')).toBeVisible();
    expect(row.getByText('1 changed file')).toBeVisible();
    expect(row.getByText(/1 line masked/)).toBeVisible();
    expect(row.queryByRole('progressbar')).toBeNull();
  });

  it('surfaces one actionable row per open PR with its latest findings and incident link', async () => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.repairs = [
      { ...repair, pr_url: 'https://github.com/Example/Store/pull/27/' },
    ];
    data.pr_reviews = [
      {
        ...request,
        status: 'changes_requested',
        reviews: [
          finding,
          {
            ...finding,
            role: 'quality',
            summary: 'A regression test is missing.',
            findings: ['test.ts:16 · exercise an empty list'],
          },
        ],
      },
      {
        ...request,
        id: 'PR-0000',
        status: 'blocked',
        updated: 10,
        pr_url: repair.pr_url + '/',
        error: 'Previous review timed out.',
      },
    ];
    expect(healthFor(data, false)).toMatchObject({ review: 1, blocked: 0 });
    mount(<ReviewsPage />, data);
    const filter = screen.getByLabelText('Filter agent reviews');
    await choose(filter, 'Needs attention');
    expect(screen.getAllByRole('article')).toHaveLength(1);
    expect(screen.getByText('app.ts:37 · handle <empty>')).toBeVisible();
    expect(
      screen.getByText('test.ts:16 · exercise an empty list'),
    ).toBeVisible();
    expect(
      screen.getByRole('link', { name: /Inspect incident/ }),
    ).toHaveAttribute('href', '/incidents?ref=OW-0001');
    expect(screen.getByRole('link', { name: 'View PR' })).toBeVisible();
    await choose(filter, 'All reviews');
    expect(screen.getAllByRole('article')).toHaveLength(2);
    expect(screen.getByText('Previous review timed out.')).toBeVisible();
  });

  it('separates stopped reviews, completed partial reviews and omitted lockfiles', async () => {
    const data = snapshotFixture();
    const entries = ['passed', 'changes_requested', 'partial', 'blocked', 'interrupted', 'reviewing'] as const;
    data.pr_reviews = entries.map((status, index) => ({
      ...request,
      id: `PR-000${index + 1}`,
      number: index + 1,
      pr_url: `https://github.com/owner/cart/pull/${index + 1}`,
      status,
      review_progress: index === 1 || index === 3
        ? { batches: 1, completed: 1, files: 4, omitted_files: 1, masked_lines: 0, lock_files: 1 }
        : null,
    }));
    mount(<ReviewsPage />, data);
    const filter = screen.getByLabelText('Filter agent reviews');
    const ids = () => screen.getAllByText(/^PR-000\d$/).map(node => node.textContent).sort();
    await choose(filter, 'Limited coverage');
    expect(ids()).toEqual(['PR-0002', 'PR-0003']);
    await choose(filter, 'Lockfiles omitted');
    expect(ids()).toEqual(['PR-0002', 'PR-0004']);
    await choose(filter, 'Stopped');
    expect(ids()).toEqual(['PR-0004', 'PR-0005']);
    await choose(filter, 'All reviews');
    expect(ids()).toHaveLength(entries.length);
  });

  it.each([
    ['partial', true],
    ['partial', undefined],
    ['passed', true],
  ] as const)(
    'requires manual inspection for %s reviews with coverage_limited=%s',
    async (status, coverageLimited) => {
      const data = snapshotFixture();
      const clear = {
        round: 1,
        verdict: 'pass' as const,
        summary: 'No issues found in the supplied diff.',
        findings: [],
      };
      data.review_repositories = repositories;
      data.pr_reviews = [
        {
          ...request,
          automatic: true,
          status,
          coverage_limited: coverageLimited,
          comment_status: 'posted',
          comment_url: request.pr_url + '#pullrequestreview-45',
          reviews: [
            { ...clear, role: 'bugs' },
            { ...clear, role: 'quality' },
          ],
        },
      ];
      mount(<ReviewsPage />, data);
      const filter = screen.getByLabelText('Filter agent reviews');
      await choose(filter, 'Needs attention');
      const row = within(screen.getByRole('article'));
      expect(row.getByText('Partial review')).toHaveAttribute(
        'data-status',
        'warning',
      );
      expect(row.getByText(/Check the hidden changes manually/)).toHaveTextContent(
        /Sensitive lines or files, binary data, or generated code/,
      );
      expect(row.getAllByText('No findings in visible changes')).toHaveLength(2);
      expect(row.queryByText(/passed/i)).toBeNull();
      expect(row.getByRole('link', { name: 'View GitHub review' })).toBeVisible();
      await choose(filter, 'Passed');
      expect(screen.queryByRole('article')).toBeNull();
    },
  );

  it.each([
    ['changes_requested', 'Changes requested'],
    ['blocked', 'Review blocked'],
  ] as const)('keeps %s visible alongside the coverage warning', (status, label) => {
    const data = snapshotFixture();
    data.pr_reviews = [
      {
        ...request,
        status,
        coverage_limited: true,
        reviews: [finding],
      },
    ];
    mount(<ReviewsPage />, data);
    const row = within(screen.getByRole('article'));
    expect(row.getAllByText(label)[0]).toBeVisible();
    expect(row.getByText(/Check the hidden changes manually/)).toBeVisible();
    expect(row.getByText('app.ts:37 · handle <empty>')).toBeVisible();
  });

  it('keeps duplicate redacted findings visible and preserves other rows when reordered', () => {
    const redacted = 'cart.ts:12 · [redacted]';
    const distinct = 'cart.ts:18 · handle a missing price';
    const results = (findings: string[]) => (
      <ReviewFindings reviews={[{ ...finding, findings }]} reviewing={false} />
    );
    const { rerender } = render(results([redacted, distinct, redacted]));
    const price = screen.getByText(distinct);
    rerender(results([distinct, redacted, redacted]));
    expect(screen.getAllByText(redacted)).toHaveLength(2);
    expect(screen.getByText(distinct)).toBe(price);
  });

  it('shows live recheck progress before restoring the closed badge', async () => {
    const data = snapshotFixture();
    const job = { ...request, pr_state: 'closed' as const };
    data.pr_reviews = [{ ...job, status: 'queued' }];
    const { client } = mount(<ReviewsPage />, data);
    const filter = screen.getByLabelText('Filter agent reviews');
    await choose(filter, 'Active');
    expect(within(screen.getByRole('article')).getByText('Queued')).toBeVisible();
    expect(screen.queryByText('PR closed')).toBeNull();
    await choose(filter, 'Earlier reviews');
    expect(screen.queryByRole('article')).toBeNull();
    await choose(filter, 'Active');
    client.setQueryData(['snapshot'], {
      ...data, pr_reviews: [{ ...job, status: 'reviewing' }],
    });
    expect(await screen.findByText('Reviewing code')).toBeVisible();
    await choose(filter, 'Earlier reviews');
    expect(screen.queryByRole('article')).toBeNull();
    await choose(filter, 'Active');
    client.setQueryData(['snapshot'], {
      ...data, pr_reviews: [{ ...job, status: 'blocked' }],
    });
    await waitFor(() => expect(screen.queryByRole('article')).toBeNull());
    await choose(filter, 'Earlier reviews');
    expect(screen.getByText('PR closed')).toBeVisible();
  });

  it.each(['merged', 'closed'])(
    'keeps %s PR findings in history only',
    async (status) => {
      const data = snapshotFixture();
      data.repairs = [
        {
          ...repair,
          status,
          pr_url: 'https://github.com/Example/store/pull/27/',
        },
      ];
      data.pr_reviews = [
        { ...request, status: 'changes_requested', reviews: [finding] },
      ];
      expect(healthFor(data, false)).toMatchObject({ review: 0, blocked: 0 });
      mount(<ReviewsPage />, data);
      const filter = screen.getByLabelText('Filter agent reviews');
      await choose(filter, 'Needs attention');
      expect(screen.queryByRole('article')).toBeNull();
      await choose(filter, 'All reviews');
      await userEvent.click(screen.getByRole('button', { name: /Review history/ }));
      expect(screen.getByText('app.ts:37 · handle <empty>')).toBeVisible();
      expect(screen.getByText(`PR ${status}`)).toBeVisible();
    },
  );

  const automatic = {
    enabled: true,
    interval_seconds: 120,
    max_per_day: 4,
  };

  it('shows the automatic scan interval and shared budget and marks only automatic jobs', () => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.auto_reviews = automatic;
    data.pr_reviews = [
      { ...request, automatic: true },
      {
        ...request,
        id: 'PR-0002',
        number: 28,
        pr_url: 'https://github.com/example/store/pull/28',
      },
    ];
    mount(<ReviewsPage />, data);
    expect(
      screen.getByText(/new non-draft PRs every 2 minutes/),
    ).toHaveTextContent(
      'Automatic and manual reviews share a limit of 4 per 24 hours.',
    );
    expect(
      screen.getByText('Queued automatically').closest('article'),
    ).toHaveTextContent('example/store #27');
  });

  it('shows account-wide discovery and links a posted review to its exact PR', async () => {
    const data = snapshotFixture();
    const repository = 'gh-23452';
    data.review_repositories = [{ id: repository, github: 'example/other' }];
    data.auto_reviews = {
      ...automatic,
      account: 'example',
      post_comments: true,
      last_scan: {
        checked: 12,
        failed: 0,
        queued: 1,
        finished_at: data.generated_at,
        limit_reached: false,
      },
    };
    const url = 'https://github.com/example/other/pull/27';
    const comment = url + '#pullrequestreview-123';
    data.pr_reviews = [{
      ...request,
      repository,
      pr_url: url,
      automatic: true,
      status: 'passed',
      comment_status: 'posted',
      comment_url: comment,
    }];
    mount(<ReviewsPage />, data);
    expect(screen.getByText(/owned by @example/)).toHaveTextContent(
      'including those outside OpsWatch',
    );
    expect(screen.getByText(/12 repositories checked/)).toBeVisible();
    expect(screen.getByText('Comment posted on GitHub')).toBeVisible();
    const link = screen.getByRole('link', { name: 'View GitHub review' });
    expect(link).toHaveAttribute('href', comment);
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(screen.getByRole('link', { name: 'View PR' })).toHaveAttribute('href', url);
    expect(screen.queryByText(/Manual reviews stay local/)).toBeNull();
    await userEvent.click(
      screen.getByRole('button', { name: 'Review a pull request' }),
    );
    expect(screen.getByText(/Manual reviews stay local/)).toBeVisible();
  });

  it('distinguishes a failed inventory from an empty GitHub account', () => {
    const data = snapshotFixture();
    data.auto_reviews = {
      ...automatic,
      account: 'example',
      post_comments: true,
      last_scan: {
        checked: 0,
        failed: 40,
        queued: 0,
        finished_at: data.generated_at,
        limit_reached: false,
      },
    };
    mount(<ReviewsPage />, data);
    expect(
      screen.getByRole('status', { name: 'Automatic PR reviews' }),
    ).toHaveTextContent('The GitHub account scan failed for @example.');
    expect(screen.queryByText(/40 repositories/)).toBeNull();
    expect(screen.queryByText(/0 repositories checked/)).toBeNull();
  });

  it('keeps the account backlog visible while the shared budget is exhausted', () => {
    const data = snapshotFixture();
    data.auto_reviews = {
      ...automatic,
      account: 'example',
      post_comments: true,
      last_scan: {
        checked: 12,
        failed: 0,
        queued: 0,
        waiting: 5,
        finished_at: data.generated_at,
        limit_reached: true,
      },
    };
    mount(<ReviewsPage />, data);
    expect(screen.getByText(/5 PRs waiting for a review slot/)).toBeVisible();
    expect(screen.getByText(/paused at the shared limit of 4 per 24 hours/)).toBeVisible();
  });

  it.each([
    ['https://github.com/example/other/pull/27', '#pullrequestreview-321'],
    [request.pr_url, '/files#pullrequestreview-123'],
    [request.pr_url, '#issuecomment-456'],
  ])('rejects mismatched PR or review links for %s%s', (pr, suffix) => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.pr_reviews = [{
      ...request,
      automatic: true,
      pr_url: pr,
      status: 'passed',
      comment_status: 'posted',
      comment_url: pr + suffix,
    }];
    mount(<ReviewsPage />, data);
    expect(screen.queryByRole('link', { name: 'View GitHub review' })).toBeNull();
    if (pr !== request.pr_url)
      expect(screen.queryByRole('link', { name: 'View PR' })).toBeNull();
  });

  it.each([
    ['pending', 'Active', '1 active · 0 need attention', 'posted'],
    ['failed', 'Needs attention', '0 active · 1 needs attention', 'skipped'],
  ] as const)(
    'tracks a %s GitHub delivery after a later manual pass until it resolves',
    async (delivery, filterName, counts, resolved) => {
      const data = snapshotFixture();
      const earlier = {
        ...request,
        automatic: true,
        status: 'changes_requested' as const,
        comment_status: delivery,
        reviews: [finding],
        updated: 60,
      };
      const latest = { ...request, id: 'PR-0002', status: 'passed' as const };
      data.pr_reviews = [earlier, latest];
      const { client } = mount(<ReviewsPage />, data);
      expect(screen.getByText(/Review worker online/)).toHaveTextContent(counts);
      const filter = screen.getByLabelText('Filter agent reviews');
      await choose(filter, filterName);
      const row = within(screen.getByRole('article'));
      expect(row.getByText('PR-0001')).toBeVisible();
      expect(row.getByText(`GitHub comment ${delivery}`)).toBeVisible();
      expect(row.queryByText('Changes requested')).toBeNull();
      expect(row.queryByText('Missing empty-list guard.')).toBeNull();
      client.setQueryData(['snapshot'], {
        ...data,
        pr_reviews: [{ ...earlier, comment_status: resolved }, latest],
      });
      await waitFor(() => expect(screen.queryByRole('article')).toBeNull());
      expect(screen.getByText(/Review worker online/)).toHaveTextContent(
        '0 active · 0 need attention',
      );
      await choose(filter, 'Earlier reviews');
      expect(screen.getByText('Missing empty-list guard.')).toBeVisible();
    },
  );

  it('keeps a failed delivery separate when the newer verdict has aged out', async () => {
    const data = snapshotFixture();
    data.pr_reviews = [
      {
        ...request,
        automatic: true,
        superseded: true,
        status: 'changes_requested',
        comment_status: 'failed',
        reviews: [finding],
      },
    ];
    mount(<ReviewsPage />, data);
    const filter = screen.getByLabelText('Filter agent reviews');
    await choose(filter, 'Needs attention');
    expect(screen.getByText('GitHub comment failed')).toBeVisible();
    expect(screen.queryByText('Missing empty-list guard.')).toBeNull();
    await choose(filter, 'Earlier reviews');
    expect(screen.getByText('Missing empty-list guard.')).toBeVisible();
  });

  it('counts omitted GitHub delivery failures even with no visible review rows', async () => {
    const data = snapshotFixture();
    data.review_failed_deliveries = 3;
    mount(<ReviewsPage />, data);
    expect(screen.getByText(/Review worker online/)).toHaveTextContent(
      '0 active · 3 need attention',
    );
    expect(screen.getByText(/3 total · 3 outside the available history/)).toBeVisible();
    expect(screen.queryByText('No reviews yet')).toBeNull();
    await choose(screen.getByLabelText('Filter agent reviews'), 'Needs attention');
    expect(screen.queryByText('No matching reviews')).toBeNull();
    expect(screen.queryByRole('article')).toBeNull();
  });

  it('shows failed deliveries for each attempt even if a newer review is pending', async () => {
    const data = snapshotFixture();
    data.auto_reviews = { ...automatic, account: 'example', post_comments: true };
    data.review_worker = { status: 'stale' };
    data.pr_reviews = [
      { ...request, automatic: true, status: 'passed', comment_status: 'failed', updated: 60 },
      { ...request, automatic: true, status: 'passed', comment_status: 'pending', id: 'PR-0002' },
      {
        ...request,
        id: 'PR-0003',
        number: 28,
        pr_url: 'https://github.com/example/store/pull/28',
        automatic: true,
        status: 'passed',
        comment_status: 'failed',
      },
    ];
    mount(<ReviewsPage />, data);
    expect(screen.getByText(/Automatic reviews will resume/)).toBeVisible();
    expect(screen.getByText(/owned by @example/)).toBeVisible();
    expect(screen.queryByLabelText('Repository')).toBeNull();
    await userEvent.click(
      screen.getByRole('button', { name: 'Review a pull request' }),
    );
    expect(screen.getByLabelText('Repository')).toBeDisabled();
    const filter = screen.getByLabelText('Filter agent reviews');
    await choose(filter, 'Active');
    expect(screen.getByText('GitHub comment pending')).toBeVisible();
    await choose(filter, 'Needs attention');
    expect(screen.getAllByText('GitHub comment failed')).toHaveLength(2);
    expect(screen.getByText('PR-0001')).toBeVisible();
    expect(screen.getByText('PR-0003')).toBeVisible();
    await choose(filter, 'Earlier reviews');
    expect(screen.getByText('GitHub comment failed').closest('article')).toHaveTextContent('PR-0001');
  });

  it('keeps manual review available when only the monitor is online', async () => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.auto_reviews = automatic;
    data.repair_worker = { status: 'stale' };
    mount(<ReviewsPage />, data);
    expect(screen.getByText(/Automatic reviews will resume/)).toBeVisible();
    expect(screen.queryByText(/new non-draft PRs every/)).toBeNull();
    await choose(screen.getByLabelText('Repository'), 'example/store');
    await userEvent.type(screen.getByLabelText('PR number'), '27');
    expect(screen.getByRole('button', { name: 'Queue review' })).toBeEnabled();
  });

  it.each([
    [1, false, 'scan failed for 1 repository'],
    [2, false, 'scan failed for 2 repositories'],
    [0, true, 'paused at the shared limit of 4 per 24 hours'],
  ] as const)(
    'explains scan failures (%i) and quota pauses (%s)',
    async (failed, limitReached, message) => {
      const data = snapshotFixture();
      data.review_repositories = repositories;
      data.auto_reviews = {
        ...automatic,
        last_scan: {
          checked: 2,
          failed,
          queued: 0,
          finished_at: data.generated_at,
          limit_reached: limitReached,
        },
      };
      mount(<ReviewsPage />, data);
      const status = { name: 'Automatic PR reviews' };
      expect(screen.getByRole('status', status)).toHaveTextContent(message);
      expect(screen.queryByText(/new non-draft PRs every/)).toBeNull();
      // Collapsing the request form must not hide a discovery problem.
      await userEvent.click(
        screen.getByRole('button', { name: 'Review a pull request' }),
      );
      expect(
        screen.queryByRole('form', { name: 'Review a pull request' }),
      ).toBeNull();
      expect(screen.getByRole('status', status)).toBeVisible();
    },
  );

  it('omits the automatic review status when discovery is disabled', () => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.auto_reviews = { ...automatic, enabled: false };
    mount(<ReviewsPage />, data);
    expect(screen.queryByText(/new non-draft PRs every/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Queue review' })).toBeVisible();
  });

  it.each(['running', 'stale'])(
    'checks the %s worker heartbeat for PR review if the monitor is stale',
    async (status) => {
      const data = snapshotFixture();
      data.monitor.status = 'stale';
      data.repair_worker = { status };
      data.review_repositories = repositories;
      mount(<ReviewsPage />, data);
      await choose(screen.getByLabelText('Repository'), 'example/store');
      await userEvent.type(screen.getByLabelText('PR number'), '27');
      const button = screen.getByRole('button', { name: 'Queue review' });
      if (status === 'running') expect(button).toBeEnabled();
      else expect(button).toBeDisabled();
    },
  );

  it('prefills only a mapped PR, waits for submission and prevents a duplicate request', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.repairs = [
      repair,
      {
        ...repair,
        id: 'RF-0001',
        pr_url: 'https://github.com/example/other/pull/27',
      },
    ];
    const fetch = vi.fn(async (_path: string, _init?: RequestInit) =>
      Response.json(request),
    );
    vi.stubGlobal('fetch', fetch);
    document.head.innerHTML =
      '<meta name="opswatch-csrf" content="review-token" />';
    const { unmount } = mount(<RepairsPage />, data);
    expect(screen.queryByText('Code review')).toBeNull();
    expect(screen.queryByLabelText('PR number')).toBeNull();
    expect(
      screen.getByRole('link', { name: 'Open in Agent reviews' }),
    ).toHaveAttribute('href', '/reviews?repository=store&number=27');
    unmount();
    mount(<ReviewsPage initialRepository="store" initialNumber={27} />, data);
    expect(screen.getByLabelText('Repository')).toHaveTextContent(
      'example/store',
    );
    expect(screen.getByLabelText('PR number')).toHaveValue('27');
    expect(fetch).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Queue review' }));
    expect(await screen.findByText('Review PR-0001 is queued.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Queue review' })).toBeDisabled();
    expect(
      screen.getByRole('heading', { name: 'example/store #27' }),
    ).toBeVisible();
    expect(fetch).toHaveBeenCalledTimes(1);
    const [path, options] = fetch.mock.calls[0];
    expect(path).toBe('/api/reviews');
    expect(options?.method).toBe('POST');
    expect(new Headers(options?.headers).get('X-OpsWatch-CSRF')).toBe(
      'review-token',
    );
    expect(JSON.parse(String(options?.body))).toEqual({
      repository: 'store',
      number: 27,
    });
  });

  it.each([true, false])('isolates late queue results after PR navigation (success=%s)', async (success) => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.review_repositories = repositories;
    document.head.innerHTML = '<meta name="opswatch-csrf" content="test" />';
    let finish!: (response: Response) => void;
    vi.stubGlobal(
      'fetch',
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    const page = (number?: number) => (
      <ReviewsPage initialRepository="store" initialNumber={number} />
    );
    const { client, rerender } = mount(page(27), data);
    const navigate = (number?: number) =>
      rerender(
        <QueryClientProvider client={client}>
          <TooltipProvider>{page(number)}</TooltipProvider>
        </QueryClientProvider>,
      );
    const input = screen.getByLabelText('PR number');
    await user.clear(input);
    await user.type(input, '28');
    navigate();
    navigate(27);
    expect(input).toHaveValue('27');
    const search = screen.getByRole('searchbox', { name: 'Search findings' });
    await user.type(search, 'orders');
    await user.click(screen.getByRole('button', { name: 'Queue review' }));
    const pending = () => client.isMutating({ mutationKey: ['pr-review'] });
    expect(pending()).toBe(1);
    navigate(29);
    finish(success ? Response.json(request) : Response.json({ error: 'PR 27 failed' }, { status: 409 }));
    await waitFor(() => expect(pending()).toBe(0));
    expect(input).toHaveValue('29');
    expect(search).toHaveValue('orders');
    expect(screen.queryByText('PR 27 failed')).toBeNull();
    expect(screen.queryByText('Review PR-0001 is queued.')).toBeNull();
  });

  it('keeps finding filters changed while a queue request is pending', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.review_repositories = repositories;
    document.head.innerHTML = '<meta name="opswatch-csrf" content="test" />';
    let finish!: (response: Response) => void;
    vi.stubGlobal(
      'fetch',
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    mount(<ReviewsPage initialRepository="store" initialNumber={27} />, data);
    await user.click(screen.getByRole('button', { name: 'Queue review' }));
    const search = screen.getByRole('searchbox', { name: 'Search findings' });
    await user.type(search, 'orders');
    finish(Response.json(request));
    await screen.findByText('Review PR-0001 is queued.');
    expect(search).toHaveValue('orders');
  });

  it('rejects invalid request numbers and keeps the form available after a queue failure', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.review_repositories = repositories;
    document.head.innerHTML =
      '<meta name="opswatch-csrf" content="review-token" />';
    const fetch = vi.fn(async () =>
      Response.json(
        { error: 'Daily PR review limit reached' },
        { status: 409 },
      ),
    );
    vi.stubGlobal('fetch', fetch);
    mount(<ReviewsPage />, data);
    await choose(screen.getByLabelText('Repository'), 'example/store', user);
    const input = screen.getByLabelText('PR number');
    const button = screen.getByRole('button', { name: 'Queue review' });
    for (const invalid of ['0', '-2', '1.5', '1e3', '9999999999']) {
      await user.clear(input);
      await user.type(input, invalid);
      expect(button).toBeDisabled();
    }
    expect(fetch).not.toHaveBeenCalled();
    await user.clear(input);
    const search = screen.getByRole('searchbox', { name: 'Search findings' });
    const severity = screen.getByRole('combobox', { name: 'Finding severity' });
    await user.type(search, 'private');
    await choose(severity, 'High', user);
    await user.type(input, '225');
    await user.click(button);
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Daily PR review limit reached',
    );
    expect(search).toHaveValue('private');
    expect(severity).toHaveTextContent('High');
    expect(input).toHaveValue('225');
    expect(button).toBeEnabled();
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('shows findings for the reviewed commit without a repair job and keeps prior failures in history', async () => {
    const data = snapshotFixture();
    data.review_repositories = repositories;
    data.pr_reviews = [
      {
        ...request,
        id: 'PR-0002',
        status: 'changes_requested',
        head_sha: 'fb4386a812eebd',
        updated: 34,
        reviews: [finding],
      },
      { ...request, status: 'blocked', error: 'PR changed during review.' },
    ];
    expect(healthFor(data, false)).toMatchObject({
      active: 0,
      review: 0,
      blocked: 0,
    });
    mount(<ReviewsPage />, data);
    expect(screen.getByText('PR changed during review.')).toBeVisible();
    await choose(screen.getByLabelText('Filter agent reviews'), 'Needs attention');
    expect(screen.queryByText('PR changed during review.')).toBeNull();
    expect(screen.getByText('fb4386a8')).toBeVisible();
    expect(screen.getByText('app.ts:37 · handle <empty>')).toBeVisible();
    expect(screen.getByRole('link', { name: 'View PR' })).toHaveAttribute(
      'href',
      request.pr_url,
    );
    expect(screen.queryByText('No matching agent work')).toBeNull();
  });

  it('shows active code review in incident details and keeps old findings separate after a correction', async () => {
    const data = snapshotFixture();
    data.repairs = [
      { ...repair, id: 'RF-0002', status: 'superseded', updated: 47 },
      {
        ...repair,
        status: 'reviewing',
        review_round: 2,
        check_count: 3,
        reviews: [finding],
      },
    ];
    expect(healthFor(data, false).active).toBe(1);
    mount(<IncidentsPage />, data);
    const detail = within(
      screen.getByRole('complementary', { name: 'Selected incident' }),
    );
    expect(detail.getByText('Reviewing code')).toBeVisible();
    expect(detail.getByText('3 required checks passed')).toBeVisible();
    expect(detail.getByText(/Review round 2 · 0 of 2/)).toBeVisible();
    expect(detail.getByText('Code review').closest('li')).toHaveAttribute(
      'aria-current',
      'step',
    );
    expect(
      detail.queryByRole('button', { name: /Investigate|Retry fix/ }),
    ).toBeNull();
    expect(detail.queryByText('Missing empty-list guard.')).toBeNull();
    await userEvent.click(detail.getByText('View first review round'));
    expect(detail.getByText('Missing empty-list guard.')).toBeVisible();
  });

  it('ties both passing repair reviews to the original commit', async () => {
    const data = snapshotFixture();
    const pass = { round: 1, verdict: 'pass' as const, findings: [] };
    data.repairs = [
      {
        ...repair,
        commit_sha: 'fb4386a8'.padEnd(40, '0'),
        reviews: [
          { ...pass, role: 'bugs', summary: 'Covers empty responses.' },
          { ...pass, role: 'quality', summary: 'Uses the existing parser.' },
        ],
      },
    ];
    mount(<RepairsPage />, data);
    await userEvent.hover(screen.getByText('fb4386a8'));
    expect(await screen.findByRole('tooltip')).toHaveTextContent(
      String(data.repairs[0].commit_sha),
    );
    expect(screen.getAllByText('Passed')).toHaveLength(2);
    expect(screen.getByText('Covers empty responses.')).toBeVisible();
    expect(screen.getByText('Uses the existing parser.')).toBeVisible();
  });

  it('explains a blocked review without suggesting a PR was opened', () => {
    const data = snapshotFixture();
    data.repairs = [
      {
        ...repair,
        status: 'blocked',
        blocked_phase: 'reviewing',
        pr_url: null,
        reviews: [
          finding,
          {
            round: 1,
            role: 'quality',
            verdict: 'blocked',
            summary: 'The quality reviewer timed out.',
            findings: [],
          },
        ],
      },
    ];
    mount(<RepairsPage />, data);
    expect(screen.getByText('Review blocked')).toBeVisible();
    expect(screen.getByText('The quality reviewer timed out.')).toBeVisible();
    expect(screen.getByText('Changes requested')).toBeVisible();
    expect(screen.queryByRole('link', { name: 'Review PR' })).toBeNull();
  });

  it('links a recorded query only to the most recent incident with the same target and key', () => {
    const data = snapshotFixture();
    const incident = {
      ...data.incidents[0],
      kind: 'query performance',
      key: 'query:1',
      target: 'db',
    };
    data.incidents = [
      { ...incident, ref: 'OW-0002', key: 'query:2' },
      { ...incident, ref: 'OW-0003', target: 'db2' },
      { ...incident, ref: 'OW-0004', updated: 123 },
      incident,
    ];
    data.queries = [
      { ...incident, name: 'Orders', checked: 1234, healthy: false },
    ];
    mount(<QueriesPage />, data);
    expect(screen.getByRole('link')).toHaveAttribute(
      'href',
      '/incidents?ref=OW-0001',
    );
  });
});
