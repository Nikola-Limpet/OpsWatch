import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import type { CodeReview, Incident, Repair } from '../../types';
import { jobPresentation } from '../../components';
import { repairNextStep } from './repair-next-step';
import { RepairOutcome } from './repair-outcome';

afterEach(cleanup);

const job: Repair = {
  id: 'RF-0012',
  incident: 'OW-0001',
  status: 'blocked',
  updated: 20,
};
const finding: CodeReview = {
  role: 'bugs',
  round: 1,
  verdict: 'changes_requested',
  summary: 'One issue',
  findings: ['app.py:1 Missing guard.'],
};
const incident = {
  ref: 'OW-0001',
  status: 'open',
  kind: 'application error',
  evidence: { message: 'TypeError' },
  repair: { available: true },
} as unknown as Incident;

describe('repair next step', () => {
  it('distinguishes an active correction from the first coding attempt', () => {
    const coding = { ...job, status: 'coding' };
    expect(jobPresentation(coding).label).toBe('Investigating & fixing');
    expect(jobPresentation({ ...coding, failed_check: 'Check 1 of 2' })).toMatchObject({
      active: true, label: 'Correcting failed check', phase: 1,
    });
    expect(jobPresentation({ ...coding, reviews: [finding] }).label).toBe('Addressing review findings');
  });

  it.each([
    [{ blocked_phase: 'preparing' }, /GitHub access/],
    [{ blocked_phase: 'preparing', failed_check: 'Setup 1 of 1' }, /setup command/],
    [{ blocked_phase: 'coding' }, /agent notes/],
    [{ blocked_phase: 'validating', failed_check: 'Check 1 of 1' }, /base branch/],
    [{ blocked_phase: 'validating' }, /saved worktree/],
    [{ blocked_phase: 'reviewing', reviews: [finding] }, /findings are valid/],
    [
      { blocked_phase: 'reviewing', reviews: [finding, { ...finding, role: 'quality', verdict: 'blocked' }] },
      /did not finish/,
    ],
    [{ blocked_phase: 'reviewing' }, /why the review stopped/],
    [{ status: 'coding', failed_check: 'Check 1 of 1' }, /correcting the failed check/],
    [{ status: 'coding', reviews: [finding] }, /addressing the findings/],
  ] as [Partial<Repair>, RegExp][])('explains %j', (change, expected) => {
    expect(repairNextStep({ ...job, ...change }, false)).toMatch(expected);
  });

  it.each([
    { retried_by: 'RF-0013' },
    { superseded_by: 'RF-0013' },
    { legacy_destination: true },
    { reviewable: false },
    { blocked_phase: 'publishing' },
    { status: 'interrupted', interrupted_phase: 'coding' },
    { status: 'queued' },
  ] as Partial<Repair>[])('leaves %j to its existing guidance', (change) => {
    expect(
      repairNextStep({ ...job, blocked_phase: 'coding', ...change }, true),
    ).toBeNull();
  });

  it('mentions another fix only when the server offers one', () => {
    const blocked = { ...job, blocked_phase: 'coding' };
    const view = render(<RepairOutcome job={blocked} incident={incident} />);
    expect(screen.getByText(/receives this outcome/)).toBeVisible();
    view.rerender(
      <RepairOutcome
        job={blocked}
        incident={{ ...incident, repair: { available: false } } as Incident}
      />,
    );
    expect(screen.queryByText(/receives this outcome/)).toBeNull();
    expect(screen.getByText(/agent notes/)).toBeVisible();
  });

  it('gives a reviewed retry its local command and history no next step', () => {
    const retry = { ...job, retry_of: 'RF-0011', reviewable: true, blocked_phase: 'coding' };
    const view = render(<RepairOutcome job={retry} incident={incident} />, {
      wrapper: TooltipProvider,
    });
    expect(
      screen.getByRole('button', { name: 'Copy retry command' }),
    ).toBeVisible();
    expect(screen.getByText(/retry-repair RF-0012/)).toBeVisible();
    expect(screen.queryByText(/receives this outcome/)).toBeNull();
    view.rerender(<RepairOutcome job={retry} current={false} />);
    expect(screen.queryByText(/Next step/)).toBeNull();
  });
});
