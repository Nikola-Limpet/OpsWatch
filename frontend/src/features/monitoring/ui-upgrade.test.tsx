import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import type { RepositoryScan, Snapshot } from '../../types';
import { IncidentEvidence } from './incident-evidence';
import { IncidentsPage } from './incidents';
import { OverviewPage } from './overview';
import { ProjectsPage } from './projects';
import { ReviewsPage } from './reviews';
import { scannedRepositories, scanTone, SeverityCounts } from './security-overview';

function mount(page: React.ReactNode, data: Snapshot = snapshotFixture()) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  client.setQueryData(['snapshot'], data);
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>{page}</TooltipProvider>
    </QueryClientProvider>,
  );
  return client;
}
afterEach(() => vi.unstubAllGlobals());

const now = Date.now() / 1000;
function scan(
  id: string,
  repository: string,
  overrides: Partial<RepositoryScan> = {},
): RepositoryScan {
  return {
    id,
    repository,
    status: 'complete',
    updated: now,
    base: 'main',
    finding_count: 0,
    by_severity: {},
    ...overrides,
  };
}

describe('incident evidence', () => {
  it('reads recorded fields as labelled rows and keeps the exact payload', async () => {
    const user = userEvent.setup();
    const evidence = {
      nested: { a: { b: 1 } },
      client_ip: '203.0.113.9',
      path: '/login',
      status: 503,
      distinct_probe_paths: ['/wp-admin', '/.env'],
      requests: 40,
      empty: '',
      query: 'SELECT id FROM users WHERE email = $1',
    };
    render(
      <TooltipProvider>
        <IncidentEvidence evidence={evidence} />
      </TooltipProvider>,
    );
    const terms = screen
      .getAllByRole('term')
      .map((term) => term.textContent);
    expect(terms).toEqual([
      'HTTP status',
      'Path',
      'Client IP',
      'Probe requests',
      'Probe paths',
      'Nested',
    ]);
    expect(screen.getByText('/login').tagName).toBe('CODE');
    expect(screen.getByText('/.env')).toBeVisible();
    expect(screen.getByText('See Raw JSON')).toBeVisible();
    expect(
      screen.getByRole('button', { name: 'Copy Client IP' }),
    ).toBeVisible();
    expect(screen.getByRole('heading', { name: 'Query' })).toBeVisible();
    expect(screen.getByRole('button', { name: 'Copy query' })).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Raw JSON' }));
    expect(screen.getByText(/"client_ip": "203.0.113.9"/)).toBeVisible();
  });

  it('labels a provider deployment state apart from an HTTP status', () => {
    render(
      <TooltipProvider>
        <IncidentEvidence evidence={{ status: 'CRASHED', latency_ms: 890 }} />
      </TooltipProvider>,
    );
    expect(screen.getAllByRole('term').map((term) => term.textContent)).toEqual(
      ['Deployment', 'Latency'],
    );
    expect(screen.getByText('890 ms')).toBeVisible();
  });

  it('names the repair in the activity heading instead of above the detail', () => {
    const data = snapshotFixture();
    data.repairs = [
      {
        id: 'RF-0009',
        incident: 'OW-0001',
        status: 'blocked',
        updated: 1_793_000_000,
        blocked_phase: 'validating',
      },
    ];
    mount(<IncidentsPage />, data);
    const detail = screen.getByRole('complementary', {
      name: 'Selected incident',
    });
    expect(
      within(detail).getByRole('heading', { name: 'Repair activity RF-0009' }),
    ).toBeVisible();
    expect(
      within(detail)
        .getAllByText('RF-0009')
        .every((node) => node.classList.contains('ref-tag')),
    ).toBe(true);
  });
});

describe('repository security overview', () => {
  it('ranks repositories by severity first and keeps results from a rescan in progress', () => {
    const data: Snapshot = {
      ...snapshotFixture(),
      review_repositories: [
        { id: 'docs', github: 'owner/docs' },
        { id: 'web', github: 'owner/web' },
        { id: 'api', github: 'owner/api' },
        { id: 'idle', github: 'owner/idle' },
      ],
      repository_scans: [
        scan('SC-0004', 'api', { status: 'scanning', finding_count: undefined }),
        scan('SC-0003', 'web', { finding_count: 1, by_severity: { high: 1 } }),
        scan('SC-0002', 'docs'),
        scan('SC-0001', 'api', {
          finding_count: 2,
          by_severity: { critical: 2 },
        }),
      ],
    };
    const rows = scannedRepositories(data);
    expect(rows.map((row) => row.id)).toEqual(['api', 'web', 'docs']);
    expect(rows[0].latest.id).toBe('SC-0004');
    expect(rows[0].results?.id).toBe('SC-0001');
  });

  it('only calls a finished scan healthy when it found nothing', () => {
    expect(scanTone(scan('SC-1', 'a'))).toBe('healthy');
    expect(
      scanTone(scan('SC-1', 'a', { finding_count: 1, by_severity: { low: 1 } })),
    ).toBe('warning');
    expect(
      scanTone(scan('SC-1', 'a', { finding_count: 1, by_severity: { high: 1 } })),
    ).toBe('critical');
    expect(scanTone(scan('SC-1', 'a', { status: 'failed' }))).toBe('warning');
    expect(scanTone(scan('SC-1', 'a', { status: 'queued' }))).toBe('unknown');
  });

  it('opens a repository from the overview and reports it for the URL', async () => {
    const user = userEvent.setup();
    const onScanChange = vi.fn();
    mount(<ReviewsPage tab="security" onScanChange={onScanChange} />, {
      ...snapshotFixture(),
      review_worker: { status: 'running' },
      review_repositories: [
        { id: 'docs', github: 'owner/docs' },
        { id: 'web', github: 'owner/web' },
      ],
      repository_scans: [
        scan('SC-0002', 'web', {
          finding_count: 3,
          by_severity: { critical: 1, medium: 2 },
          by_kind: { credential: 1, dependency: 2 },
        }),
        scan('SC-0001', 'docs'),
      ],
    });
    const overview = screen.getByRole('region', {
      name: 'Scanned repositories',
    });
    const rows = within(overview).getAllByRole('row').slice(1);
    expect(rows[0]).toHaveTextContent('owner/web');
    expect(rows[0]).toHaveClass('is-selected');
    expect(rows[1]).toHaveTextContent('No findings');
    expect(within(rows[1]).getByText('Scan finished').closest('[data-status]'))
      .toHaveAttribute('data-status', 'healthy');
    const kinds = screen.getByRole('list', { name: 'Findings by category' });
    expect(within(kinds).getAllByRole('listitem').map((item) => item.textContent))
      .toEqual(['1 possible credential', '2 dependencies']);
    expect(screen.getByText('SC-0002').closest('[role="status"]'))
      .toHaveTextContent('Scan finished');
    expect(
      screen
        .getAllByText('Scan finished')
        .map((node) => node.closest('[data-status]')?.getAttribute('data-status')),
    ).toContain('critical');
    await user.click(
      within(overview).getByRole('button', { name: 'Show scan for owner/docs' }),
    );
    expect(onScanChange).toHaveBeenCalledWith('docs', undefined);
    expect(screen.getByLabelText('Repository to scan')).toHaveTextContent(
      'owner/docs',
    );
    expect(
      within(overview).getByRole('button', { name: 'Show scan for owner/docs' }),
    ).toHaveAttribute('aria-current', 'true');
  });

  it('waits for a relay snapshot before calling the worker outdated', () => {
    const data: Snapshot = {
      ...snapshotFixture(),
      generated_at: null,
      review_repositories: [{ id: 'store', github: 'owner/store' }],
      repository_scans: undefined,
    };
    mount(<ReviewsPage tab="security" />, data);
    const scanButton = screen.getByRole('button', { name: 'Scan repository' });
    expect(scanButton).toBeDisabled();
    expect(scanButton).toHaveAccessibleDescription(
      'Waiting for the first update from your computer.',
    );
    expect(screen.queryByText(/Update the local worker/)).toBeNull();
  });

  it('asks an outdated worker to update once it has reported', () => {
    mount(<ReviewsPage tab="security" />, {
      ...snapshotFixture(),
      review_repositories: [{ id: 'store', github: 'owner/store' }],
      repository_scans: undefined,
    });
    expect(
      screen.getByRole('button', { name: 'Scan repository' }),
    ).toHaveAccessibleDescription(/Update the local worker and dashboard/);
  });

  it('explains how to bring repositories into scope on both tabs', async () => {
    const user = userEvent.setup();
    mount(<ReviewsPage />, { ...snapshotFixture(), review_repositories: [] });
    const queue = screen.getByRole('button', { name: 'Queue review' });
    expect(queue).toHaveAccessibleDescription(/repair\.repositories/);
    expect(
      screen.getByRole('button', { name: 'Copy account review command' }),
    ).toBeVisible();
    await user.click(screen.getByRole('tab', { name: /Repository security/ }));
    expect(
      screen.getByRole('button', { name: 'Scan repository' }),
    ).toHaveAccessibleDescription(/opswatch auto-reviews on --account/);
  });
});

describe('review tabs and setup', () => {
  it('lets the route own the open tab', async () => {
    const user = userEvent.setup();
    const onTabChange = vi.fn();
    mount(<ReviewsPage tab="security" onTabChange={onTabChange} />);
    expect(screen.getByRole('tab', { name: /Repository security/ }))
      .toHaveAttribute('aria-selected', 'true');
    await user.click(screen.getByRole('tab', { name: 'PR reviews' }));
    expect(onTabChange).toHaveBeenCalledWith('reviews');
    // The route has not moved yet, so the page still shows its tab.
    expect(screen.getByRole('tab', { name: /Repository security/ }))
      .toHaveAttribute('aria-selected', 'true');
  });

  it('keeps the review form compact once there are results to read', async () => {
    const user = userEvent.setup();
    mount(<ReviewsPage />, {
      ...snapshotFixture(),
      review_repositories: [{ id: 'store', github: 'owner/store' }],
      pr_reviews: [
        {
          id: 'PR-0001',
          repository: 'store',
          number: 4,
          status: 'passed',
          updated: now,
          pr_url: 'https://github.com/owner/store/pull/4',
        },
      ],
    });
    const trigger = screen.getByRole('button', { name: 'Review a pull request' });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByLabelText('PR number')).toBeNull();
    await user.click(trigger);
    expect(screen.getByLabelText('PR number')).toBeVisible();
  });
});

describe('project monitoring safety', () => {
  function stubSaving(data: Snapshot, failOnce = false) {
    const calls: { path: string; body: unknown }[] = [];
    document.head.innerHTML =
      '<meta name="opswatch-csrf" content="test-token" />';
    vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return Response.json(data);
      const body = JSON.parse(String(init.body)) as { enabled: boolean };
      calls.push({ path, body });
      if (failOnce && path === '/api/services/web/monitoring') {
        failOnce = false;
        return Response.json({ error: 'Unavailable' }, { status: 409 });
      }
      if (
        path.startsWith('/api/services/') &&
        !data.projects.some((project) =>
          project.services.some((service) => path === '/api/services/' + service.id + '/monitoring'),
        )
      ) return Response.json({ error: 'Missing' }, { status: 404 });
      for (const project of data.projects) {
        for (const service of project.services) {
          if (
            path === '/api/projects/' + project.id + '/monitoring' ||
            path === '/api/services/' + service.id + '/monitoring'
          ) {
            service.enabled = body.enabled;
          }
        }
      }
      return Response.json({ targets: ['api'] });
    });
    return calls;
  }

  it('undoes Pause all for only the services it changed', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const calls = stubSaving(data);
    mount(<ProjectsPage />, data);
    await user.click(
      screen.getByRole('button', { name: 'Pause all 3 services in Store' }),
    );
    const undo = await screen.findByRole('button', {
      name: 'Undo monitoring change for Store',
    });
    await user.click(undo);
    await screen.findByText(
      'Resumed monitoring again for 2 services in Store.',
    );
    // Store database was already paused, so it stays paused.
    expect(calls.slice(1)).toEqual([
      { path: '/api/services/api/monitoring', body: { enabled: true } },
      { path: '/api/services/web/monitoring', body: { enabled: true } },
    ]);
    expect(
      screen.queryByRole('button', { name: /Undo monitoring change/ }),
    ).toBeNull();
  });

  it('undoes a whole project change only for the original service', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const calls = stubSaving(data);
    mount(<ProjectsPage />, data);
    await user.click(screen.getByRole('tab', { name: /Paused/ }));
    await user.click(
      screen.getByRole('button', { name: 'Enable all 1 services in Demo' }),
    );
    await user.click(
      await screen.findByRole('button', {
        name: 'Undo monitoring change for Demo',
      }),
    );
    await screen.findByText('Paused monitoring again for 1 service in Demo.');
    expect(calls).toEqual([
      { path: '/api/projects/demo/monitoring', body: { enabled: true } },
      { path: '/api/services/demo/monitoring', body: { enabled: false } },
    ]);
  });

  it('sends Undo even when the cache still shows the original state', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const server = structuredClone(data);
    const calls = stubSaving(server);
    const client = mount(<ProjectsPage />, data);
    await user.click(screen.getByRole('button', { name: /Pause all 3 services in Store/ }));
    const undo = await screen.findByRole('button', { name: /Undo monitoring change for Store/ });
    client.setQueryData(['snapshot'], data);
    await user.click(undo);
    await screen.findByText(/Resumed monitoring again/);
    expect(calls.slice(1).map(call => call.path)).toEqual([
      '/api/services/api/monitoring',
      '/api/services/web/monitoring',
    ]);
  });

  it('keeps a missing service pending until the server confirms Undo', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const calls = stubSaving(data);
    mount(<ProjectsPage />, data);
    await user.click(screen.getByRole('button', { name: /Pause all 3 services in Store/ }));
    const undo = () => screen.findByRole('button', { name: /Undo monitoring change for Store/ });
    const button = await undo();
    const missing = data.projects[0].services.splice(0, 1)[0];
    await user.click(button);
    await screen.findByText(/Could not undo every change/);
    expect(screen.queryByText(/Resumed monitoring again/)).toBeNull();
    await user.click(await undo());
    await waitFor(() => expect(calls).toHaveLength(4));
    expect(calls.slice(1).map((call) => call.path)).toEqual([
      '/api/services/api/monitoring',
      '/api/services/web/monitoring',
      '/api/services/api/monitoring',
    ]);
    data.projects[0].services.push(missing);
    await user.click(await undo());
    await screen.findByText(/Resumed monitoring again/);
    expect(calls.filter(call => call.path === '/api/services/web/monitoring')).toHaveLength(1);
  });

  it('does not replay acknowledged writes on an Undo retry', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    const calls = stubSaving(data, true);
    mount(<ProjectsPage />, data);
    await user.click(
      screen.getByRole('button', { name: /Pause all 3 services in Store/ }),
    );
    const undo = () =>
      screen.findByRole('button', { name: /Undo monitoring change for Store/ });
    await user.click(await undo());
    await screen.findByText(/Could not undo every change/);
    data.projects[0].services[0].enabled = false;
    await user.click(await undo());
    await screen.findByText(/Resumed monitoring again/);
    expect(calls.slice(1).map((call) => call.path)).toEqual([
      '/api/services/api/monitoring',
      '/api/services/web/monitoring',
      '/api/services/web/monitoring',
    ]);
  });

  it('offers Clear filters only while a filter hides services', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    for (const project of data.projects)
      for (const service of project.services) service.enabled = false;
    mount(<ProjectsPage />, data);
    expect(screen.getByText('No monitored services')).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
    await user.type(
      screen.getByRole('searchbox', { name: 'Search projects or services' }),
      'nothing',
    );
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    expect(
      screen.getByRole('searchbox', { name: 'Search projects or services' }),
    ).toHaveValue('');
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
  });

  it('gives each service row one details control and plain switch states', () => {
    mount(<ProjectsPage />);
    const row = screen
      .getByRole('button', { name: 'Configure Store API' })
      .closest('tr')!;
    expect(within(row).getAllByRole('button')).toHaveLength(1);
    expect(within(row).getByRole('switch')).toBeVisible();
    expect(row).toHaveTextContent('On');
    expect(screen.queryByRole('button', { name: /Open details/ })).toBeNull();
  });

  it('points an empty overview at Projects', () => {
    mount(<OverviewPage />, { ...snapshotFixture(), services: [] });
    expect(screen.getByRole('link', { name: 'Go to Projects' })).toHaveAttribute(
      'href',
      '/projects',
    );
  });
});

it('shows the total when a scan has no severity breakdown', () => {
  render(
    <SeverityCounts scan={scan('SC-0010', 'web', { finding_count: 3 })} />,
  );
  expect(screen.getByText('3 findings')).toBeVisible();
});
