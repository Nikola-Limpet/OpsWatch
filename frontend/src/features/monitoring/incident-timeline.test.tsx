import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { TooltipProvider } from '@/components/ui/tooltip';
import { snapshotFixture } from '../../test/fixtures';
import type { IncidentTimeline, Snapshot } from '../../types';
import { IncidentsPage } from './incidents';
import { RepairsPage } from './repairs';

function mount(page: React.ReactNode, data: Snapshot) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
  client.setQueryData(['snapshot'], data);
  return render(
    <QueryClientProvider client={client}>
      <TooltipProvider>{page}</TooltipProvider>
    </QueryClientProvider>,
  );
}

const SHA_REVIEWED = '2'.repeat(40);
const SHA_MERGED = '3'.repeat(40);
const SHA_WORKING = '0'.repeat(40);

function baseTimeline(overrides: Partial<IncidentTimeline> = {}): IncidentTimeline {
  return {
    target: 'api',
    environment: 'production',
    incident_ref: 'OW-0001',
    repair_ref: 'RF-0001',
    reviewed_commit: SHA_REVIEWED,
    merge_commit: SHA_MERGED,
    provider_revision: {
      deployment_id: 'dep-old',
      commit_sha: '1'.repeat(40),
      state: 'SUCCESS',
      deployed_at: 1_792_999_500,
    },
    status: 'awaiting_deployment',
    label: 'Awaiting deployment',
    summary: 'Awaiting deployment — production is still serving pre-merge revision dep-old (11111111).',
    manual_verification_required: false,
    verified_at: null,
    last_known_working_revision: null,
    recurrence: null,
    steps: [
      {
        key: 'incident',
        title: 'Incident recorded',
        status: 'warning',
        label: 'Open',
        detail: 'OW-0001 · availability in production',
        at: 1_793_000_000,
        identifiers: { incident_ref: 'OW-0001', target: 'api', environment: 'production' },
      },
      {
        key: 'patch',
        title: 'Checked patch',
        status: 'passed',
        label: 'Validated & reviewed',
        detail: '1 required check passed · 2 independent code reviews passed',
        at: 1_793_000_050,
        identifiers: { repair_ref: 'RF-0001', reviewed_commit: SHA_REVIEWED },
      },
      {
        key: 'pr',
        title: 'Merged PR',
        status: 'passed',
        label: 'Merged',
        detail: 'Merged pull request (33333333).',
        at: 1_793_000_100,
        identifiers: { pr_url: 'https://github.com/owner/api/pull/42', merge_commit: SHA_MERGED },
      },
      {
        key: 'deployment',
        title: 'Deployment',
        status: 'awaiting_deployment',
        label: 'Awaiting deployment',
        detail: 'Production is still serving pre-merge revision dep-old (11111111).',
        at: 1_792_999_500,
        identifiers: { deployment_id: 'dep-old', commit_sha: '1'.repeat(40) },
      },
      {
        key: 'verification',
        title: 'Production verification',
        status: 'pending',
        label: 'Waiting for rollout',
        detail: 'Waiting for a matching deployment before verifying probes and source coverage.',
        at: null,
      },
    ],
    ...overrides,
  };
}

describe('Single incident timeline', () => {
  it('renders awaiting deployment with target, environment, refs, commits, and provider revision', () => {
    const data = snapshotFixture();
    data.incidents[0].timeline = baseTimeline();
    data.repairs = [
      {
        id: 'RF-0001',
        incident: 'OW-0001',
        status: 'merged',
        commit_sha: SHA_REVIEWED,
        merge_commit_sha: SHA_MERGED,
        pr_url: 'https://github.com/owner/api/pull/42',
        updated: 1_793_000_100,
        verification: {
          status: 'awaiting_deployment',
          label: 'Awaiting deployment',
          summary: 'Production is still serving pre-merge revision dep-old.',
          environment: 'production',
          manual_verification_required: false,
        },
      },
    ];
    mount(<IncidentsPage />, data);
    const section = screen.getByRole('region', { name: 'Incident timeline' });
    expect(within(section).getAllByText('Awaiting deployment').length).toBeGreaterThan(0);
    expect(within(section).getAllByText('22222222').length).toBeGreaterThan(0);
    expect(within(section).getAllByText('33333333').length).toBeGreaterThan(0);
    expect(within(section).getAllByText('dep-old').length).toBeGreaterThan(0);
    expect(within(section).getByRole('list', { name: 'Incident verification timeline' })).toBeVisible();
    expect(within(section).getByRole('link', { name: /#42/ })).toHaveAttribute(
      'href',
      'https://github.com/owner/api/pull/42',
    );
  });

  it('shows manual verification notice for quiet log streams and never renders verified confirmation', () => {
    const data = snapshotFixture();
    data.incidents[0].timeline = baseTimeline({
      status: 'manual_verification_required',
      label: 'Needs manual verification',
      manual_verification_required: true,
      summary: 'Deployment dep-fix (33333333) is live, but the failing operation still needs manual verification.',
    });
    mount(<IncidentsPage />, data);
    const section = screen.getByRole('region', { name: 'Incident timeline' });
    expect(within(section).getByText('Needs manual verification')).toBeVisible();
    expect(
      within(section).getByText(/A quiet log stream alone cannot confirm/),
    ).toBeVisible();
    expect(
      within(section).queryByText(/confirmed recovery/i),
    ).not.toBeInTheDocument();
  });

  it.each([
    ['unknown', 'Deployment link unknown'],
    ['rolled_back', 'Rolled back'],
    ['coverage_incomplete', 'Incomplete coverage'],
    ['monitor_stopped', 'Monitor stopped'],
    ['probe_failed', 'Probe failed'],
    ['verified', 'Verified recovery'],
  ])('displays %s verification state with exclusive recovery confirmation', (status, label) => {
    const data = snapshotFixture();
    data.incidents[0].timeline = baseTimeline({
      status,
      label,
      verified_at: status === 'verified' ? 1_793_000_200 : null,
      provider_revision: status === 'unknown' ? null : baseTimeline().provider_revision,
    });
    mount(<IncidentsPage />, data);
    const section = screen.getByRole('region', { name: 'Incident timeline' });
    expect(within(section).getByText(label)).toBeVisible();
    if (status === 'unknown')
      expect(within(section).getByText('Provider link unavailable')).toBeVisible();
    if (status === 'verified') {
      expect(
        within(section).getByText(
          /Deployment revision, fresh probes, and source coverage confirmed recovery/,
        ),
      ).toBeVisible();
    } else {
      expect(
        within(section).queryByText(
          /Deployment revision, fresh probes, and source coverage confirmed recovery/,
        ),
      ).not.toBeInTheDocument();
    }
  });

  it('links recurring failures to the earlier attempt, shows last working revision, and lets owner jump to it', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.incidents = [
      {
        ...data.incidents[0],
        ref: 'OW-0002',
        title: 'API returning 503 again',
        status: 'open',
        severity: 'critical',
        timeline: baseTimeline({
          incident_ref: 'OW-0002',
          prior_incident_ref: 'OW-0001',
          status: 'recurred',
          label: 'Failure recurred',
          verified_at: 1_793_000_150,
          last_known_working_revision: {
            deployment_id: 'dep-fix',
            commit_sha: SHA_WORKING,
            observed_at: 1_793_000_150,
          },
          recurrence: {
            incident_ref: 'OW-0002',
            prior_incident_ref: 'OW-0001',
            prior_repair_ref: 'RF-0001',
            detected_at: 1_793_000_300,
            after_verified_recovery: true,
            auto_repair_paused: true,
            last_known_working_revision: {
              deployment_id: 'dep-fix',
              commit_sha: SHA_WORKING,
              observed_at: 1_793_000_150,
            },
          },
        }),
      },
      {
        ...data.incidents[0],
        ref: 'OW-0001',
        title: 'Original API 503',
        status: 'resolved',
      },
    ];
    mount(<IncidentsPage />, data);
    const section = screen.getByRole('region', { name: 'Incident timeline' });
    expect(within(section).getByText(/Failure recurred after verified recovery/)).toBeVisible();
    expect(within(section).getByText(/Last known working revision/)).toBeVisible();
    expect(within(section).getByText('dep-fix')).toBeVisible();
    expect(within(section).getByText(/Duplicate automatic repair attempts are paused/)).toBeVisible();

    await user.click(within(section).getByRole('button', { name: 'Open linked incident OW-0001' }));
    expect(await screen.findByRole('heading', { name: 'Original API 503' })).toBeVisible();
  });

  it('labels health-only working revisions as observed and falls back to nested prior_incident_ref', async () => {
    const user = userEvent.setup();
    const data = snapshotFixture();
    data.incidents = [
      {
        ...data.incidents[0],
        ref: 'OW-0002',
        title: 'API returning 503 again',
        status: 'open',
        timeline: baseTimeline({
          incident_ref: 'OW-0002',
          prior_incident_ref: null,
          status: 'recurred',
          label: 'Failure recurred',
          recurrence: {
            incident_ref: 'OW-0002',
            prior_incident_ref: 'OW-0001',
            prior_repair_ref: 'RF-0001',
            detected_at: 1_793_000_300,
            after_verified_recovery: false,
            auto_repair_paused: true,
            last_known_working_revision: {
              deployment_id: 'dep-0',
              commit_sha: SHA_WORKING,
              source: 'healthy_checks',
              observed_at: 1_793_000_150,
            },
          },
        }),
      },
      {
        ...data.incidents[0],
        ref: 'OW-0001',
        title: 'Original API 503',
        status: 'resolved',
      },
    ];
    mount(<IncidentsPage />, data);
    const section = screen.getByRole('region', { name: 'Incident timeline' });
    expect(within(section).getByText(/· observed /)).toBeVisible();
    expect(within(section).queryByText(/· verified /)).not.toBeInTheDocument();
    await user.click(within(section).getByRole('button', { name: 'Open linked incident OW-0001' }));
    expect(await screen.findByRole('heading', { name: 'Original API 503' })).toBeVisible();
  });

  it('displays merge commit and deployment verification summary on Agent work repairs', () => {
    const data = snapshotFixture();
    data.repairs = [
      {
        id: 'RF-0001',
        incident: 'OW-0001',
        status: 'merged',
        commit_sha: SHA_REVIEWED,
        merge_commit_sha: SHA_MERGED,
        pr_url: 'https://github.com/owner/api/pull/42',
        updated: 1_793_000_100,
        verification: {
          status: 'rolled_back',
          label: 'Rolled back',
          summary: 'Matched deployment dep-fix was rolled back to dep-old.',
          environment: 'production',
          manual_verification_required: false,
          last_known_working_revision: {
            deployment_id: 'dep-0',
            commit_sha: SHA_WORKING,
          },
        },
      },
    ];
    mount(<RepairsPage />, data);
    expect(screen.getByText('33333333')).toBeVisible();
    expect(screen.getByText('Rolled back')).toBeVisible();
    expect(screen.getByText(/Matched deployment dep-fix was rolled back/)).toBeVisible();
    expect(screen.getByText('dep-0')).toBeVisible();
  });

  it('extracts the final PR number even when owner is pull and repository is numeric', () => {
    const data = snapshotFixture();
    data.incidents[0].timeline = baseTimeline({
      steps: [
        {
          key: 'pr',
          title: 'Merged PR',
          status: 'passed',
          label: 'Merged',
          detail: 'Merged pull request.',
          at: 1_793_000_050,
          identifiers: { pr_url: 'https://github.com/pull/123/pull/42' },
        },
      ],
    });
    mount(<IncidentsPage />, data);
    const link = screen.getByRole('link', { name: 'PR #42' });
    expect(link).toHaveAttribute('href', 'https://github.com/pull/123/pull/42');
    expect(screen.queryByRole('link', { name: 'PR #123' })).not.toBeInTheDocument();
  });
});
