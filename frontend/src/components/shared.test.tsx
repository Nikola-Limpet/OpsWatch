import { timestamp } from '../components';
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from '@tanstack/react-router';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { nextStepText } from '../features/monitoring/next-step';
import { useSearchParam } from '../lib/search-param';
import { keyed, severityTone } from '../severity';
import { AppLink } from './app-link';
import { CodeBlock } from './code-block';
import { CopyableCode, CopyButton } from './copy-button';
import { TooltipProvider } from './ui/tooltip';

function Tab() {
  return <output>Tab {useSearchParam('tab') ?? 'none'}</output>;
}

function routedApp(initial: string) {
  const root = createRootRoute({ component: () => <Outlet /> });
  const home = createRoute({
    getParentRoute: () => root,
    path: '/',
    component: () => (
      <AppLink href="/reviews?tab=security#scan">Open security</AppLink>
    ),
  });
  const reviews = createRoute({
    getParentRoute: () => root,
    path: '/reviews',
    component: Tab,
  });
  return createRouter({
    routeTree: root.addChildren([home, reviews]),
    history: createMemoryHistory({ initialEntries: [initial] }),
  });
}

describe('shared navigation', () => {
  it('moves between pages inside the router instead of loading a document', async () => {
    const router = routedApp('/');
    render(<RouterProvider router={router} />);
    const link = await screen.findByRole('link', { name: 'Open security' });
    expect(link).toHaveAttribute('href', '/reviews?tab=security#scan');
    await userEvent.click(link);
    expect(await screen.findByText('Tab security')).toBeVisible();
    expect(router.state.location.pathname).toBe('/reviews');
    expect(router.state.location.hash).toBe('scan');
  });

  it('keeps a plain link for a page rendered without a router', () => {
    render(<AppLink href="/incidents?ref=OW-0001">Incident</AppLink>);
    expect(screen.getByRole('link', { name: 'Incident' })).toHaveAttribute(
      'href',
      '/incidents?ref=OW-0001',
    );
  });

  it('follows one search parameter through router and browser history', async () => {
    const router = routedApp('/reviews?tab=reviews');
    const view = render(<RouterProvider router={router} />);
    expect(await screen.findByText('Tab reviews')).toBeVisible();
    await act(() =>
      router.navigate({ to: '/reviews', search: { tab: 'security' } }),
    );
    expect(screen.getByText('Tab security')).toBeVisible();
    view.unmount();

    window.history.replaceState({}, '', '/studio');
    render(<Tab />);
    expect(screen.getByText('Tab none')).toBeVisible();
    act(() => {
      window.history.pushState({}, '', '/studio?tab=saved');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    expect(screen.getByText('Tab saved')).toBeVisible();
  });
});

describe('copy actions', () => {
  it('copies the exact command and confirms it for assistive technology', async () => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, 'writeText');
    render(
      <TooltipProvider>
        <CopyableCode
          text="opswatch scans SC-0001"
          label="Copy scan command"
        />
      </TooltipProvider>,
    );
    expect(screen.getByText('opswatch scans SC-0001')).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Copy scan command' }));
    expect(write).toHaveBeenCalledWith('opswatch scans SC-0001');
    expect(screen.getByRole('status')).toHaveTextContent('Copied');
  });

  it('says when the clipboard refused and never claims success', async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(
      new Error('denied'),
    );
    render(
      <TooltipProvider>
        <CopyButton text="RF-0001" label="Copy repair ID">
          Copy ID
        </CopyButton>
      </TooltipProvider>,
    );
    await user.click(screen.getByRole('button', { name: 'Copy ID' }));
    expect(screen.getByRole('status')).toHaveTextContent(
      'Clipboard unavailable. Select the text to copy it.',
    );
    expect(screen.queryByText('Copied')).toBeNull();
  });

  it('keeps long code lines intact until wrapping is requested', async () => {
    const user = userEvent.setup();
    const sql = 'SELECT id, payload FROM events WHERE created_at > now()';
    const { container } = render(
      <TooltipProvider>
        <CodeBlock text={sql} label="query" />
      </TooltipProvider>,
    );
    const block = container.querySelector('.code-block');
    expect(container.querySelector('pre')).toHaveTextContent(sql);
    expect(container.querySelector('pre')).toHaveAttribute('tabindex', '0');
    expect(block).not.toHaveAttribute('data-wrap');
    const wrap = screen.getByRole('button', { name: 'Wrap query' });
    await user.click(wrap);
    expect(wrap).toHaveAttribute('aria-pressed', 'true');
    expect(block).toHaveAttribute('data-wrap', 'true');
    expect(screen.getByRole('button', { name: 'Copy query' })).toBeVisible();
  });
});

describe('shared wording and ranking', () => {
  it('gives each severity one tone everywhere findings are ranked', () => {
    expect(severityTone('Critical')).toBe('critical');
    expect(severityTone('high')).toBe('critical');
    expect(severityTone('MEDIUM')).toBe('warning');
    expect(severityTone('low')).toBe('unknown');
    expect(severityTone(undefined)).toBe('unknown');
  });

  it('numbers repeated rows so equal masked findings keep distinct keys', () => {
    const rows = keyed(['a', 'b', 'a'], (item) => item);
    expect(rows.map((row) => row.key)).toEqual(['1:a', '1:b', '2:a']);
    // The first copy keeps its key when a later duplicate disappears.
    expect(keyed(['a', 'b'], (item) => item)[0].key).toBe('1:a');
  });

  it('turns Telegram commands into the dashboard actions they start', () => {
    expect(nextStepText('Use /fix OW-0003 to open a draft PR.')).toBe(
      'Start a code repair to open a draft PR.',
    );
    expect(nextStepText('Send /diagnose for a second look.')).toBe(
      'Start an agent investigation for a second look.',
    );
    expect(nextStepText('Compare it with /incident OW-0003.')).toBe(
      'Compare it with incident evidence.',
    );
    expect(nextStepText(null)).toBe('Review the recorded evidence.');
  });
});

it('keeps URL paths intact when translating bare commands', () => {
  for (const quote of ['"', "'", '`']) {
    expect(nextStepText(quote + '/fix' + quote + '.')).toBe(quote + 'a code repair' + quote + '.');
    expect(nextStepText(quote + '/fix/details' + quote)).toBe(quote + '/fix/details' + quote);
  }
  expect(nextStepText('“Run /fix?” (Run /fix?)')).toBe(
    '“Start a code repair?” (Start a code repair?)',
  );
  expect(nextStepText('“/fix?x=1” (/fix/details)')).toBe('“/fix?x=1” (/fix/details)');
  expect(nextStepText('(“/fix”) (“/fix/details”)')).toBe('(“a code repair”) (“/fix/details”)');
  const longPath = '('.repeat(10000) + '/fix' + '?'.repeat(10000) + 'x=1';
  expect(nextStepText(longPath)).toBe(longPath);
  expect(nextStepText('[/fix] [/fix/details]')).toBe('[a code repair] [/fix/details]');
  expect(nextStepText('/fix OW-123,/diagnose OW-456;/incident OW-789.')).toBe(
    'a code repair,an agent investigation;incident evidence.',
  );
  expect(nextStepText('/fix OW-123,/diagnose/details')).toBe('/fix OW-123,/diagnose/details');
  expect(nextStepText('"/fix","/diagnose"')).toBe('"a code repair","an agent investigation"');
  expect(nextStepText('"/fix/details","/incident?x=1"')).toBe('"/fix/details","/incident?x=1"');
  expect(nextStepText('/fix,/diagnose')).toBe('a code repair,an agent investigation');
  expect(nextStepText('/fix/details,/diagnose /fix,/incident?x=1')).toBe(
    '/fix/details,/diagnose /fix,/incident?x=1',
  );
  expect(nextStepText('Run /fix?')).toBe('Start a code repair?');
  expect(nextStepText('(/fix)')).toBe('(a code repair)');
  expect(nextStepText('/fix/details /incident?x=1 /diagnose#section /fix')).toBe(
    '/fix/details /incident?x=1 /diagnose#section a code repair',
  );
  expect(nextStepText('See https://example.org/fix or /diagnose')).toBe(
    'See https://example.org/fix or an agent investigation',
  );
});

it('uses the configured year at the New Year boundary', () => {
  vi.useFakeTimers();
  try {
    vi.setSystemTime(new Date('2026-01-01T06:00:00Z'));
    const before = Date.parse('2026-01-01T04:00:00Z') / 1000;
    const year = new Intl.DateTimeFormat(undefined, { year: 'numeric', timeZone: 'UTC' });
    expect(timestamp(before, 'America/New_York')).toContain(year.format(Date.UTC(2025, 6)));
    expect(timestamp(before, 'UTC')).not.toContain(year.format(Date.UTC(2026, 6)));
    // Both timestamps share the UTC year but straddle midnight in New York.
    // The same comparison in the host timezone cannot satisfy both assertions.
    expect(timestamp(before, 'UTC')).not.toMatch(/202[56]/);
  } finally {
    vi.useRealTimers();
  }
});

it('keeps the latest copy failure when an earlier request resolves late', async () => {
  const user = userEvent.setup();
  let finish!: () => void;
  const first = new Promise<void>((resolve) => {
    finish = resolve;
  });
  vi.spyOn(navigator.clipboard, 'writeText')
    .mockReturnValueOnce(first)
    .mockRejectedValueOnce(new Error('denied'));
  render(
    <CopyButton text="abc" label="Copy">
      Copy
    </CopyButton>,
  );
  const button = screen.getByRole('button', { name: 'Copy' });
  await user.click(button);
  await user.click(button);
  await act(async () => {
    finish();
    await first;
  });
  expect(screen.getByRole('status')).toHaveTextContent('Clipboard unavailable');
});
