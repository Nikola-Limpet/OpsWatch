import { useState } from 'react';
import { Button } from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { age, Badge } from '../../components';
import { severityTone } from '../../severity';
import type { Health, RepositoryScan, Snapshot } from '../../types';
import { scanInProgress } from './work-status';

export const scanLevels = [
  'critical',
  'high',
  'medium',
  'low',
  'unknown',
] as const;
export const scanPhases: Record<RepositoryScan['status'], string> = {
  queued: 'Queued',
  preparing: 'Reading commit',
  scanning: 'Scanning',
  partial: 'Partial coverage',
  complete: 'Scan finished',
  failed: 'Scan failed',
  interrupted: 'Interrupted',
};

/** A finished scan is only good news when it found nothing. */
export function scanTone(scan: RepositoryScan): Health {
  if (scanInProgress(scan)) return 'unknown';
  if (scan.status !== 'complete') return 'warning';
  if (scan.by_severity?.critical || scan.by_severity?.high) return 'critical';
  if (scan.finding_count === undefined) return 'unknown';
  return scan.finding_count ? 'warning' : 'healthy';
}

export function SeverityCounts({ scan }: { readonly scan: RepositoryScan }) {
  if (
    scan.finding_count &&
    !scanLevels.some((level) => scan.by_severity?.[level])
  ) {
    return (
      <span>
        {scan.finding_count} {scan.finding_count === 1 ? 'finding' : 'findings'}
      </span>
    );
  }
  return scanLevels.map((level) => {
    const count = scan.by_severity?.[level];
    return count ? (
      <Badge
        key={level}
        status={severityTone(level)}
        label={`${count} ${level}`}
      />
    ) : null;
  });
}

type RepositoryRow = {
  readonly id: string;
  readonly github: string;
  readonly latest: RepositoryScan;
  /** The newest scan that recorded results. A rescan in progress has none. */
  readonly results?: RepositoryScan;
};

/** Ranks every scanned repository in scope by what needs attention first. */
export function scannedRepositories(data: Snapshot): RepositoryRow[] {
  const order = (scan: RepositoryScan) => Number(scan.id.slice(3));
  const rows = (data.review_repositories ?? []).flatMap(({ id, github }) => {
    const scans = (data.repository_scans ?? [])
      .filter((scan) => scan.repository === id)
      .sort((a, b) => order(b) - order(a));
    return scans.length
      ? [
          {
            id,
            github,
            latest: scans[0],
            results: scans.find((scan) => scan.finding_count !== undefined),
          },
        ]
      : [];
  });
  const count = (row: RepositoryRow, level: (typeof scanLevels)[number]) =>
    row.results?.by_severity?.[level] ?? 0;
  const status = ({ latest }: RepositoryRow) =>
    latest.status === 'complete' ? 2 : scanInProgress(latest) ? 1 : 0;
  return rows.sort(
    (a, b) =>
      count(b, 'critical') - count(a, 'critical') ||
      count(b, 'high') - count(a, 'high') ||
      status(a) - status(b) ||
      count(b, 'medium') - count(a, 'medium') ||
      a.github.localeCompare(b.github),
  );
}

const initialRows = 5;

export function SecurityOverview({
  data,
  selected,
  onSelect,
}: {
  readonly data: Snapshot;
  readonly selected: string;
  readonly onSelect: (repository: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const rows = scannedRepositories(data);
  // One repository is already the whole page below.
  if (rows.length < 2) return null;
  const unscanned = (data.review_repositories?.length ?? 0) - rows.length;
  const visible = expanded ? rows : rows.slice(0, initialRows);
  return (
    <section
      className="security-overview"
      aria-labelledby="security-overview-title"
    >
      <div className="security-overview-heading">
        <h3 id="security-overview-title">Scanned repositories</h3>
        <p>
          Most urgent first
          {unscanned
            ? ` · ${unscanned} ${unscanned === 1 ? 'repository has' : 'repositories have'} no recent scan`
            : null}
        </p>
      </div>
      <Table className="security-overview-table">
        <TableHeader>
          <TableRow>
            <TableHead scope="col">Repository</TableHead>
            <TableHead scope="col">Findings</TableHead>
            <TableHead scope="col">Latest scan</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {visible.map(({ id, github, latest, results }) => (
            <TableRow
              key={id}
              className={id === selected ? 'is-selected' : undefined}
            >
              <TableCell>
                <div className="service-cell">
                  <Button
                    variant="link"
                    className="service-button"
                    aria-label={`Show scan for ${github}`}
                    aria-current={id === selected || undefined}
                    onClick={() => onSelect(id)}
                  >
                    {github}
                  </Button>
                </div>
              </TableCell>
              <TableCell>
                <div className="flex flex-wrap items-center gap-1">
                  {!results ? (
                    <span className="muted">No results yet</span>
                  ) : results.finding_count ? (
                    <SeverityCounts scan={results} />
                  ) : (
                    <span className="muted">
                      {results.status === 'complete'
                        ? 'No findings'
                        : 'None in scanned files'}
                    </span>
                  )}
                  {results && results !== latest ? (
                    <span className="muted text-xs">from {results.id}</span>
                  ) : null}
                </div>
              </TableCell>
              <TableCell>
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <Badge
                    status={scanTone(latest)}
                    label={scanPhases[latest.status]}
                  />
                  <span className="muted text-xs">{age(latest.updated)}</span>
                </div>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {rows.length > initialRows ? (
        <div className="load-more">
          <Button
            variant="outline"
            aria-expanded={expanded}
            onClick={() => setExpanded(!expanded)}
          >
            {expanded ? 'Show fewer' : `Show all ${rows.length} repositories`}
          </Button>
        </div>
      ) : null}
    </section>
  );
}
