import { useState } from 'react';
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';
import { ShieldCheck } from 'lucide-react';
import { CopyableCode } from '@/components/copy-button';
import { Disclosure } from '@/components/disclosure';
import { SelectMenu } from '@/components/select-menu';
import { Badge as Tag } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { action } from '../../api';
import { age, Badge, External, timestamp } from '../../components';
import { keyed, sentenceCase, severityTone } from '../../severity';
import type { RepositoryScan, ScanFinding, Snapshot } from '../../types';
import { awaitingSnapshot, RepositorySetup } from './review-setup';
import {
  scanLevels,
  scannedRepositories,
  scanPhases,
  scanTone,
  SecurityOverview,
  SeverityCounts,
} from './security-overview';
import { scanInProgress } from './work-status';

const kinds = {
  credential: 'Possible credential',
  dependency: 'Dependency',
  configuration: 'Configuration',
  workflow: 'Workflow',
  asset: 'Image or font',
};
const kindCounts = {
  credential: ['possible credential', 'possible credentials'],
  dependency: ['dependency', 'dependencies'],
  configuration: ['configuration', 'configuration'],
  workflow: ['workflow', 'workflow'],
  asset: ['asset', 'assets'],
} as const;

function findingKey(item: ScanFinding) {
  return [
    item.kind,
    item.rule,
    item.path,
    item.line,
    item.package,
    item.installed,
  ]
    .map((part) => part ?? '')
    .join('\n');
}

function Finding({ item }: { readonly item: ScanFinding }) {
  const advisory = /^(CVE-\d{4}-\d+|GHSA-[a-z0-9-]+)$/i.test(item.rule);
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 py-3">
      <div className="min-w-0 flex-1 basis-64 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          <Badge
            status={severityTone(item.severity)}
            label={sentenceCase(item.severity)}
          />
          <strong>{kinds[item.kind]}</strong>
          <code>{item.rule}</code>
        </div>
        {item.kind === 'dependency' ? (
          <p>
            <strong>
              {item.package} {item.installed}
            </strong>{' '}
            ·{' '}
            {item.fixed ? `Fixed in ${item.fixed}` : 'No fix version reported'}
          </p>
        ) : (
          <p className="prose-measure">{item.title}</p>
        )}
        <code className="block text-xs text-(--subtle)">
          {item.path}
          {item.line ? `:${item.line}` : ''}
        </code>
      </div>
      {advisory && item.kind === 'dependency' ? (
        <External href={`https://osv.dev/vulnerability/${item.rule}`}>
          Advisory
        </External>
      ) : null}
    </li>
  );
}

function Findings({ scan }: { readonly scan: RepositoryScan }) {
  const [kind, setKind] = useState('all');
  const [severity, setSeverity] = useState('all');
  const [search, setSearch] = useState('');
  const [fixable, setFixable] = useState(false);
  const rows = scan.findings ?? [];
  const term = search.trim().toLowerCase();
  const matches = rows.filter(
    (item) =>
      (severity === 'all' || item.severity === severity) &&
      (kind === 'all' || item.kind === kind) &&
      (!fixable || item.fixed) &&
      (!term ||
        [
          item.rule,
          item.path,
          item.package,
          item.title,
          item.installed,
          item.fixed,
        ]
          .join(' ')
          .toLowerCase()
          .includes(term)),
  );
  if (!rows.length) return null;
  return (
    <div className="border-t px-(--panel-x) py-4">
      <div
        className="flex flex-wrap items-center gap-2"
        role="group"
        aria-label="Filter security findings"
      >
        <Input
          type="search"
          aria-label="Search security findings"
          placeholder="Package, advisory or file"
          className="flex-1 basis-52"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
        <SelectMenu
          aria-label="Security severity"
          value={severity}
          onValueChange={setSeverity}
          options={[
            { value: 'all', label: 'All severities' },
            ...scanLevels.map((value) => ({
              value,
              label: sentenceCase(value),
            })),
          ]}
        />
        <SelectMenu
          aria-label="Security category"
          value={kind}
          onValueChange={setKind}
          options={[
            { value: 'all', label: 'All categories' },
            ...Object.entries(kinds).map(([value, label]) => ({
              value,
              label,
            })),
          ]}
        />
        <Button
          variant={fixable ? 'secondary' : 'outline'}
          aria-pressed={fixable}
          onClick={() => setFixable(!fixable)}
        >
          Fix version available
        </Button>
        {term || kind !== 'all' || severity !== 'all' || fixable ? (
          <Button
            variant="ghost"
            onClick={() => {
              setKind('all');
              setSeverity('all');
              setSearch('');
              setFixable(false);
            }}
          >
            Clear filters
          </Button>
        ) : null}
      </div>
      <p role="status" className="muted mt-3 text-xs">
        {matches.length} of {rows.length} displayed findings match
      </p>
      {rows.length < (scan.finding_count ?? 0) ? (
        <p className="warning text-xs">
          Filters cover the first {rows.length} findings by severity.
        </p>
      ) : null}
      <ul
        className="mt-3 divide-y border-t empty:hidden"
        aria-label="Repository findings"
      >
        {keyed(matches, findingKey).map(({ key, item }) => (
          <Finding key={key} item={item} />
        ))}
      </ul>
    </div>
  );
}

function KindCounts({ scan }: { readonly scan: RepositoryScan }) {
  const counts = Object.entries(kindCounts).flatMap(([kind, names]) => {
    const count = scan.by_kind?.[kind as ScanFinding['kind']];
    return count
      ? [{ kind, label: `${count} ${names[count === 1 ? 0 : 1]}` }]
      : [];
  });
  if (!counts.length) return null;
  return (
    <ul
      className="flex flex-wrap items-center gap-1"
      aria-label="Findings by category"
    >
      {counts.map(({ kind, label }) => (
        <li key={kind}>
          <Tag variant="secondary">{label}</Tag>
        </li>
      ))}
    </ul>
  );
}

function DependencyInventory({ scan }: { readonly scan: RepositoryScan }) {
  if (!scan.inventory?.length) return null;
  return (
    <Disclosure
      label="Dependency coverage"
      className="disclosure-panel dependency-coverage"
    >
      <ul>
        {keyed(
          scan.inventory,
          (file) => `${file.path}\n${file.packages}`,
        ).map(({ key, item: file }) => (
          <li key={key}>
            <code>{file.path}</code>
            <span>
              {file.packages} package{' '}
              {file.packages === 1 ? 'entry' : 'entries'}
            </span>
          </li>
        ))}
      </ul>
      {scan.inventory.length < (scan.checked_manifests ?? 0) ? (
        <p>Showing the first {scan.inventory.length} inputs.</p>
      ) : null}
    </Disclosure>
  );
}

function Coverage({ scan }: { readonly scan: RepositoryScan }) {
  const files = scan.files ?? 0;
  const omitted = scan.omitted_files ?? 0;
  const outdated =
    !!scan.database_updated &&
    Date.now() / 1000 - scan.database_updated > 48 * 3600;
  return (
    <>
      <div className="space-y-2 px-(--panel-x) pb-4">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <strong>
            {scan.finding_count}{' '}
            {scan.finding_count === 1 ? 'finding' : 'findings'}
          </strong>
          <div className="flex flex-wrap items-center gap-1 empty:hidden">
            <SeverityCounts scan={scan} />
          </div>
          <KindCounts scan={scan} />
        </div>
        <p className="muted">
          {files - omitted} of {files} tracked entries submitted ·{' '}
          {scan.binary_files} binary · {scan.configs} configuration targets
        </p>
        {scan.checked_assets ? (
          <p className="muted">
            {scan.checked_assets} image and font{' '}
            {scan.checked_assets === 1 ? 'file' : 'files'} checked for header,
            size and Git mode
          </p>
        ) : null}
        <p>
          {scan.packages} package entries · {scan.checked_manifests} of{' '}
          {scan.manifests} dependency inputs returned versions
        </p>
        {scan.database_updated ? (
          <p className="muted">
            Advisory database updated {age(scan.database_updated)}
          </p>
        ) : null}
        {outdated && scan.status === 'complete' ? (
          <p className="callout warning">
            Advisory data is now over 48 hours old. Update the database and scan
            again.
          </p>
        ) : null}
        {scan.warnings?.map((warning) => (
          <p key={warning} className="callout warning">
            {warning}
          </p>
        ))}
        {scan.unresolved ? (
          <p className="callout warning wrap-anywhere">
            {scan.unresolved} dependency{' '}
            {scan.unresolved === 1 ? 'input needs' : 'inputs need'} manual
            verification
            {scan.unresolved_paths?.length
              ? ` · ${scan.unresolved_paths.join(', ')}`
              : ''}
          </p>
        ) : null}
        {scan.summary_only ? (
          <p>
            Open this scan on the local dashboard or run{' '}
            <CopyableCode
              text={`opswatch scans ${scan.id}`}
              label="Copy scan command"
            />{' '}
            there for file and package details.
          </p>
        ) : null}
        <DependencyInventory scan={scan} />
      </div>
      <Findings scan={scan} />
    </>
  );
}

/** Explains why a scan cannot be requested right now. */
function scanNotice({
  data,
  online,
  fresh,
  selected,
  active,
}: {
  readonly data: Snapshot;
  readonly online: boolean;
  readonly fresh: boolean;
  readonly selected: string;
  readonly active?: RepositoryScan;
}): { readonly text: string; readonly warning?: boolean } | null {
  // A relay starts empty. Only a worker that already reported can be outdated.
  if (awaitingSnapshot(data))
    return { text: 'Waiting for the first update from your computer.' };
  if (data.repository_scans === undefined)
    return {
      warning: true,
      text: 'Update the local worker and dashboard to enable repository scans.',
    };
  if (!online)
    return {
      warning: true,
      text: fresh
        ? 'Queued scans wait for the review worker.'
        : 'Reconnect the review worker before requesting a scan.',
    };
  if (!selected) return { text: 'Choose a repository to scan.' };
  if (active)
    return { text: `Wait for ${active.id} to finish before scanning again.` };
  return null;
}

function AdvisoryNotice({
  worker,
  online,
}: {
  readonly worker: Snapshot['review_worker'];
  readonly online: boolean;
}) {
  const info = worker?.advisories;
  if (!online || worker?.status !== 'running') {
    return (
      <p id="scan-advisories" className="basis-full text-xs callout warning">
        Dependency advisory freshness is unknown until the review worker
        reconnects.
      </p>
    );
  }
  if (!info) {
    return (
      <p id="scan-advisories" className="basis-full text-xs callout warning">
        The worker hasn’t reported the age of its dependency advisories.
      </p>
    );
  }
  const seconds =
    typeof info.updated_at === 'number'
      ? Date.now() / 1000 - info.updated_at
      : Number.NaN;
  if (
    info.status === 'current' &&
    info.updated_at &&
    seconds >= -300 &&
    seconds <= 48 * 3600
  ) {
    return (
      <p id="scan-advisories" className="basis-full text-xs muted">
        Dependency advisories updated {age(info.updated_at)}.
      </p>
    );
  }
  return (
    <p id="scan-advisories" className="basis-full text-xs callout warning">
      {info.status === 'stale' || info.status === 'current'
        ? 'Dependency advisories are out of date or the worker clock is incorrect.'
        : 'Dependency advisories are unavailable.'}{' '}
      Dependency coverage will be incomplete. Run <code>opswatch scan-db</code>{' '}
      on the review worker to refresh them.
    </p>
  );
}

export function RepositorySecurity({
  data,
  online,
  fresh,
  initialRepository,
  initialScan,
  onScanChange,
}: {
  readonly data: Snapshot;
  readonly online: boolean;
  readonly fresh: boolean;
  readonly initialRepository?: string;
  readonly initialScan?: string;
  /** Reports the open repository and earlier scan so a link can restore them. */
  readonly onScanChange?: (repository: string, scan?: string) => void;
}) {
  const client = useQueryClient();
  const repositories = data.review_repositories ?? [];
  const scans = data.repository_scans ?? [];
  const [repository, setRepository] = useState(
    initialRepository ??
      scannedRepositories(data)[0]?.id ??
      (repositories.length === 1 ? repositories[0].id : ''),
  );
  const [history, setHistory] = useState(initialScan ?? '');
  const link = `${initialRepository ?? ''}\n${initialScan ?? ''}`;
  const [applied, setApplied] = useState(link);
  // Follow a link to another scan. A URL without one keeps the open scan.
  if (link !== applied) {
    setApplied(link);
    if (initialRepository) {
      setRepository(initialRepository);
      setHistory(initialScan ?? '');
    }
  }
  function show(nextRepository: string, nextScan = '') {
    setRepository(nextRepository);
    setHistory(nextScan);
    onScanChange?.(nextRepository, nextScan || undefined);
  }
  const selected = repositories.some((repo) => repo.id === repository)
    ? repository
    : '';
  const recent = scans.filter((job) => job.repository === selected);
  const active = recent.find(scanInProgress);
  const scan = history ? recent.find((job) => job.id === history) : recent[0];
  const mutationKey = ['repository-scan'];
  const pending = useIsMutating({ mutationKey }) > 0;
  const queue = useMutation({
    mutationKey,
    retry: false,
    mutationFn: (repository: string) =>
      action<RepositoryScan>('/api/scans', { repository }),
    onSuccess: (job) => {
      client.setQueryData<Snapshot>(['snapshot'], (previous) => {
        if (!previous) return previous;
        const saved = previous.repository_scans ?? [];
        if (
          saved.some((row) => row.id === job.id && row.updated >= job.updated)
        )
          return previous;
        return {
          ...previous,
          repository_scans: [job, ...saved.filter((row) => row.id !== job.id)],
        };
      });
      // The person may have opened another repository while this was saved.
      if (history && selected === job.repository) show(job.repository);
    },
  });
  const notice = scanNotice({ data, online, fresh, selected, active });
  const blocked =
    !fresh || !selected || !!active || data.repository_scans === undefined;
  const showAdvisories =
    !awaitingSnapshot(data) &&
    data.repository_scans !== undefined &&
    repositories.length > 0;
  return (
    <section
      className="panel agent-workspace"
      aria-label="Repository security scans"
    >
      <div className="panel-header">
        <div className="min-w-0">
          <h2>Repository security</h2>
          <p>
            Check committed files for possible credentials, workflow
            permissions, infrastructure settings and dependency advisories.
          </p>
          <p>
            Uses the configured base branch or the owned repository’s default
            branch. Findings stay off GitHub.
          </p>
        </div>
      </div>
      <SecurityOverview
        data={data}
        selected={selected}
        onSelect={(value) => {
          show(value);
          queue.reset();
        }}
      />
      <div className="flex flex-wrap items-center gap-2 border-b px-(--panel-x) py-3">
        <SelectMenu
          aria-label="Repository to scan"
          value={selected}
          disabled={!repositories.length || pending}
          className="min-w-0 flex-1 basis-52"
          placeholder={
            repositories.length
              ? 'Choose a repository'
              : 'No repositories available'
          }
          options={repositories.map((repo) => ({
            value: repo.id,
            label: repo.github,
          }))}
          onValueChange={(value) => {
            show(value);
            queue.reset();
          }}
        />
        <Button
          disabled={blocked || pending}
          aria-describedby={
            [blocked && 'scan-notice', showAdvisories && 'scan-advisories']
              .filter(Boolean)
              .join(' ') || undefined
          }
          onClick={() => queue.mutate(selected)}
        >
          <ShieldCheck data-icon="inline-start" aria-hidden="true" />
          {pending ? 'Queuing…' : 'Scan repository'}
        </Button>
        {showAdvisories ? (
          <AdvisoryNotice online={online} worker={data.review_worker} />
        ) : null}
        {!repositories.length && !awaitingSnapshot(data) ? (
          <RepositorySetup id="scan-notice" />
        ) : notice ? (
          <p
            id="scan-notice"
            className={`basis-full text-xs ${notice.warning ? 'warning' : 'muted'}`}
          >
            {notice.text}
          </p>
        ) : null}
        {queue.isError ? (
          <p className="error basis-full" role="alert">
            {queue.error.message}
          </p>
        ) : null}
      </div>
      {scan ? (
        <article>
          <div className="flex flex-wrap items-center justify-between gap-3 px-(--panel-x) py-3">
            <div className="space-y-1">
              <div className="flex items-center gap-2" role="status">
                <Badge
                  status={scanTone(scan)}
                  label={scanPhases[scan.status]}
                />
                <code>{scan.id}</code> · {age(scan.updated)}
              </div>
              <p className="muted text-xs wrap-anywhere">
                {scan.base || 'Default branch'}
                {scan.head_sha ? (
                  <>
                    {' '}
                    ·{' '}
                    <CopyableCode
                      text={scan.head_sha}
                      label="Copy scanned commit SHA"
                    >
                      <code>{scan.head_sha.slice(0, 12)}</code>
                    </CopyableCode>
                  </>
                ) : null}
              </p>
            </div>
            {recent.length > 1 ? (
              <SelectMenu
                aria-label="Scan history"
                value={scan.id}
                onValueChange={(value) =>
                  show(selected, value === recent[0].id ? '' : value)
                }
                options={recent.map((job, index) => ({
                  value: job.id,
                  label: `${index === 0 ? 'Latest · ' : ''}${job.id} · ${timestamp(job.updated, data.timezone)}`,
                }))}
              />
            ) : null}
          </div>
          {scan !== recent[0] ? (
            <p className="warning px-(--panel-x) pb-3">
              Viewing an earlier scan. {scanPhases[recent[0].status]} ·{' '}
              {recent[0].id}
            </p>
          ) : null}
          {scan.error ? (
            <div className="px-(--panel-x) pb-3">
              <p className="callout warning" role="alert">
                {scan.error}
              </p>
            </div>
          ) : null}
          {scan.finding_count !== undefined ? (
            <Coverage key={scan.id} scan={scan} />
          ) : null}
        </article>
      ) : history ? (
        <div className="flex flex-wrap items-center gap-2 px-(--panel-x) py-3">
          <p className="warning">
            This scan is outside the current history or repository scope.
          </p>
          {recent.length ? (
            <Button variant="outline" onClick={() => show(selected)}>
              Show latest scan
            </Button>
          ) : null}
        </div>
      ) : (
        <p className="muted px-(--panel-x) py-4">
          {selected ? (
            'No recent scans for this repository.'
          ) : (
            <>
              Choose a review repository or run{' '}
              <CopyableCode
                text="opswatch scan-repo ."
                label="Copy local scan command"
              />{' '}
              in a local Git checkout.
            </>
          )}
        </p>
      )}
    </section>
  );
}
