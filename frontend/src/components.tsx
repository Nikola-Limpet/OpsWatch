import {
  Avatar as ServiceAvatar,
  AvatarFallback,
  AvatarImage,
} from '@/components/ui/avatar';
import { Badge as StatusBadge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Empty as EmptyState,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
  EmptyDescription,
} from '@/components/ui/empty';
import { useEffect, useId, useRef } from 'react';
import type { ReactNode } from 'react';
import { ExternalLink, X } from 'lucide-react';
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
export function timestamp(value: number | null | undefined, timezone?: string) {
  if (!value) return 'No recorded check';
  try {
    return new Intl.DateTimeFormat(undefined, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      timeZone: timezone,
    }).format(new Date(value * 1000));
  } catch {
    return new Date(value * 1000).toLocaleString();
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
}: {
  title: string;
  children: ReactNode;
  mascot?: MascotPose;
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
  return item.status === 'resolved'
    ? ['application error', 'security'].includes(item.kind)
      ? 'quiet'
      : 'resolved'
    : item.severity;
}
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
  if (job?.status === 'coding' && job.reviews?.length)
    label = 'Addressing review findings';
  if (job?.status === 'blocked' && job.blocked_phase) {
    const blocked = states[job.blocked_phase];
    if (blocked) phase = blocked[2];
    if (job.blocked_phase === 'validating') label = 'Validation failed';
    else if (job.blocked_phase === 'coding') label = 'Investigation blocked';
    else if (job.blocked_phase === 'preparing')
      label = 'Workspace setup failed';
    else if (job.blocked_phase === 'reviewing') label = 'Review blocked';
    else if (job.blocked_phase === 'publishing') label = 'Publication blocked';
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
            {index < status.phase ? '✓' : index + 1}
          </span>
          <span>{label}</span>
        </li>
      ))}
    </ol>
  );
}
export function Dialog({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose(): void;
  children: ReactNode;
}) {
  const id = useId();
  const ref = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const dialog = ref.current;
    if (dialog && !dialog.open) {
      if (dialog.showModal) dialog.showModal();
      else dialog.setAttribute('open', '');
    }
    close.current?.focus();
    return () => previous?.focus();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-labelledby={id}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="dialog-top">
        <span className="eyebrow">Recorded evidence</span>
        <Button
          ref={close}
          variant="ghost"
          size="icon-lg"
          onClick={onClose}
          aria-label="Close details"
        >
          <X aria-hidden="true" />
        </Button>
      </div>
      <h2 id={id} className="dialog-title">
        {title}
      </h2>
      {children}
    </dialog>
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
  return (
    <Dialog title={service.name} onClose={onClose}>
      <div className="evidence-service-heading">
        <Badge
          status={serviceHealth(
            service,
            !failed && snapshot.monitor.status === 'running',
          )}
        />
        <p className="muted">
          {service.provider} · {service.environment} · Last checked{' '}
          {timestamp(service.checked, snapshot.timezone)}
        </p>
        <External href={service.url}>Open app</External>
      </div>
      {incidents.length ? (
        <section className="detail-section">
          <h3>Open incidents</h3>
          {incidents.map((item) => (
            <a
              key={item.ref}
              className="evidence-incident-link"
              href={`/incidents?ref=${encodeURIComponent(item.ref)}`}
            >
              <span className="mono">{item.ref}</span> {item.title}
              <ExternalLink size={14} />
            </a>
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
            <details>
              <summary>
                {check.kind} · {timestamp(check.checked, snapshot.timezone)} ·
                Show evidence
              </summary>
              <pre>{JSON.stringify(check.evidence, null, 2)}</pre>
            </details>
          </article>
        ))}
        {!service.checks.length ? (
          <Empty title="No recorded checks">
            The monitor has no checks for this service in the current snapshot.
          </Empty>
        ) : null}
      </section>
    </Dialog>
  );
}
