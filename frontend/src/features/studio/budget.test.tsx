import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it } from 'vitest';
import { WorkerState } from './components';

it('distinguishes the hourly budget wait from an offline worker', () => {
  render(<WorkerState worker={{status:'running',last_cycle:100,active_job_id:null,queued:2,budget:{limit:6,used:6,available:0,next_available_at:13500}}} />);
  expect(screen.getByText(/6\/6 hourly runs used/)).toBeVisible();
  expect(screen.getByText(/Worker online/)).toBeVisible();
});

it('keeps the queue and limits in compact headers with expandable recovery details', async () => {
  const user = userEvent.setup();
  render(<WorkerState compact worker={{
    status: 'stale', last_cycle: 100, active_job_id: null, queued: 124,
    settings_invalid: true, budget: {limit: 6, used: 6, available: 0, next_available_at: 13500},
  }} />);
  for (const text of ['Worker heartbeat stale', '124 queued', 'Hourly limit reached', 'Needs attention']) {
    expect(screen.getByText(text)).toBeVisible();
  }
  expect(screen.getByText(/Last heartbeat/)).not.toBeVisible();
  await user.click(screen.getByText('Worker heartbeat stale'));
  expect(screen.getByText(/Last heartbeat/)).toBeVisible();
  expect(screen.getByText(/Next slot/)).toBeVisible();
  expect(screen.getByText(/Check the local configuration/)).toBeVisible();
});
