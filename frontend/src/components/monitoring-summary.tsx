import { Link } from '@tanstack/react-router';
import {
  AlertTriangle,
  ArrowRight,
  CircleHelp,
  ShieldCheck,
} from 'lucide-react';
import { Mascot } from '../brand';
import {
  age,
  jobPresentation,
  latestRepairs,
  repairBlocked,
  number,
} from '../components';
import type { Service, Snapshot } from '../types';
import { Alert, AlertDescription } from './ui/alert';
import { Badge } from './ui/badge';
import { Button } from './ui/button';

export function healthFor(data: Snapshot, failed: boolean) {
  const fresh = !failed && data.monitor.status === 'running';
  const gaps = new Set(
    data.incidents
      .filter((item) => item.status === 'open' && item.kind === 'monitoring')
      .map((item) => item.target),
  );
  const investigations = data.investigations ?? [];
  return {
    fresh,
    healthy: fresh ? data.summary.healthy : 0,
    attention: fresh ? data.summary.attention : 0,
    unknown: fresh ? data.summary.unknown : data.summary.total,
    gaps,
    active:
      data.repairs.filter((job) => jobPresentation(job).active).length +
      investigations.filter((job) => ['queued', 'running'].includes(job.status))
        .length,
    review: data.repairs.filter((job) => job.status === 'pr_open').length,
    blocked:
      [...latestRepairs(data.repairs).values()].filter(repairBlocked).length +
      investigations.filter((job) =>
        ['failed', 'interrupted'].includes(job.status),
      ).length,
    worker: fresh ? data.repair_worker?.status || 'unverified' : 'unverified',
  };
}

type Summary = ReturnType<typeof healthFor>;

export function orderedServices(services: Service[]) {
  const priority: Record<string, number> = {
    critical: 0,
    warning: 1,
    unknown: 2,
    stale: 2,
    healthy: 3,
  };
  return [...services].sort(
    (a, b) => (priority[a.status] ?? 4) - (priority[b.status] ?? 4),
  );
}

type SummaryProps = {
  readonly data: Snapshot;
  readonly health: Summary;
};

function Coverage({ data, health }: SummaryProps) {
  const { fresh, gaps } = health;
  if (!fresh) {
    return (
      <span>
        <CircleHelp size={14} aria-hidden="true" />
        Current coverage unverified
      </span>
    );
  }
  if (!gaps.size) {
    return (
      <span>
        <ShieldCheck size={14} aria-hidden="true" />
        No collection errors recorded
      </span>
    );
  }
  const firstGap =
    gaps.size === 1 ? data.services.find((s) => gaps.has(s.id)) : undefined;
  return (
    <span>
      <span className="dot warning" />
      {number(gaps.size)}{' '}
      {gaps.size === 1 ? 'collection gap' : 'collection gaps'}
      {firstGap ? ' · ' + firstGap.name : ''}
    </span>
  );
}

function workerPresentation(status: string) {
  switch (status) {
    case 'running':
      return { label: 'Online', pose: 'welcome' } as const;
    case 'stale':
      return { label: 'Heartbeat stale', pose: 'warning' } as const;
    case 'not_started':
      return { label: 'Not started', pose: 'disconnected' } as const;
    default:
      return { label: 'Unverified', pose: 'disconnected' } as const;
  }
}

function WorkerSummary({ data, health }: SummaryProps) {
  const { worker } = health;
  const heartbeat = data.repair_worker?.last_cycle;
  const { label, pose } = workerPresentation(worker);
  return (
    <Link to="/agents" className="health-item worker">
      <div>
        <h2>
          <span className="health-qualifier">Repair </span>worker
        </h2>
        <div className="health-values">
          <span>
            <span
              className={worker === 'running' ? 'dot healthy' : 'dot warning'}
            />
            {label}
          </span>
          {heartbeat ? <span>Heartbeat {age(heartbeat)}</span> : null}
          {health.active > 0 ? <span>{health.active} active</span> : null}
          {health.review > 0 ? <span>{health.review} to review</span> : null}
          {health.blocked > 0 ? <span>{health.blocked} blocked</span> : null}
        </div>
      </div>
      <Mascot pose={pose} size={40} />
    </Link>
  );
}

export function HealthStrip({
  data,
  health,
  showServices,
}: SummaryProps & { readonly showServices: boolean }) {
  const { fresh } = health;
  const visible = showServices
    ? orderedServices(data.services).slice(0, 6)
    : [];
  const remaining = data.services.length - visible.length;
  return (
    <section className="health-strip panel" aria-label="Monitoring summary">
      <div className="health-grid">
        <div className="health-item">
          <h2>
            <span className="health-qualifier">Observed </span>health
          </h2>
          <div className="health-values">
            <span>
              <span className="dot healthy" />
              {number(health.healthy)} healthy
            </span>
            <span>
              <span className="dot critical" />
              {number(health.attention)}{' '}
              {health.attention === 1 ? 'needs' : 'need'} attention
            </span>
            <span>
              <span className="dot warning" />
              {number(health.unknown)} unverified
            </span>
          </div>
        </div>
        <div className="health-item">
          <h2>Coverage</h2>
          <div className="health-values">
            <Coverage data={data} health={health} />
          </div>
        </div>
        <WorkerSummary data={data} health={health} />
      </div>
      {visible.length ? (
        <div className="service-strip">
          <h2>Services</h2>
          {visible.map((service) => {
            const status = fresh ? service.status : 'unknown';
            return (
              <Badge key={service.id} variant="outline" data-health={status}>
                <span className={`dot ${status}`} />
                <strong>{service.name}</strong>
                <span>{status === 'unknown' ? 'unverified' : status}</span>
              </Badge>
            );
          })}
          <Link to="/projects" className="text-link">
            {remaining > 0 ? (
              <span className="more-services">+{number(remaining)} more</span>
            ) : null}
            <span className={remaining > 0 ? 'all-services' : undefined}>
              All services
            </span>
            <ArrowRight size={13} aria-hidden="true" />
          </Link>
        </div>
      ) : null}
    </section>
  );
}

function noticeMessage(data: Snapshot, failed: boolean) {
  if (failed)
    return 'Connection lost. Showing the last received snapshot. Current service health is unverified.';
  if (data.monitor.status === 'not_started')
    return 'Waiting for monitor data. Run opswatch run to start collecting checks.';
  if (data.monitor.status !== 'running')
    return 'Monitor readings are stale. Check the local monitor before relying on these results.';
  if (!data.summary.total)
    return 'Enable services in Projects to begin monitoring.';
  return null;
}

export function HealthNotice({
  data,
  failed,
}: {
  readonly data: Snapshot;
  readonly failed: boolean;
}) {
  const message = noticeMessage(data, failed);
  if (!message) return null;
  return (
    <Alert role="status" className="health-notice">
      <AlertTriangle aria-hidden="true" />
      <AlertDescription>
        {message}
        {!failed && data.monitor.status === 'running' ? (
          <Button variant="outline" asChild>
            <Link to="/projects">Projects</Link>
          </Button>
        ) : null}
      </AlertDescription>
    </Alert>
  );
}
