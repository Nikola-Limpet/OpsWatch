import {
  Avatar as ServiceAvatar,
  AvatarFallback,
  AvatarImage,
} from '@/components/ui/avatar';
import { Badge as StatusBadge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Empty as EmptyState,
  EmptyContent,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
  EmptyDescription,
} from '@/components/ui/empty';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { useState } from 'react';
import type { ReactNode } from 'react';
import { ArrowRight, Check, ExternalLink } from 'lucide-react';
import { AppLink } from './components/app-link';
import { CodeBlock } from './components/code-block';
import { Disclosure } from './components/disclosure';
import { Mascot, type MascotPose } from './brand';
import { workActive } from './features/monitoring/work-status';
import type { Health, Incident, Repair, Service, Snapshot } from './types';

export function number(value: number, digits = 0) {
  return new Intl.NumberFormat(undefined, {
    maximumFractionDigits: digits,
  }).format(value);
}
export function age(value: number | null | undefined) {
  if (!value) return 'Not checked';
  const elapsed = Math.max(0, Date.now() / 1000 - value);
  if (elapsed < 10) return 'Just now';
  if (elapsed < 60) return `${Math.floor(elapsed)}s ago`;
  if (elapsed < 3600) return `${Math.floor(elapsed / 60)}m ago`;
  if (elapsed < 86400) return `${Math.floor(elapsed / 3600)}h ago`;
  return `${Math.floor(elapsed / 86400)}d ago`;
}
export function timestamp(
  value: number | null | undefined,
  timezone?: string,
  { seconds = true, missing = 'No recorded check' } = {},
) {
  if (!value) return missing;
  const date = new Date(value * 1000);
  try {
    const year = new Intl.DateTimeFormat(undefined, {
      year: 'numeric',
      timeZone: timezone,
    });
    return new Intl.DateTimeFormat(undefined, {
      // A saved report or an old incident can outlive the current year.
      year:
        year.format(date) === year.format(new Date()) ? undefined : 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      second: seconds ? '2-digit' : undefined,
      timeZone: timezone,
    }).format(date);
  } catch {
    return date.toLocaleString();
  }
}
const labels: Record<Health, string> = {
  healthy: 'Healthy',
  warning: 'Warning',
  critical: 'Critical',
  unknown: 'Unverified',
  stale: 'Stale',
  resolved: 'Recovered',
  quiet: 'Quiet',
  disabled: 'Disabled',
};
export function Badge({ status, label }: { status?: string; label?: string }) {
  const known =
    status && Object.hasOwn(labels, status) ? (status as Health) : 'unknown';
  return (
    <StatusBadge
      variant="outline"
      data-status={known === 'unknown' && !label ? 'unverified' : known}
    >
      <span className="dot" aria-hidden="true" />
      {label || labels[known]}
    </StatusBadge>
  );
}
export function Empty({
  title,
  children,
  mascot,
  action,
}: {
  title: string;
  children: ReactNode;
  mascot?: MascotPose;
  /** The next useful step, when there is one. */
  action?: ReactNode;
}) {
  return (
    <EmptyState>
      <EmptyHeader>
        {mascot ? (
          <EmptyMedia>
            <Mascot pose={mascot} size={88} />
          </EmptyMedia>
        ) : null}
        <EmptyTitle>{title}</EmptyTitle>
        <EmptyDescription>{children}</EmptyDescription>
      </EmptyHeader>
      {action ? <EmptyContent>{action}</EmptyContent> : null}
    </EmptyState>
  );
}
export function safeURL(value?: string | null) {
  try {
    const url = new URL(value || '');
    return ['http:', 'https:'].includes(url.protocol) &&
      !url.username &&
      !url.password
      ? url.href
      : null;
  } catch {
    return null;
  }
}
export function External({
  href,
  children,
  primary = false,
}: {
  href?: string | null;
  children: ReactNode;
  primary?: boolean;
}) {
  const safe = safeURL(href);
  return safe ? (
    <Button asChild variant={primary ? 'default' : 'outline'}>
      <a href={safe} target="_blank" rel="noopener noreferrer">
        {children}
        <ExternalLink data-icon="inline-end" aria-hidden="true" />
      </a>
    </Button>
  ) : null;
}
export function Avatar({ service }: { service: Service }) {
  const local = service.favicon?.startsWith('/favicons/');
  return (
    <ServiceAvatar aria-hidden="true">
      {local ? (
        <AvatarImage
          src={service.favicon || undefined}
          alt=""
          decoding="async"
        />
      ) : null}
      <AvatarFallback>{service.name.slice(0, 2).toUpperCase()}</AvatarFallback>
    </ServiceAvatar>
  );
}
export function serviceHealth(service: Service, fresh: boolean): Health {
  if (service.enabled === false) return 'disabled';
  return fresh ? service.status : 'stale';
}

export function incidentState(item: Incident): Health {
  if (item.status !== 'resolved') return item.severity;
  if (['application error', 'security'].includes(item.kind)) return 'quiet';
  const recovery = item.evidence?.recovery;
  if (
    item.kind === 'query performance' &&
    recovery && typeof recovery === 'object' &&
    'sample_status' in recovery && recovery.sample_status === 'no_recent_sample'
  ) return 'quiet';
  return 'resolved';
}

const blockedPhaseLabels = new Map([
  ['preparing', 'Workspace setup failed'],
  ['coding', 'Investigation blocked'],
  ['validating', 'Validation failed'],
  ['reviewing', 'Review blocked'],
  ['publishing', 'Publication blocked'],
]);

export function jobPresentation(job?: Repair) {
  // Older published jobs never went through a review. Do not mark that step as passed.
  const hasReview = Boolean(
    job?.reviews?.length ||
    job?.review_round ||
    job?.status === 'reviewing' ||
    job?.blocked_phase === 'reviewing' ||
    job?.interrupted_phase === 'reviewing' ||
    (job &&
      ['queued', 'preparing', 'coding', 'validating'].includes(job.status)),
  );
  const publication = hasReview ? 4 : 3;
  const states: Record<string, [string, Health, number]> = {
    queued: ['Queued', 'unknown', 0],
    preparing: ['Preparing workspace', 'unknown', 0],
    coding: ['Investigating & fixing', 'unknown', 1],
    validating: ['Running checks', 'unknown', 2],
    reviewing: ['Reviewing code', 'unknown', 3],
    publishing: ['Preparing PR', 'unknown', publication],
    pr_open: ['PR ready', 'healthy', publication],
    closed: ['PR closed', 'unknown', publication + 1],
    merged: ['PR merged', 'healthy', publication + 1],
    superseded: ['Covered by PR', 'healthy', publication],
    blocked: ['Fix blocked', 'warning', -1],
    interrupted: ['Interrupted', 'warning', -1],
    cancelled: ['Cancelled', 'unknown', -1],
    cancel_requested: ['Stopping fix', 'warning', -1],
  };
  let [label, tone, phase] = states[job?.status || ''] || [
    'Unknown status',
    'unknown',
    -1,
  ];
  if (job?.status === 'coding' && job.failed_check)
    label = 'Correcting failed check';
  else if (job?.status === 'coding' && job.reviews?.length)
    label = 'Addressing review findings';
  if (job?.status === 'blocked' && job.blocked_phase) {
    phase = states[job.blocked_phase]?.[2] ?? phase;
    label = blockedPhaseLabels.get(job.blocked_phase) ?? label;
  }
  if (job?.status === 'superseded')
    phase = states[job.blocked_phase || job.interrupted_phase || '']?.[2] ?? -1;
  if (job?.status === 'interrupted' && job.interrupted_phase)
    phase = states[job.interrupted_phase]?.[2] ?? -1;
  return { label, tone, phase, active: workActive(job), hasReview };
}
export function RepairProgress({ job }: { job: Repair }) {
  const status = jobPresentation(job);
  const steps = ['Workspace', 'Investigate & fix', 'Validate'];
  if (status.hasReview) steps.push('Code review');
  steps.push('Pull request');
  return (
    <ol className="repair-progress" aria-label="Repair progress">
      {steps.map((label, index) => (
        <li
          key={label}
          className={
            index < status.phase
              ? 'is-complete'
              : index === status.phase
                ? 'is-current'
                : ''
          }
          aria-current={index === status.phase ? 'step' : undefined}
        >
          <span className="step-number">
            {index < status.phase ? (
              <Check size={12} aria-hidden="true" />
            ) : (
              index + 1
            )}
          </span>
          <span>{label}</span>
          {index < status.phase ? (
            <span className="sr-only">Complete</span>
          ) : null}
        </li>
      ))}
    </ol>
  );
}
export function ServiceEvidence({
  service,
  snapshot,
  failed = false,
  onClose,
}: {
  service: Service;
  snapshot: Snapshot;
  failed?: boolean;
  onClose(): void;
}) {
  const incidents = snapshot.incidents.filter(
    (item) => item.target === service.id && item.status === 'open',
  );
  // Radix returns focus to a DialogTrigger. This dialog opens from page state.
  const [opener] = useState(() => document.activeElement);
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent
        className="flex max-h-[86dvh] flex-col sm:max-w-2xl"
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (opener instanceof HTMLElement) opener.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>{service.name}</DialogTitle>
          <DialogDescription>
            {service.provider} · {service.environment} · Last checked{' '}
            {timestamp(service.checked, snapshot.timezone)}
          </DialogDescription>
        </DialogHeader>
        <div className="evidence-body">
          <div className="evidence-service-heading">
            <Badge
              status={serviceHealth(
                service,
                !failed && snapshot.monitor.status === 'running',
              )}
            />
            <External href={service.url}>Open app</External>
          </div>
          {incidents.length ? (
            <section className="detail-section">
              <h3>Open incidents</h3>
              {incidents.map((item) => (
                <AppLink
                  key={item.ref}
                  className="evidence-incident-link"
                  href={`/incidents?ref=${encodeURIComponent(item.ref)}`}
                  onClick={onClose}
                >
                  <span className="mono">{item.ref}</span> {item.title}
                  <ArrowRight size={14} aria-hidden="true" />
                </AppLink>
              ))}
            </section>
          ) : null}
          <section className="detail-section">
            <h3>Recorded checks</h3>
            {snapshot.history_limited ? (
              <p className="muted">Some history is only available on the local dashboard.</p>
            ) : null}
            {service.checks.map((check, index) => (
              <article
                className="check-item"
                key={`${check.kind}-${check.key}-${index}`}
              >
                <div className="check-title">
                  <h3>{check.title}</h3>
                  <Badge
                    status={
                      failed || check.stale || snapshot.monitor.status !== 'running'
                        ? 'stale'
                        : check.healthy === null
                          ? 'unknown'
                          : check.healthy
                            ? 'healthy'
                            : 'warning'
                    }
                  />
                </div>
                <Disclosure
                  label={
                    <span>
                      {check.kind} ·{' '}
                      {timestamp(check.checked, snapshot.timezone)} · Show
                      evidence
                    </span>
                  }
                >
                  <CodeBlock
                    text={JSON.stringify(check.evidence, null, 2)}
                    label={`${check.title} evidence`}
                  />
                </Disclosure>
              </article>
            ))}
            {!service.checks.length ? (
              <Empty title="No recorded checks">
                The monitor has no checks for this service in the current snapshot.
              </Empty>
            ) : null}
          </section>
        </div>
      </DialogContent>
    </Dialog>
  );
}
