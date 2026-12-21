import { useState } from 'react';
import { Input } from '@/components/ui/input';
import { SelectMenu } from '@/components/select-menu';
import { Disclosure } from '@/components/disclosure';
import { Badge } from '../../components';
import type { CodeReview } from '../../types';

const verdicts = {
  pass: { status: 'healthy', label: 'Passed' },
  changes_requested: { status: 'warning', label: 'Changes requested' },
  blocked: { status: 'warning', label: 'Blocked' },
};
const visibleOnly = {
  status: 'unknown',
  label: 'No findings in visible changes',
};

// Current reports use Finding.render. Older reviews may only have a location
// or plain prose. Never infer severity or recommendations from that prose.
function parseFinding(text: string) {
  const tags = /^\[(High|Medium|Low)\]\[([^\]]+)\]\s+/.exec(text);
  const legacy = tags ? null : /^(High|Medium|Low) — /.exec(text);
  const body = text.slice(tags?.[0].length ?? legacy?.[0].length ?? 0);
  const location = /^(.+?:\d[\d,–-]*) — /.exec(body);
  const message = body.slice(location?.[0].length ?? 0);
  const start = tags ? message.indexOf(' Fix: ') : -1;
  const end = message.lastIndexOf(' Verify: ');
  return {
    text,
    severity: tags?.[1] ?? legacy?.[1],
    category: tags?.[2],
    location: location?.[1],
    problem: start < 0 ? message : message.slice(0, start),
    fix:
      start < 0
        ? null
        : message.slice(start + 6, end > start ? end : undefined),
    verify: start >= 0 && end > start ? message.slice(end + 9) : null,
  };
}

function FindingRow({
  item,
  expanded,
}: {
  readonly item: ReturnType<typeof parseFinding>;
  readonly expanded: boolean;
}) {
  const label = (
    <span className="finding-label">
      <span className="finding-meta">
        {item.severity && (
          <strong data-level={item.severity}>{item.severity}</strong>
        )}
        {item.location && <code>{item.location}</code>}
        {item.category && <span>{item.category}</span>}
      </span>
      <span>{item.problem}</span>
    </span>
  );
  if (!item.fix) return <li className="finding-plain">{label}</li>;
  return (
    <li>
      <Disclosure
        className="disclosure-panel"
        label={label}
        defaultOpen={expanded}
      >
        <dl className="finding-steps">
          <dt>Fix</dt>
          <dd>{item.fix}</dd>
          {item.verify && (
            <>
              <dt>Verify</dt>
              <dd>{item.verify}</dd>
            </>
          )}
        </dl>
      </Disclosure>
    </li>
  );
}

function Findings({
  reviews,
  limited,
}: {
  readonly reviews: readonly CodeReview[];
  readonly limited: boolean;
}) {
  const [query, setQuery] = useState('');
  const [level, setLevel] = useState('all');
  const groups = reviews.map((review) => {
    const occurrences = new Map<string, number>();
    const items = (review.findings ?? []).map((text) => {
      const count = (occurrences.get(text) ?? 0) + 1;
      occurrences.set(text, count);
      return { ...parseFinding(text), key: `${count}:${text}` };
    });
    return { review, items };
  });
  const all = groups.flatMap((group) => group.items);
  const levels = ['High', 'Medium', 'Low'].filter((value) =>
    all.some((item) => item.severity === value),
  );
  const filter = all.length > 4;
  const needle = filter ? query.trim().toLowerCase() : '';
  const severity = filter && levels.includes(level) ? level : 'all';
  return (
    <div className="review-findings">
      {filter && (
        <div className="finding-tools">
          <strong>{all.length} findings</strong>
          {levels.length > 0 && (
            <SelectMenu
              aria-label="Filter by severity"
              value={severity}
              onValueChange={setLevel}
              options={[
                { value: 'all', label: 'All severities' },
                ...levels.map((value) => ({
                  value,
                  label: `${value} (${all.filter((item) => item.severity === value).length})`,
                })),
              ]}
            />
          )}
          <Input
            type="search"
            aria-label="Search findings"
            placeholder="Search files or findings"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </div>
      )}
      {groups.map(({ review, items }) => {
        const matches = items.filter(
          (item) =>
            (severity === 'all' || item.severity === severity) &&
            item.text.toLowerCase().includes(needle),
        );
        return (
          <div key={review.role}>
            <div className="review-verdict">
              <strong>
                {review.role === 'bugs' ? 'Bug review' : 'Code quality'}
              </strong>
              <Badge
                {...(limited && review.verdict === 'pass'
                  ? visibleOnly
                  : verdicts[review.verdict])}
              />
              {items.length > 0 && (
                <span className="muted">
                  {matches.length === items.length
                    ? ''
                    : `${matches.length} of `}
                  {items.length} {items.length === 1 ? 'finding' : 'findings'}
                </span>
              )}
            </div>
            <p>{review.summary}</p>
            {items.length > 0 &&
              (matches.length ? (
                <ul>
                  {matches.map((item, index) => (
                    <FindingRow
                      key={item.key}
                      item={item}
                      expanded={index === 0 || !!needle}
                    />
                  ))}
                </ul>
              ) : (
                <p role="status">No matching findings.</p>
              ))}
          </div>
        );
      })}
    </div>
  );
}

export function ReviewFindings({
  reviews = [],
  reviewing,
  limited = false,
  round,
}: {
  readonly reviews?: readonly CodeReview[];
  readonly reviewing: boolean;
  readonly limited?: boolean;
  readonly round?: number;
}) {
  if (!reviews.length && !reviewing) return null;
  const current = Math.max(
    round ?? 1,
    ...reviews.map((review) => review.round),
  );
  const latest = reviews.filter((review) => review.round === current);
  const earlier = reviews.filter((review) => review.round < current);
  return (
    <section aria-label="Code review results" className="code-reviews">
      {reviewing || current > 1 ? (
        <p className="muted">
          Review round {current}
          {reviewing ? ` · ${latest.length} of 2 reviews recorded` : null}
        </p>
      ) : null}
      {latest.length ? <Findings reviews={latest} limited={limited} /> : null}
      {earlier.length ? (
        <Disclosure label="View first review round">
          <Findings reviews={earlier} limited={limited} />
        </Disclosure>
      ) : null}
    </section>
  );
}
