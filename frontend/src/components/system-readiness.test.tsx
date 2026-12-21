import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { snapshotFixture } from '../test/fixtures';
import type { Snapshot } from '../types';
import { readiness, SystemReadiness } from './system-readiness';
import { SidebarProvider } from './ui/sidebar';
import { TooltipProvider } from './ui/tooltip';

const now = Date.now() / 1000;
function data(overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    ...snapshotFixture(),
    monitor: { status: 'running', last_cycle: now },
    repair_worker: { status: 'running', last_cycle: now },
    review_worker: { status: 'running', last_cycle: now },
    studio_worker: { status: 'running', last_cycle: now },
    ...overrides,
  };
}

describe('system readiness', () => {
  it('summarizes the installation by its most urgent process', () => {
    expect(readiness(data(), false).label).toBe('All systems online');
    expect(readiness(undefined, false)).toMatchObject({
      label: 'Connecting',
      ready: false,
    });
    expect(readiness(data(), true)).toMatchObject({
      label: 'Dashboard disconnected',
      ready: false,
    });
    expect(
      readiness(data({ monitor: { status: 'stale', last_cycle: now } }), false)
        .label,
    ).toBe('Monitor data is stale');
    expect(
      readiness(
        data({
          repair_worker: { status: 'stale' },
          studio_worker: { status: 'stale' },
        }),
        false,
      ),
    ).toMatchObject({ label: '2 workers stale', ready: false });
    // Optional workers that never ran are not a failure.
    expect(
      readiness(
        data({ studio_worker: { status: 'not_started', last_cycle: null } }),
        false,
      ),
    ).toMatchObject({ label: 'Local monitor online', ready: true });
  });

  it('never verifies a process from a lost connection or a missing record', () => {
    const rows = readiness(data(), true).rows;
    expect(rows.every((row) => row.state === 'unverified')).toBe(true);
    const older = data({ review_worker: undefined, studio_worker: undefined });
    const states = Object.fromEntries(
      readiness(older, false).rows.map((row) => [row.key, row.state]),
    );
    // An older monitor runs reviews in the repair worker.
    expect(states).toMatchObject({
      review_worker: 'running',
      studio_worker: 'unverified',
    });
  });

  it('shows delayed verification separately from the live heartbeat and clears it on recovery', async () => {
    const user = userEvent.setup();
    function renderState(delay: number | null | undefined, failed = false) {
      const current = data();
      if (delay !== undefined) {
        current.monitor.verification_deferred = delay === null ? null : true;
        if (delay !== null) current.monitor.verification_delay_seconds = delay;
      }
      return (
        <SidebarProvider>
          <TooltipProvider>
            <SystemReadiness data={current} failed={failed} />
          </TooltipProvider>
        </SidebarProvider>
      );
    }
    const { rerender } = render(renderState(125));
    const trigger = screen.getByRole('button', { name: /System readiness/ });
    expect(trigger).toHaveTextContent('Verification delayed');
    await user.click(trigger);
    const panel = within(await screen.findByRole('dialog', { name: 'System readiness' }));
    expect(panel.getAllByRole('listitem')[0]).toHaveTextContent('Online');
    expect(panel.getByRole('status')).toHaveTextContent('Deployment check pending for 2m');
    rerender(renderState(0));
    expect(panel.getByRole('status')).toHaveTextContent('Check for a busy database');
    expect(panel.getByRole('status')).not.toHaveTextContent('0s');
    rerender(renderState(18));
    expect(panel.getByRole('status')).toHaveTextContent('pending for 18s');
    rerender(renderState(null));
    expect(trigger).toHaveTextContent('Verification unavailable');
    expect(panel.getByRole('status')).toHaveTextContent('access to its data directory');
    rerender(renderState(125, true));
    expect(trigger).toHaveTextContent('Dashboard disconnected');
    expect(panel.queryByRole('status')).toBeNull();
    rerender(renderState(undefined));
    expect(trigger).toHaveTextContent('All systems online');
    expect(panel.queryByRole('status')).toBeNull();
  });

  it('lists each heartbeat and the command that starts a missing worker', async () => {
    const user = userEvent.setup();
    render(
      <SidebarProvider>
        <TooltipProvider>
          <SystemReadiness
            data={data({
              review_worker: { status: 'stale', last_cycle: now - 600 },
              studio_worker: { status: 'not_started', last_cycle: null },
            })}
            failed={false}
          />
        </TooltipProvider>
      </SidebarProvider>,
    );
    const trigger = screen.getByRole('button', { name: /System readiness/ });
    expect(trigger).toHaveTextContent('1 worker stale');
    await user.click(trigger);
    const panel = await screen.findByRole('dialog', {
      name: 'System readiness',
    });
    expect(panel).toHaveFocus();
    const rows = within(panel).getAllByRole('listitem');
    expect(rows.map((row) => row.querySelector('strong')?.textContent)).toEqual(
      ['Monitor', 'Repair worker', 'Review worker', 'Studio worker'],
    );
    expect(rows[0]).toHaveTextContent('Online');
    expect(rows[2]).toHaveTextContent('Heartbeat stale');
    expect(rows[2]).toHaveTextContent('opswatch review-worker');
    expect(rows[3]).toHaveTextContent('No heartbeat recorded');
    expect(
      within(rows[3]).getByRole('button', {
        name: 'Copy studio worker command',
      }),
    ).toBeVisible();
    expect(rows[1]).not.toHaveTextContent('opswatch repair-worker');
    await user.keyboard('{Escape}');
    expect(panel).not.toBeInTheDocument();
  });
});
