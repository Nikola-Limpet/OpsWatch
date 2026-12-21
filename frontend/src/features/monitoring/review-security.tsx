import type { CodeReview } from '../../types';

const controls = [
  ['access', 'Access control'],
  ['privacy', 'Data handling'],
  ['delivery', 'Build and dependencies'],
] as const;

export function ReviewSecurity({ review }: { readonly review: CodeReview }) {
  const checks = review.security;
  if (review.role !== 'quality' || !checks) return null;
  const relevant = controls.filter(([key]) => checks[key] !== 'unaffected');
  return (
    <div
      className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground"
      aria-label="Security review of visible changes"
      role="group"
    >
      <strong>Security</strong>
      {relevant.length ? (
        relevant.map(([key, label]) => {
          const status = checks[key];
          const reviewed = status === 'reviewed';
          return (
            <span key={key} className={reviewed ? undefined : 'warning'}>
              {label} ·{' '}
              {reviewed
                ? 'Reviewed'
                : status === 'finding'
                  ? 'Finding'
                  : 'Incomplete'}
            </span>
          );
        })
      ) : (
        <span>No relevant changes identified in visible code</span>
      )}
    </div>
  );
}
