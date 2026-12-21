import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import { choose } from '../../test/select';
import type { RepositoryScan, Snapshot } from '../../types';
import { ReviewsPage } from './reviews';

const now = Date.now() / 1000;
const report: RepositoryScan = {
  id: 'SC-0001',
  status: 'partial',
  repository: 'store',
  base: 'stable',
  updated: now,
  head_sha: 'a'.repeat(40),
  finding_count: 2,
  by_severity: { critical: 1, medium: 1 },
  files: 32,
  omitted_files: 1,
  binary_files: 2,
  packages: 125,
  configs: 2,
  manifests: 3,
  checked_manifests: 2,
  database_updated: now,
  warnings: ['Some tracked entries could not be submitted.'],
  unresolved: 1,
  unresolved_paths: ['requirements.txt'],
  inventory: [
    { path: 'app/uv.lock', packages: 25 },
    { path: 'web/package-lock.json', packages: 100 },
  ],
  findings: [
    {
      kind: 'credential',
      severity: 'critical',
      rule: 'CREDENTIAL-MARKER',
      path: 'old.ts',
      line: 42,
      title: 'Inspect privately.',
    },
    {
      kind: 'dependency',
      severity: 'medium',
      rule: 'CVE-2026-11111',
      package: 'demo',
      installed: '1.2.0',
      fixed: '1.2.2',
      path: 'app/uv.lock',
    },
  ],
};

async function mount(
  scans: RepositoryScan[],
  overrides: Partial<Snapshot> = {},
) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  client.setQueryData(['snapshot'], {
    ...snapshotFixture(),
    review_worker: { status: 'running' },
    review_repositories: [{ id: 'store', github: 'owner/store' }],
    repository_scans: scans,
    ...overrides,
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ReviewsPage />
      </TooltipProvider>
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  await user.click(screen.getByRole('tab', { name: /Repository security/ }));
  return user;
}

afterEach(() => vi.unstubAllGlobals());

it('warns about incomplete advisory coverage before a scan without hiding other checks', async () => {
  await mount([], {
    review_worker: {
      status: 'running',
      advisories: { status: 'stale', updated_at: now - 49 * 3600 },
    },
  });
  const scan = screen.getByRole('button', { name: 'Scan repository' });
  expect(scan).toHaveAccessibleDescription(
    /Dependency coverage will be incomplete.*opswatch scan-db/,
  );
  expect(scan).toBeEnabled();
});

it('shows the worker advisory age before the first scan', async () => {
  await mount([], {
    review_worker: {
      status: 'running',
      advisories: { status: 'current', updated_at: now - 1800 },
    },
  });
  expect(screen.getByText(/Dependency advisories updated/)).toBeVisible();
  expect(screen.queryByText(/opswatch scan-db/)).toBeNull();
});

it.each([now - 49 * 3600, now + 600, null, 0])(
  'rechecks a cached current advisory timestamp of %s',
  async (updated_at) => {
    await mount([], {
      review_worker: {
        status: 'running',
        advisories: { status: 'current', updated_at },
      },
    });
    expect(screen.getByText(/out of date or the worker clock/)).toBeVisible();
    expect(screen.queryByText(/Dependency advisories updated/)).toBeNull();
  },
);

it('warns when a stale relay still supplies an old current badge', async () => {
  await mount([], {
    monitor: { status: 'stale', last_cycle: null },
    review_worker: {
      status: 'stale',
      advisories: { status: 'current', updated_at: now - 10 },
    },
  });
  expect(
    screen.getByRole('button', { name: 'Scan repository' }),
  ).toHaveAccessibleDescription(/Dependency advisory freshness is unknown/);
  expect(screen.queryByText(/Dependency advisories updated/)).toBeNull();
});

it('queues a protected scan by ID only, locks duplicate requests and preserves review state when switching', async () => {
  document.head.innerHTML =
    '<meta name="opswatch-csrf" content="scan-token" />';
  const fetch = vi.fn(async (_path: string, _init?: RequestInit) =>
    Response.json({
      id: 'SC-0002',
      status: 'queued',
      repository: 'store',
      base: 'stable',
      updated: now,
    }),
  );
  vi.stubGlobal('fetch', fetch);
  const user = await mount([]);
  await user.click(screen.getByRole('tab', { name: 'PR reviews' }));
  await user.type(screen.getByLabelText('PR number'), '27');
  await user.click(screen.getByRole('tab', { name: 'Repository security' }));
  await user.click(screen.getByRole('button', { name: 'Scan repository' }));
  expect(await screen.findByText('SC-0002')).toBeVisible();
  expect(
    screen.getByRole('button', { name: 'Scan repository' }),
  ).toBeDisabled();
  expect(fetch).toHaveBeenCalledTimes(1);
  const [path, options] = fetch.mock.calls[0];
  expect(path).toBe('/api/scans');
  expect(new Headers(options?.headers).get('X-OpsWatch-CSRF')).toBe(
    'scan-token',
  );
  expect(JSON.parse(String(options?.body))).toEqual({ repository: 'store' });
  await user.click(screen.getByRole('tab', { name: 'PR reviews' }));
  expect(screen.getByLabelText('PR number')).toHaveValue('27');
});

it('keeps partial coverage visible while filtering one ranked finding at a time', async () => {
  const user = await mount([report]);
  expect(screen.getByText('Partial coverage')).toBeVisible();
  expect(screen.getByText(/31 of 32 tracked entries/)).toBeVisible();
  expect(screen.getByText(/125 package entries/)).toBeVisible();
  expect(screen.getByText(/requirements.txt/)).toBeVisible();
  expect(screen.getByText('old.ts:42')).toBeVisible();
  expect(screen.getByText(/Fixed in 1.2.2/)).toBeVisible();
  expect(screen.getByRole('link', { name: 'Advisory' })).toHaveAttribute(
    'href',
    'https://osv.dev/vulnerability/CVE-2026-11111',
  );
  const results = within(
    screen.getByRole('list', { name: 'Repository findings' }),
  );
  expect(results.getAllByRole('listitem')).toHaveLength(2);
  await user.click(
    screen.getByRole('button', { name: 'Fix version available' }),
  );
  expect(results.queryByText('Inspect privately.')).toBeNull();
  await choose(screen.getByLabelText('Security severity'), 'Critical', user);
  expect(results.queryAllByRole('listitem')).toHaveLength(0);
  expect(screen.getByText('Partial coverage')).toBeVisible();
  await user.click(screen.getByRole('button', { name: 'Clear filters' }));
  await choose(screen.getByLabelText('Security category'), 'Dependency', user);
  await user.type(
    screen.getByRole('searchbox', { name: 'Search security findings' }),
    'DEMO',
  );
  expect(results.getAllByRole('listitem')).toHaveLength(1);
  await user.click(screen.getByRole('button', { name: 'Dependency coverage' }));
  expect(screen.getByText('web/package-lock.json')).toBeVisible();
});

it('filters image or font findings and explains the checks performed', async () => {
  const user = await mount([
    {
      ...report,
      checked_assets: 2,
      by_kind: { asset: 1, dependency: 1 },
      findings: [
        {
          kind: 'asset',
          severity: 'high',
          rule: 'ASSET-CODE',
          path: 'kit/logo.png',
          title: 'Check the source.',
        },
        report.findings![1],
      ],
    },
  ]);
  expect(screen.getByText(/2 image and font files checked/)).toBeVisible();
  expect(screen.getByText('1 asset')).toBeVisible();
  await choose(
    screen.getByLabelText('Security category'),
    'Image or font',
    user,
  );
  const results = within(
    screen.getByRole('list', { name: 'Repository findings' }),
  );
  expect(results.getAllByRole('listitem')).toHaveLength(1);
  expect(results.getByText('kit/logo.png')).toBeVisible();
  expect(results.getByText('ASSET-CODE')).toBeVisible();
  expect(results.queryByRole('link')).toBeNull();
});

it('distinguishes historical evidence from a failed rescan and reports outdated advisory data', async () => {
  const user = await mount([
    {
      id: 'SC-0002',
      repository: 'store',
      status: 'failed',
      error: 'Check Bubblewrap and retry.',
      updated: now,
      base: 'stable',
    },
    {
      ...report,
      status: 'complete',
      database_updated: now - 72 * 3600,
      warnings: [],
    },
  ]);
  expect(screen.getByRole('alert')).toHaveTextContent(
    'Check Bubblewrap and retry.',
  );
  expect(screen.queryByText('old.ts:42')).toBeNull();
  await user.click(screen.getByLabelText('Scan history'));
  await user.click(await screen.findByRole('option', { name: /SC-0001/ }));
  expect(screen.getByText(/Viewing an earlier scan/)).toBeVisible();
  expect(screen.getByText(/over 48 hours old/)).toBeVisible();
});

it('shows summary-only relay coverage and disables requests on stale workers', async () => {
  await mount(
    [
      {
        ...report,
        summary_only: true,
        findings: undefined,
        inventory: undefined,
        unresolved_paths: undefined,
      },
    ],
    {
      monitor: { status: 'stale', last_cycle: null },
      review_worker: { status: 'stale' },
    },
  );
  expect(screen.getByText('opswatch scans SC-0001')).toBeVisible();
  expect(screen.getByText('2 findings')).toBeVisible();
  expect(screen.queryByLabelText('Filter security findings')).toBeNull();
  expect(
    screen.getByRole('button', { name: 'Scan repository' }),
  ).toBeDisabled();
});

it('keeps the selected repository available when queue submission fails', async () => {
  document.head.innerHTML =
    '<meta name="opswatch-csrf" content="scan-token" />';
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({ error: 'Could not enqueue scan.' }, { status: 409 }),
    ),
  );
  const user = await mount([], {
    review_repositories: [
      { id: 'store', github: 'owner/store' },
      { id: 'web', github: 'owner/web' },
    ],
  });
  expect(
    screen.getByRole('button', { name: 'Scan repository' }),
  ).toBeDisabled();
  await choose(screen.getByLabelText('Repository to scan'), 'owner/web', user);
  await user.click(screen.getByRole('button', { name: 'Scan repository' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Could not enqueue scan.',
  );
  expect(screen.getByLabelText('Repository to scan')).toHaveTextContent(
    'owner/web',
  );
  expect(screen.getByRole('button', { name: 'Scan repository' })).toBeEnabled();
});

it('opens the exact scan from Workflow and warns if a link is outside the retained history', async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity } },
  });
  client.setQueryData(['snapshot'], {
    ...snapshotFixture(),
    review_repositories: [{ id: 'store', github: 'owner/store' }],
    repository_scans: [report],
  });
  function page(id: string) {
    return (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <ReviewsPage key={id} initialRepository="store" initialScan={id} />
        </TooltipProvider>
      </QueryClientProvider>
    );
  }
  const view = render(page('SC-0001'));
  expect(screen.getByText('old.ts:42')).toBeVisible();
  view.rerender(page('SC-0003'));
  expect(screen.queryByText('old.ts:42')).toBeNull();
  expect(screen.getByText(/outside the current history/)).toBeVisible();
  await userEvent.click(
    screen.getByRole('button', { name: 'Show latest scan' }),
  );
  expect(screen.getByText('old.ts:42')).toBeVisible();
});
