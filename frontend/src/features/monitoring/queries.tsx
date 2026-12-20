import { Button } from '@/components/ui/button';
import { Disclosure } from '@/components/disclosure';
import { useState } from 'react';
import { useSnapshot } from '../../api';
import { Badge, Empty, number, timestamp } from '../../components';
import type { Health, Incident, QuerySample } from '../../types';

function latestQueryIncidents(incidents: Incident[]) {
  const latest = new Map<string, Incident>();
  for (const item of incidents) {
    if (item.kind !== 'query performance' || !item.key) continue;
    const id = JSON.stringify([item.target, item.key]);
    const previous = latest.get(id);
    if (!previous || previous.updated < item.updated) latest.set(id, item);
  }
  return latest;
}

function queryIncident(query: QuerySample, incidents: Map<string, Incident>) {
  const match = incidents.get(JSON.stringify([query.target, query.key]));
  return match ? (
    <a
      className="text-link"
      href={`/incidents?ref=${encodeURIComponent(match.ref)}`}
    >
      Inspect incident {match.ref}
    </a>
  ) : null;
}

function queryHealth(query: QuerySample, fresh: boolean): Health {
  if (!fresh || query.stale) return 'stale';
  if (query.healthy == null) return 'unknown';
  return query.healthy ? 'healthy' : 'warning';
}

export function QueriesPage() {
  const { data, isError } = useSnapshot();
  const [limit, setLimit] = useState(20);
  if (!data) return null;
  const fresh = !isError && data.monitor.status === 'running';
  const incidents = latestQueryIncidents([
    ...data.incidents,
    ...(data.repair_incidents ?? []),
  ]);
  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2>Query observations</h2>
          <p>
            Recorded interval averages. Viewing this page does not execute SQL.
          </p>
          {data.history_limited ? (
            <p>
              Cloud history is limited. Open the local dashboard for all
              recorded samples.
            </p>
          ) : null}
        </div>
      </div>
      {data.queries.slice(0, limit).map((query, index) => (
        <article
          className="query-card"
          key={`${query.target}-${query.key}-${query.checked}-${index}`}
        >
          <div className="query-heading">
            <strong>{query.name}</strong>
            <Badge status={queryHealth(query, fresh)} />
          </div>
          <div className="query-meta">
            <span>
              Interval average{' '}
              <strong>
                {typeof query.evidence.interval_mean_ms === 'number'
                  ? `${number(query.evidence.interval_mean_ms, 2)} ms`
                  : 'No sample'}
              </strong>
            </span>
            <span>
              Calls{' '}
              <strong>
                {typeof query.evidence.interval_calls === 'number'
                  ? number(query.evidence.interval_calls)
                  : 'No sample'}
              </strong>
            </span>
            <span>Recorded {timestamp(query.checked, data.timezone)}</span>
            {queryIncident(query, incidents)}
          </div>
          <Disclosure
            label={
              <span>
                View SQL · {query.name} ·{' '}
                {String(query.evidence.query || 'No SQL').slice(0, 60)}
              </span>
            }
          >
            <pre>
              {typeof query.evidence.query === 'string'
                ? query.evidence.query
                : 'No SQL text recorded.'}
            </pre>
          </Disclosure>
        </article>
      ))}
      {!data.queries.length && !data.history_limited ? (
        <Empty title="No query samples recorded">
          Enabled database targets report interval averages once enough query
          calls have been observed.
        </Empty>
      ) : null}
      {data.queries.length > limit ? (
        <div className="load-more">
          <Button
            variant="outline"
            size="lg"
            onClick={() => setLimit((value) => value + 20)}
          >
            Show more queries
          </Button>
          <span>
            {Math.min(limit, data.queries.length)} of {data.queries.length}{' '}
            recorded samples shown
          </span>
        </div>
      ) : null}
    </section>
  );
}
