import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory } from '@tanstack/react-router';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App, createAppRouter } from '../../App';
import { snapshotFixture } from '../../test/fixtures';

function renderWorkspace(path = '/incidents', data = snapshotFixture()) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  client.setQueryData(['snapshot'], data);
  const router = createAppRouter(
    createMemoryHistory({ initialEntries: [path] }),
  );
  render(
    <QueryClientProvider client={client}>
      <App router={router} />
    </QueryClientProvider>,
  );
  return { client, router, user: userEvent.setup() };
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.head.querySelector('meta[name="opswatch-csrf"]')?.remove();
  localStorage.removeItem('opswatch-theme');
  document.documentElement.classList.remove('dark');
});

describe('Monitoring workspace', () => {
  it('links the search icon to the input and keeps it in the keyboard tab order', async () => {
    const { user } = renderWorkspace();
    const search = await screen.findByRole('searchbox', {
      name: 'Search incidents',
    });
    const label = screen.getByText('Search incidents').closest('label');
    expect(label?.control).toBe(search);
    await user.click(label!);
    expect(search).toHaveFocus();
    await user.tab({ shift: true });
    expect(search).not.toHaveFocus();
    await user.tab();
    expect(search).toHaveFocus();
    await user.keyboard('OW-0001');
    expect(search).toHaveValue('OW-0001');
  });

  it('keeps the queue reachable when a linked incident cannot be found', async () => {
    const data = snapshotFixture();
    data.incidents = [];
    data.summary.open_incidents = 0;
    const fetch = vi.fn(async () =>
      Response.json({ error: 'Incident not found' }, { status: 404 }),
    );
    vi.stubGlobal('fetch', fetch);
    const { user, router } = renderWorkspace('/incidents?ref=OW-9999', data);
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Incident not found',
    );
    expect(screen.queryByRole('button', { name: 'Start fix' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Back to incidents' }));
    await waitFor(() => expect(router.state.location.search).toEqual({}));
    expect(screen.getByText('No incidents recorded')).toBeVisible();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(1);
  });
  it('distinguishes a missing query sample from zero recorded calls', async () => {
    const data = snapshotFixture();
    const query = {
      kind: 'query performance',
      title: 'Query sample',
      checked: null,
      healthy: null,
    };
    data.queries = [
      { ...query, name: 'Missing', evidence: {} },
      { ...query, name: 'Idle', evidence: { interval_calls: 0 } },
    ];
    renderWorkspace('/queries', data);
    const [, missing, idle] = await screen.findAllByRole('row');
    expect(missing).toHaveTextContent('Unverified');
    expect(within(missing).getAllByRole('cell')[3]).toHaveTextContent('No sample');
    expect(within(idle).getAllByRole('cell')[3]).toHaveTextContent(/^0$/);
  });
  it('aligns unverified service labels and marks only responses above their configured threshold', async () => {
    const data = snapshotFixture();
    data.services[1].status = 'unknown';
    data.services[1].threshold_ms = 80;
    data.summary.unknown = 1;
    data.summary.healthy = 0;
    renderWorkspace('/', data);
    expect(await screen.findByText('Unverified')).toHaveAttribute(
      'data-status',
      'unverified',
    );
    expect(
      screen.getByRole('region', { name: 'Monitoring summary' }),
    ).toHaveTextContent('1 unverified');
    expect(
      screen.getByRole('progressbar', { name: /Store API/ }),
    ).toHaveAttribute('data-slow', 'true');
    expect(
      screen.getByRole('progressbar', { name: /Store web/ }),
    ).toHaveAttribute('data-slow', 'false');
    expect(
      screen.getByRole('progressbar', { name: /Store web/ }),
    ).toHaveAttribute(
      'aria-valuetext',
      '80 milliseconds, threshold 80 milliseconds',
    );
  });
  it.each([
    ['Investigate with agent', 'Starting agent…', 'Start fix'],
    ['Start fix', 'Starting fix…', 'Investigate with agent'],
  ])(
    'keeps %s pending across row changes without blocking other incidents',
    async (button, pending, other) => {
      const data = snapshotFixture();
      data.incidents.push({
        ...data.incidents[0],
        ref: 'OW-0002',
        target: 'web',
        title: 'Another failure',
      });
      document.head.insertAdjacentHTML(
        'beforeend',
        '<meta name="opswatch-csrf" content="test-token" />',
      );
      let complete!: (response: Response) => void;
      const fetch = vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            complete = resolve;
          }),
      );
      vi.stubGlobal('fetch', fetch);
      const { user, client } = renderWorkspace('/incidents', data);
      await user.click(await screen.findByRole('button', { name: button }));
      expect(
        await screen.findByRole('button', { name: pending }),
      ).toBeDisabled();
      await user.click(
        screen.getByRole('button', { name: 'View Store web incident OW-0002' }),
      );
      expect(
        await screen.findByRole('heading', { name: 'Another failure' }),
      ).toBeVisible();
      expect(screen.getByRole('button', { name: button })).toBeEnabled();
      await user.click(
        screen.getByRole('button', { name: 'View Store API incident OW-0001' }),
      );
      expect(
        await screen.findByRole('button', { name: pending }),
      ).toBeDisabled();
      const competing = screen.getByRole('button', { name: other });
      expect(competing).toBeDisabled();
      await user.click(competing);
      expect(fetch).toHaveBeenCalledTimes(1);
      const job = {
        id: 'J-001',
        incident: 'OW-0001',
        status: 'queued',
        updated: data.generated_at,
      };
      const result =
        button === 'Start fix' ? job : { session: { id: 'session' }, job };
      await act(async () => complete(Response.json(result)));
      await waitFor(() => expect(client.isMutating()).toBe(0));
      await waitFor(() =>
        expect(screen.queryByRole('button', { name: pending })).toBeNull(),
      );
      expect(screen.queryByRole('button', { name: other })).toBeNull();
      expect(fetch).toHaveBeenCalledTimes(1);
    },
  );
  it('persists only the visual preference and keeps the current route and evidence', async () => {
    const { user, router } = renderWorkspace('/incidents?ref=OW-0001');
    const heading = await screen.findByRole('heading', {
      name: 'Slow API response',
    });
    await user.click(
      screen.getByRole('button', { name: 'Switch to dark mode' }),
    );
    expect(document.documentElement).toHaveClass('dark');
    expect(localStorage.getItem('opswatch-theme')).toBe('dark');
    await user.click(
      screen.getByRole('button', { name: 'Switch to light mode' }),
    );
    expect(document.documentElement).not.toHaveClass('dark');
    expect(localStorage.getItem('opswatch-theme')).toBe('light');
    expect(router.state.location.search).toEqual({ ref: 'OW-0001' });
    expect(heading).toBeInTheDocument();
  });
  it('moves focus to the page after choosing a mobile destination', async () => {
    vi.stubGlobal('innerWidth', 390);
    const { user, router } = renderWorkspace('/projects');
    await user.click(await screen.findByRole('button', { name: 'Open menu' }));
    await user.click(await screen.findByRole('link', { name: 'Incidents' }));
    await waitFor(() =>
      expect(router.state.location.pathname).toBe('/incidents'),
    );
    expect(screen.queryByRole('navigation')).toBeNull();
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });
  it('allows the mobile navigation to be dismissed with Escape', async () => {
    vi.stubGlobal('innerWidth', 390);
    const { user } = renderWorkspace('/projects');
    const toggle = await screen.findByRole('button', { name: 'Open menu' });
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    const nav = screen.getByRole('navigation', { name: 'Main navigation' });
    expect(within(nav).getAllByRole('link')).toHaveLength(9);
    expect(within(nav).getByRole('link', { name: 'Agent reviews' })).toHaveAttribute(
      'href',
      '/reviews',
    );
    expect(nav).toContainElement(document.activeElement as HTMLElement);
    expect(within(nav).getByRole('link', { name: 'Projects' })).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await waitFor(() => expect(toggle).toHaveFocus());
  });
  it('waits for the sheet to release the background before restoring keyboard focus', async () => {
    vi.stubGlobal('innerWidth', 390);
    const { user } = renderWorkspace('/projects');
    const toggle = await screen.findByRole('button', { name: 'Open menu' });
    await user.click(toggle);
    const background = toggle.closest('[aria-hidden="true"]')!;
    background.setAttribute('inert', '');
    const focus = vi.spyOn(toggle, 'focus');
    await user.keyboard('{Escape}');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(focus).not.toHaveBeenCalled();
    background.removeAttribute('inert');
    await waitFor(() => expect(toggle).toHaveFocus());
    expect(focus).toHaveBeenCalledTimes(1);
  });
  it('keeps collection gaps separate from recorded health and reports stale workers explicitly', async () => {
    const data = snapshotFixture();
    data.repair_worker = {
      status: 'stale',
      last_cycle: data.generated_at - 240,
    };
    data.incidents = [
      data.incidents[0],
      ...['OW-0002', 'OW-0003'].map((ref) => ({
        ...data.incidents[0],
        ref,
        kind: 'monitoring',
        target: 'web',
      })),
    ];
    const { client } = renderWorkspace('/incidents', data);
    const panel = await screen.findByRole('region', {
      name: 'Monitoring summary',
    });
    expect(panel).toHaveTextContent('1 collection gap · Store web');
    expect(panel).toHaveTextContent('1 healthy');
    expect(panel).toHaveTextContent('Heartbeat stale');
    expect(screen.getByText(/Worker offline or unverified/)).toBeVisible();
    act(() => {
      client.setQueryData(['snapshot'], {
        ...data,
        monitor: { status: 'stale', last_cycle: data.generated_at },
      });
    });
    await waitFor(() => expect(panel).toHaveTextContent('2 unverified'));
    expect(panel).toHaveTextContent('0 healthy');
    expect(panel).toHaveTextContent('Current coverage unverified');
    expect(panel).not.toHaveTextContent('Heartbeat stale');
    expect(screen.queryByRole('button', { name: 'Start fix' })).toBeNull();
    expect(
      screen.getByText(/Fresh monitor readings are required/),
    ).toBeVisible();
    expect(screen.getByText('<script>unsafe</script>')).toBeVisible();
  });
  it('keeps search, focus and queue position when the browser returns from the incident URL', async () => {
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() =>
        Object.assign(new EventTarget(), { matches: true }),
      ),
    );
    const { user, router } = renderWorkspace();
    const search = await screen.findByRole('searchbox', {
      name: 'Search incidents',
    });
    await user.type(search, 'store');
    const list = screen.getByRole('region', { name: 'Incident list' });
    list.scrollTop = 54;
    const row = screen.getByRole('button', {
      name: 'View Store API incident OW-0001',
    });
    await user.click(row);
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ ref: 'OW-0001' }),
    );
    expect(
      screen.getByRole('heading', { name: 'Slow API response' }),
    ).toHaveFocus();
    act(() => router.history.back());
    await waitFor(() => expect(row).toHaveFocus());
    expect(search).toHaveValue('store');
    expect(list.scrollTop).toBe(54);
    expect(router.state.location.search).toEqual({});
  });
  it('preserves the queue behind a deep link and requires the user to start work', async () => {
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    const { user, router } = renderWorkspace('/incidents?ref=OW-0001');
    await user.click(
      await screen.findByRole('button', { name: 'Back to incidents' }),
    );
    await waitFor(() => expect(router.state.location.search).toEqual({}));
    await user.click(screen.getByRole('radio', { name: 'History' }));
    await user.click(
      screen.getByRole('button', { name: 'View Store API incident OW-0001' }),
    );
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ ref: 'OW-0001' }),
    );
    expect(screen.getByRole('button', { name: 'Start fix' })).toBeEnabled();
    expect(screen.getByText(/Opens a draft PR for review/)).toBeVisible();
    expect(fetch).not.toHaveBeenCalled();
  });
  it('keeps active jobs and missing evidence from offering competing actions', async () => {
    const data = snapshotFixture();
    data.investigations = [
      {
        id: 'J-001',
        session_id: 'session',
        incident: 'OW-0001',
        status: 'running',
        updated: data.generated_at,
        summary: '',
      },
    ];
    const { client } = renderWorkspace('/incidents', data);
    expect(
      await screen.findByRole('link', { name: 'Open investigation' }),
    ).toHaveAttribute('href', '/studio?session=session');
    expect(screen.queryByRole('button', { name: 'Start fix' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Investigate/ })).toBeNull();
    act(() => {
      client.setQueryData(['snapshot'], {
        ...data,
        investigations: [],
        incidents: [{ ...data.incidents[0], evidence: {} }],
      });
    });
    expect(
      await screen.findByText(/The original failure was not retained/),
    ).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Start fix' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Investigate/ })).toBeNull();
  });
});
