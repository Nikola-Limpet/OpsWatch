import { Disclosure } from '@/components/disclosure';
import { Badge } from '../../components';
import type { CodeReview } from '../../types';

const verdicts = {
  pass: 'Passed',
  changes_requested: 'Changes requested',
  blocked: 'Blocked',
};

function findingItems(findings: readonly string[]) {
  // Redaction can make two distinct findings read the same.
  const occurrences = new Map<string, number>();
  return findings.map((finding) => {
    const count = (occurrences.get(finding) ?? 0) + 1;
    occurrences.set(finding, count);
    return <li key={`${count}:${finding}`}>{finding}</li>;
  });
}

function Findings({ reviews }: { readonly reviews: readonly CodeReview[] }) {
  return (
    <div className="review-findings">
      {reviews.map((review) => (
        <div key={review.role}>
          <div className="review-verdict">
            <strong>
              {review.role === 'bugs' ? 'Bug review' : 'Code quality'}
            </strong>
            <Badge
              status={review.verdict === 'pass' ? 'healthy' : 'warning'}
              label={verdicts[review.verdict]}
            />
          </div>
          <p>{review.summary}</p>
          {review.findings?.length > 0 ? (
            <ul>{findingItems(review.findings)}</ul>
          ) : null}
        </div>
      ))}
    </div>
  );
}

export function ReviewFindings({
  reviews = [],
  reviewing,
  round,
}: {
  readonly reviews?: readonly CodeReview[];
  readonly reviewing: boolean;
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
      {latest.length ? <Findings reviews={latest} /> : null}
      {earlier.length ? (
        <Disclosure label="View first review round">
          <Findings reviews={earlier} />
        </Disclosure>
      ) : null}
    </section>
  );
}
