import { AppLink } from '@/components/app-link';
import { Textarea } from '@/components/ui/textarea';
import { useState } from 'react';
import { AlertTriangle, Copy, Search, Star, X } from 'lucide-react';
import { useSnapshot } from '../../api';
import { age, Badge, Empty, number, timestamp } from '../../components';
import type { QuerySample, Snapshot } from '../../types';
import './queries.css';

const storageKey = 'opswatch-tracked-queries';
function readStars(): string[] {
  try {
    const ids = JSON.parse(localStorage.getItem(storageKey) || '[]');
    return Array.isArray(ids) ? ids.filter((id) => typeof id === 'string') : [];
  } catch {
    return [];
  }
}
function sql(q: QuerySample) {
  return typeof q.evidence.query === 'string'
    ? q.evidence.query
    : 'No SQL text recorded.';
}
// pg_stat_statements aggregates by pattern, so a probe can share an ID with app traffic.
function queryCategory(q: QuerySample) {
  const text = sql(q).trim().replace(/\s+/g, ' ');
  if (/^(?:BEGIN|ROLLBACK|COMMIT|SET\b.*|SHOW\b.*);?$/i.test(text))
    return 'Session';
  if (/^SELECT (?:\$1|1);?$/i.test(text)) return 'Possible probe';
  if (/\b(?:pg_catalog\.|pg_extension\b|information_schema\.)/i.test(text))
    return 'Catalog';
  return '';
}
function lowVolume(q: QuerySample) {
  const { interval_calls, min_query_calls } = q.evidence;
  return (
    typeof interval_calls === 'number' &&
    typeof min_query_calls === 'number' &&
    interval_calls < min_query_calls
  );
}
function Preview({ q }: { q: QuerySample }) {
  const text = sql(q).trim().replace(/\s+/g, ' ');
  const first = text.split(' ', 1)[0];
  return (
    <code>
      <span>{first}</span>
      {text.slice(first.length, 120)}
      {text.length > 120 ? '…' : ''}
    </code>
  );
}
function metric(value: unknown, ms = false) {
  return typeof value === 'number'
    ? number(value, ms ? 2 : 0) + (ms ? ' ms' : '')
    : 'No sample';
}
function Trend({
  q,
  zone,
  expanded = false,
}: {
  q: QuerySample;
  zone: string;
  expanded?: boolean;
}) {
  const points = q.history ?? [];
  if (points.length < 2)
    return expanded ? (
      <p>Waiting for two recorded 15-minute intervals.</p>
    ) : (
      <span title="Insufficient history">—</span>
    );
  const high = Math.max(...points.map((p) => p[1]));
  const start = points[0][0],
    end = points[points.length - 1][0];
  const coords = points.map(([time, value]) => ({
    x: 3 + (294 * (time - start)) / (end - start),
    y: 74 - (68 * value) / (high || 1),
    time,
    value,
  }));
  return (
    <div className="db-trend">
      <svg
        viewBox="0 0 300 80"
        role="img"
        aria-label={`15-minute averages, peak ${metric(high, true)}`}
      >
        {coords.map(({ x, y, time, value }, i) => (
          <g key={time}>
            {i > 0 && time - coords[i - 1].time === 900 && (
              <line
                x1={coords[i - 1].x}
                y1={coords[i - 1].y}
                x2={x}
                y2={y}
                stroke="currentColor"
                strokeWidth={expanded ? 2 : 5}
              />
            )}
            <circle cx={x} cy={y} r={expanded ? 3 : 5} fill="currentColor">
              <title>
                {timestamp(time, zone)} · {metric(value, true)}
              </title>
            </circle>
          </g>
        ))}
      </svg>
      {expanded && (
        <>
          <div className="db-between">
            <small>{timestamp(start, zone)}</small>
            <small>{timestamp(end, zone)}</small>
          </div>
          <p>
            Peak {metric(high, true)} · {points.length} recorded intervals
          </p>
        </>
      )}
    </div>
  );
}
function Inspector({
  q,
  data,
  close,
}: {
  q: QuerySample;
  data: Snapshot;
  close: () => void;
}) {
  const [copy, setCopy] = useState('Copy SQL');
  const reports = [...data.incidents, ...(data.repair_incidents ?? [])].filter(
    (i) =>
      q.target &&
      q.key &&
      i.target === q.target &&
      i.key === q.key &&
      i.kind === q.kind,
  );
  reports.sort((a, b) => b.updated - a.updated);
  return (
    <aside
      className="db-detail panel"
      aria-label="Query details"
      onKeyDown={(e) => {
        if (e.key === 'Escape') close();
      }}
    >
      <div className="db-between">
        <h2>Query details</h2>
        <button autoFocus aria-label="Close query details" onClick={close}>
          <X size={18} />
        </button>
      </div>
      <p>
        {q.name} · {timestamp(q.checked, data.timezone)}
      </p>
      <div className="db-between">
        <h3>SQL</h3>
        {typeof q.evidence.query === 'string' && (
          <button
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(sql(q));
                setCopy('Copied');
              } catch {
                setCopy('Copy failed');
              }
            }}
          >
            <Copy size={14} /> {copy}
          </button>
        )}
      </div>
      <Textarea
        aria-label="SQL text"
        value={sql(q)}
        readOnly
        spellCheck={false}
        wrap="off"
        className="mt-3 max-h-60 overflow-auto font-mono text-xs leading-relaxed"
      />
      {q.evidence.sample_status === 'no_recent_sample' && (
        <p>No recent sample. Current speed is unverified.</p>
      )}
      <h3>Last recorded interval</h3>
      <div className="db-between">
        <span>Average time</span>
        {metric(q.evidence.interval_mean_ms, true)}
      </div>
      <div className="db-between">
        <span>Calls</span>
        {metric(q.evidence.interval_calls)}
      </div>
      {typeof q.evidence.threshold_ms === 'number' && (
        <div className="db-between">
          <span>Alert threshold</span>
          {metric(q.evidence.threshold_ms, true)}
        </div>
      )}
      {lowVolume(q) && (
        <p>
          Recorded for history. Alert evaluation requires at least{' '}
          {String(q.evidence.min_query_calls)} calls per interval.
        </p>
      )}
      <h3>15-minute averages · Last 24 hours</h3>
      <Trend q={q} zone={data.timezone} expanded />
      {reports.length > 0 && (
        <section>
          <h3>Linked incidents ({reports.length})</h3>
          {reports.map((i) => (
            <AppLink
              className="db-report"
              key={i.ref}
              href={`/incidents?ref=${encodeURIComponent(i.ref)}`}
            >
              <div className="db-between">
                <strong>{i.ref}</strong>
                <Badge
                  status={i.status === 'resolved' ? 'resolved' : i.severity}
                  label={i.status}
                />
              </div>
              {i.title}
              <small>Opened {timestamp(i.opened, data.timezone)}</small>
              <b>View incident report →</b>
            </AppLink>
          ))}
        </section>
      )}
    </aside>
  );
}
const sorts = {
  'Avg time': 'interval_mean_ms',
  Calls: 'interval_calls',
  'Last seen': 'checked',
} as const;
type Sort = keyof typeof sorts;
export function QueriesPage() {
  const { data, isError } = useSnapshot();
  const [stars, setStars] = useState(readStars);
  const [saved, setSaved] = useState(true);
  const [hideSystem, setHideSystem] = useState(false);
  const [search, setSearch] = useState('');
  const [target, setTarget] = useState('');
  const [hours, setHours] = useState(0);
  const [tab, setTab] = useState('Current');
  const [selected, select] = useState('');
  const [sort, setSort] = useState<Sort>('Last seen');
  const [desc, setDesc] = useState(true);
  const [limit, setLimit] = useState(30);
  if (!data) return null;
  if (!data.queries.length)
    return (
      <section className="panel">
        {data.history_limited ? (
          <Empty title="Cloud history is limited">
            Open the local dashboard for complete records.
          </Empty>
        ) : (
          <Empty title="No query samples recorded">
            Interval averages appear after queries run between two collection
            cycles.
          </Empty>
        )}
      </section>
    );
  const targets = new Map(
    data.queries.map((q) => [q.target ?? q.name, q.name]),
  );
  const offline = isError || data.monitor.status !== 'running';
  const databases = data.services.filter(
    (s) => s.kind === 'postgres' && (!target || s.id === target),
  );
  const reporting = databases.filter(
    (s) =>
      !offline &&
      ['database', 'query-statistics', 'collector'].every((key) =>
        s.checks.some((c) => c.key === key && c.healthy && !c.stale),
      ),
  );
  const needle = search.trim().toLowerCase();
  const latestReports = new Map<string, (typeof data.incidents)[number]>();
  for (const incident of [
    ...data.incidents,
    ...(data.repair_incidents ?? []),
  ]) {
    if (incident.kind !== 'query performance' || !incident.key) continue;
    const id = JSON.stringify([incident.target, incident.key]);
    if ((latestReports.get(id)?.updated ?? -1) < incident.updated)
      latestReports.set(id, incident);
  }
  const rows = data.queries
    .filter(
      (q) =>
        (!hideSystem || !queryCategory(q)) &&
        (!target || (q.target ?? q.name) === target) &&
        (!hours ||
          (q.checked ?? 0) >= (data.generated_at ?? 0) - hours * 3600) &&
        (!needle ||
          [q.name, sql(q), q.key].join(' ').toLowerCase().includes(needle)),
    )
    .map((q) => {
      const id = JSON.stringify([
        q.target ?? q.name,
        q.key ?? q.evidence.query_id,
      ]);
      return {
        q,
        id,
        latest: q.target && q.key ? latestReports.get(id) : undefined,
        tracked: stars.includes(id),
        stale:
          offline ||
          !!q.stale ||
          q.evidence.sample_status === 'no_recent_sample',
      };
    });
  const groups: Record<string, typeof rows> = {
    Current: rows.filter((r) => !r.stale),
    Tracked: rows.filter((r) => r.tracked),
    Stale: rows.filter((r) => r.stale),
  };
  const value = (q: QuerySample) =>
    sort === 'Last seen' ? q.checked : q.evidence[sorts[sort]];
  const visible = groups[tab].sort((a, b) => {
    const x = value(a.q),
      y = value(b.q);
    if (typeof x !== 'number' || typeof y !== 'number')
      return Number(typeof y === 'number') - Number(typeof x === 'number');
    return (desc ? -1 : 1) * (x - y);
  });
  const active = visible.find((r) => r.id === selected);
  function reset() {
    select('');
    setLimit(30);
  }
  function toggle(id: string) {
    const next = stars.includes(id)
      ? stars.filter((s) => s !== id)
      : [...stars, id];
    setStars(next);
    try {
      localStorage.setItem(storageKey, JSON.stringify(next));
      setSaved(true);
    } catch {
      setSaved(false);
    }
  }
  function heading(label: Sort) {
    return (
      <th
        aria-sort={
          sort === label ? (desc ? 'descending' : 'ascending') : 'none'
        }
      >
        <button
          onClick={() => {
            setDesc(sort === label ? !desc : true);
            setSort(label);
          }}
        >
          {label}
          {sort === label ? (desc ? ' ↓' : ' ↑') : ''}
        </button>
      </th>
    );
  }
  return (
    <section className="db">
      {data.history_limited && (
        <p>
          Cloud history is limited. Open the local dashboard for complete
          records.
        </p>
      )}
      <div className="db-tools">
        <label>
          <Search size={16} />
          <input
            type="search"
            aria-label="Search SQL"
            placeholder="Search SQL, table or database"
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              reset();
            }}
          />
        </label>
        <select
          aria-label="Database"
          value={target}
          onChange={(e) => {
            setTarget(e.target.value);
            reset();
          }}
        >
          <option value="">All databases</option>
          {Array.from(targets, ([id, name]) => (
            <option key={id} value={id}>
              {name}
            </option>
          ))}
        </select>
        <select
          aria-label="Last seen"
          value={hours}
          onChange={(e) => {
            setHours(Number(e.target.value));
            reset();
          }}
        >
          <option value={0}>All time</option>
          <option value={1}>Last hour</option>
          <option value={24}>Last 24 hours</option>
          <option value={168}>Last 7 days</option>
        </select>
      </div>
      <div className="db-between db-coverage">
        {databases.length > 0 && (
          <span role="status">
            {reporting.length} of {databases.length} databases reporting query
            statistics
          </span>
        )}
        <label>
          <input
            type="checkbox"
            checked={hideSystem}
            onChange={(e) => {
              setHideSystem(e.target.checked);
              reset();
            }}
          />{' '}
          Hide session, catalog and possible probe queries
        </label>
      </div>
      <div className="db-tabs">
        {Object.entries(groups).map(([name, list]) => (
          <button
            key={name}
            aria-pressed={tab === name}
            onClick={() => {
              setTab(name);
              reset();
            }}
          >
            {name} <span>{list.length}</span>
          </button>
        ))}
      </div>
      {!saved && (
        <p role="status">
          Tracking is temporary because browser storage is unavailable.
        </p>
      )}
      <div className="db-layout">
        <div className="panel db-list">
          {!visible.length ? (
            tab === 'Current' && groups.Stale.length ? (
              <Empty title="No recent query samples">
                <button
                  className="db-link"
                  onClick={() => {
                    setTab('Stale');
                    reset();
                  }}
                >
                  View {groups.Stale.length} stale{' '}
                  {groups.Stale.length === 1 ? 'query' : 'queries'} →
                </button>
              </Empty>
            ) : (
              <Empty
                title={
                  tab === 'Tracked' && !stars.length
                    ? 'No tracked queries'
                    : 'No matching queries'
                }
              >
                {tab === 'Tracked' && !stars.length
                  ? 'Star a query to track it in this browser.'
                  : 'Try another filter or time range.'}
              </Empty>
            )
          ) : (
            <>
              <table>
                <thead>
                  <tr>
                    <th scope="col">
                      <span className="sr-only">Tracking</span>
                    </th>
                    <th>SQL pattern</th>
                    {heading('Avg time')}
                    {heading('Calls')}
                    <th>Trend (24h)</th>
                    {heading('Last seen')}
                  </tr>
                </thead>
                <tbody>
                  {visible
                    .slice(0, limit)
                    .map(({ id, q, tracked, stale, latest }) => (
                      <tr
                        key={id}
                        data-active={selected === id}
                        onClick={() => select(id)}
                      >
                        <td>
                          <button
                            aria-label={`${tracked ? 'Untrack' : 'Track'} ${q.name} ${sql(q).slice(0, 50)}`}
                            aria-pressed={tracked}
                            onClick={(e) => {
                              e.stopPropagation();
                              toggle(id);
                            }}
                          >
                            <Star
                              size={17}
                              fill={tracked ? 'currentColor' : 'none'}
                            />
                          </button>
                        </td>
                        <td>
                          <button
                            className="db-sql"
                            aria-expanded={selected === id}
                            onClick={() => select(id)}
                          >
                            <Preview q={q} />
                            {q.evidence.sample_status ===
                              'no_recent_sample' && (
                              <small title="Current speed is unverified">
                                {!offline && !!q.evidence.quiet && (
                                  <Badge status="quiet" />
                                )}
                                No recent sample.{' '}
                                {q.evidence.sample_reason === 'outside_sample'
                                  ? 'The query was outside the latest statistics sample.'
                                  : 'Too few comparable calls.'}{' '}
                                Current speed is unverified.
                              </small>
                            )}
                            <small>
                              {q.name} · <span>View SQL</span>
                              {queryCategory(q) && ' · ' + queryCategory(q)}
                              {stale
                                ? ' · Stale'
                                : lowVolume(q)
                                  ? ' · Low volume'
                                  : q.healthy == null
                                    ? ' · Unverified'
                                    : ''}
                            </small>
                          </button>
                          {latest && (
                            <AppLink
                              className="db-link"
                              href={`/incidents?ref=${encodeURIComponent(latest.ref)}`}
                              onClick={(e) => e.stopPropagation()}
                            >
                              Inspect incident {latest.ref}
                            </AppLink>
                          )}
                        </td>
                        <td>
                          {q.healthy != null && !q.healthy && (
                            <AlertTriangle
                              size={14}
                              aria-label="Above threshold"
                            />
                          )}
                          <span>
                            {metric(q.evidence.interval_mean_ms, true)}
                          </span>
                        </td>
                        <td>{metric(q.evidence.interval_calls)}</td>
                        <td>
                          <Trend q={q} zone={data.timezone} />
                        </td>
                        <td title={timestamp(q.checked, data.timezone)}>
                          {age(q.checked)}
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
              {visible.length > limit && (
                <div className="load-more">
                  <button
                    className="db-link"
                    onClick={() => setLimit(limit + 30)}
                  >
                    Show more queries ({limit} of {visible.length})
                  </button>
                </div>
              )}
            </>
          )}
        </div>
        {active && (
          <Inspector
            key={active.id}
            q={active.q}
            data={data}
            close={() => select('')}
          />
        )}
      </div>
      <p>
        Average time and calls reflect the latest recorded interval. Viewing
        queries does not execute SQL.
      </p>
    </section>
  );
}
