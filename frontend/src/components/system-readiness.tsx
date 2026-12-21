import { ChevronsUpDown } from 'lucide-react';
import { useRef } from 'react';
import { age, Badge } from '../components';
import type { Snapshot } from '../types';
import { CopyableCode } from './copy-button';
import { Hint } from './hint';
import { Button } from './ui/button';
import {
  Popover,
  PopoverContent,
  PopoverDescription,
  PopoverHeader,
  PopoverTitle,
  PopoverTrigger,
} from './ui/popover';
import { useSidebar } from './ui/sidebar';

type State = 'running' | 'stale' | 'not_started' | 'unverified';

const states: Record<State, { status: string; label: string }> = {
  running: { status: 'healthy', label: 'Online' },
  stale: { status: 'warning', label: 'Heartbeat stale' },
  // Workers are optional. One that never ran is not a failure.
  not_started: { status: 'unknown', label: 'Not started' },
  unverified: { status: 'warning', label: 'Unverified' },
};

const processes = [
  { key: 'monitor', name: 'Monitor', command: 'opswatch run' },
  {
    key: 'repair_worker',
    name: 'Repair worker',
    command: 'opswatch repair-worker',
  },
  {
    key: 'review_worker',
    name: 'Review worker',
    command: 'opswatch review-worker',
  },
  {
    key: 'studio_worker',
    name: 'Studio worker',
    command: 'opswatch studio-worker',
  },
] as const;

function verificationNotice(monitor?: Snapshot['monitor']) {
  if (monitor?.verification_deferred === null) {
    return {
      label: 'Verification unavailable',
      detail: 'Check the monitor’s access to its data directory.',
    };
  }
  if (!monitor?.verification_deferred) return;
  const seconds = monitor.verification_delay_seconds ?? 0;
  const delay = seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m`;
  return {
    label: 'Verification delayed',
    detail: seconds
      ? `Deployment check pending for ${delay}. Check for a busy database.`
      : 'Check for a busy database.',
  };
}

/** Reads each process from the snapshot. A lost connection verifies nothing. */
export function readiness(data: Snapshot | undefined, failed: boolean) {
  const rows = processes.map((process) => {
    const recorded =
      process.key === 'review_worker'
        ? // An older monitor runs reviews inside the repair worker.
          (data?.review_worker ?? data?.repair_worker)
        : data?.[process.key];
    const state: State =
      !failed && recorded && Object.hasOwn(states, recorded.status)
        ? (recorded.status as State)
        : 'unverified';
    return { ...process, state, heartbeat: recorded?.last_cycle };
  });
  const [monitor, ...workers] = rows;
  const stale = workers.filter((row) => row.state === 'stale').length;
  const verification = verificationNotice(failed ? undefined : data?.monitor);
  const summary = (() => {
    if (failed) return { label: 'Dashboard disconnected', ready: false };
    if (!data) return { label: 'Connecting', ready: false };
    if (monitor.state === 'stale')
      return { label: 'Monitor data is stale', ready: false };
    if (monitor.state !== 'running')
      return { label: 'Monitor not started', ready: false };
    if (stale)
      return {
        label: `${stale} ${stale === 1 ? 'worker' : 'workers'} stale`,
        ready: false,
      };
    if (verification) return { label: verification.label, ready: false };
    return {
      label: workers.every((row) => row.state === 'running')
        ? 'All systems online'
        : 'Local monitor online',
      ready: true,
    };
  })();
  return { ...summary, rows, verification };
}

/** One status for the whole installation, with each process behind it. */
export function SystemReadiness({
  data,
  failed,
}: {
  readonly data?: Snapshot;
  readonly failed: boolean;
}) {
  const { state, isMobile } = useSidebar();
  const { label, ready, rows, verification } = readiness(data, failed);
  const cycle = data?.monitor.last_cycle;
  const rail = state === 'collapsed' && !isMobile;
  const panel = useRef<HTMLDivElement>(null);
  return (
    <Popover>
      <Hint label={rail ? label : undefined}>
        <PopoverTrigger asChild>
          <Button variant="ghost" className="readiness-trigger">
            <span
              className={ready ? 'dot healthy' : 'dot warning'}
              aria-hidden="true"
            />
            <span className="readiness-label">
              <span className="sr-only">System readiness</span>
              <strong>{label}</strong>
              <span>
                {cycle
                  ? `Last cycle ${age(cycle)}`
                  : 'Waiting for the first cycle'}
              </span>
            </span>
            <ChevronsUpDown aria-hidden="true" />
          </Button>
        </PopoverTrigger>
      </Hint>
      <PopoverContent
        ref={panel}
        onOpenAutoFocus={(event) => {
          // Start at the status summary. Focusing Copy would open its tooltip and consume Escape.
          event.preventDefault();
          panel.current?.focus();
        }}
        side={isMobile ? 'top' : 'right'}
        align="end"
        sideOffset={8}
        collisionPadding={12}
        className="readiness"
        aria-label="System readiness"
      >
        <PopoverHeader>
          <PopoverTitle>System readiness</PopoverTitle>
          <PopoverDescription>
            {failed
              ? 'Connection lost. These are the last recorded heartbeats.'
              : 'Local processes and their latest heartbeats.'}
          </PopoverDescription>
        </PopoverHeader>
        <ul>
          {rows.map((row) => (
            <li key={row.key}>
              <div>
                <strong>{row.name}</strong>
                <Badge {...states[row.state]} />
              </div>
              <p>
                {row.heartbeat
                  ? `Last heartbeat ${age(row.heartbeat)}`
                  : 'No heartbeat recorded'}
              </p>
              {row.key === 'monitor' && verification ? (
                <p>
                  <output>
                    <strong>{verification.label}.</strong> {verification.detail}
                  </output>
                </p>
              ) : null}
              {!failed && ['stale', 'not_started'].includes(row.state) ? (
                <p>
                  {row.state === 'stale' ? 'Check it, or restart ' : 'Start '}
                  with{' '}
                  <CopyableCode
                    text={row.command}
                    label={`Copy ${row.name.toLowerCase()} command`}
                  />
                </p>
              ) : null}
            </li>
          ))}
        </ul>
      </PopoverContent>
    </Popover>
  );
}
