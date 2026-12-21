import { Disclosure } from '@/components/disclosure';
import { Button } from '@/components/ui/button';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Check } from 'lucide-react';
import { request } from '../../api';
import { Badge } from '../../components';
import { keyed, severityTone } from '../../severity';
import type { CodeReview, FindingAssessment } from '../../types';
import { ReviewSecurity } from './review-security';
import { groupFindings } from './review-triage';

const verdicts = {
  pass: { status: 'healthy', label: 'Passed' },
  changes_requested: { status: 'warning', label: 'Changes requested' },
  blocked: { status: 'warning', label: 'Blocked' },
};
const visibleOnly = {
  status: 'unknown',
  label: 'No findings in visible changes',
};

type RankedFinding = ReturnType<typeof groupFindings>[number]['primary'];

function LocalRating({ id, decision }: Readonly<FindingAssessment>) {
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: (next: FindingAssessment['decision']) =>
      request('/api/reviews/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id, previous: decision, decision: next }),
      }),
    retry: false,
    onSettled: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: ['snapshot'] }),
        client.invalidateQueries({ queryKey: ['outcomes'] }),
      ]),
  });
  const choices = [
    ['confirmed', 'Confirmed'],
    ['false_positive', 'False positive'],
  ] as const;
  return (
    <div
      className="mt-3 flex flex-wrap items-center gap-1 text-xs text-muted-foreground"
      role="group"
      aria-label="Local rating"
    >
      <span className="mr-1">{save.isPending ? 'Saving…' : 'Local only'}</span>
      {choices.map(([value, label]) => (
        <Button
          type="button"
          key={value}
          variant={decision === value ? 'secondary' : 'ghost'}
          aria-pressed={decision === value}
          disabled={save.isPending}
          onClick={() => save.mutate(decision === value ? null : value)}
        >
          {decision === value ? <Check aria-hidden="true" /> : null}
          {label}
        </Button>
      ))}
      {save.error ? (
        <p role="alert" className="callout warning">
          {save.error.message}
        </p>
      ) : null}
    </div>
  );
}

function Finding({
  finding,
  expanded,
  sameLine = false,
}: {
  readonly finding: RankedFinding;
  readonly expanded: boolean;
  readonly sameLine?: boolean;
}) {
  const { raw, severity, category, detail, roles } = finding;
  const rating = finding.assessment ? (
    <LocalRating key={finding.assessment.id} {...finding.assessment} />
  ) : null;
  // Older reports have no structure to lay out. Show exactly what was recorded.
  const attribution =
    roles.size > 1
      ? 'Both reviewers'
      : roles.has('bugs')
        ? 'Bug review'
        : 'Code quality';
  if (severity === 'Unrated')
    return (
      <>
        <span>{attribution}</span>
        <p>{raw}</p>
        {rating}
      </>
    );
  const location =
    /^([\w.-]+(?:\/[\w.-]+)*(?::[1-9][\d,–-]*)?) (?:— |(?=\[redacted\]))/.exec(
      detail,
    );
  const text = detail.slice(location?.[0].length ?? 0);
  const parts = /^(.*?) Fix: (.*?) Verify: (.+)$/.exec(text);
  return (
    <>
      <div className="finding-meta">
        <strong className={severityTone(severity)}>
          {severity} · {category}
        </strong>
        {location && !sameLine ? <code>{location[1]}</code> : null}
        <span>{attribution}</span>
      </div>
      <p className="finding-problem">{parts ? parts[1] : text}</p>
      {parts ? (
        <Disclosure label="Fix and verification" defaultOpen={expanded}>
          <dl className="finding-steps">
            <div>
              <dt>Fix</dt>
              <dd>{parts[2]}</dd>
            </div>
            <div>
              <dt>Verify</dt>
              <dd>{parts[3]}</dd>
            </div>
          </dl>
        </Disclosure>
      ) : null}
      {rating}
    </>
  );
}

function Findings({
  reviews,
  limited,
}: {
  readonly reviews: readonly CodeReview[];
  readonly limited: boolean;
}) {
  const items = keyed(groupFindings(reviews), ({ primary }) => primary.raw);
  return (
    <div className="review-findings">
      {reviews.map((review) => (
        <div key={review.role} className="review-summary">
          <div className="review-verdict">
            <strong>
              {review.role === 'bugs' ? 'Bug review' : 'Code quality'}
            </strong>
            <Badge
              {...(limited && review.verdict === 'pass'
                ? visibleOnly
                : verdicts[review.verdict])}
            />
          </div>
          <p>{review.summary}</p>
          <ReviewSecurity review={review} />
        </div>
      ))}
      {items.length ? (
        <ul>
          {items.map(({ key, item: { primary, related } }, index) => (
            <li key={key}>
              <Finding finding={primary} expanded={index === 0} />
              {related ? (
                <div className="mt-4 border-l-2 border-border pl-3">
                  <Finding finding={related} expanded={false} sameLine />
                </div>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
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
