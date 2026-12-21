import type {
  CodeReview,
  FindingAssessment,
  PullRequestReview,
} from '../../types';

export const severities = ['High', 'Medium', 'Low', 'Unrated'];
export const categories = [
  'Security',
  'Correctness',
  'Reliability',
  'Performance',
  'Testing',
  'Maintainability',
  'Uncategorized',
];
export const noFilters = {
  severity: 'all',
  category: 'all',
  rating: 'all',
  search: '',
};

export function parseFinding(raw: string) {
  const legacy = /^(High|Medium|Low) — (.+?:\d[\d,–-]* — .+)$/.exec(raw);
  if (legacy)
    return {
      raw,
      severity: legacy[1],
      category: 'Uncategorized',
      detail: legacy[2],
    };
  const tags = /^\[([A-Za-z]+)\]\[([A-Za-z]+)\]\s+/.exec(raw);
  if (
    !tags ||
    !severities.slice(0, 3).includes(tags[1]) ||
    !categories.slice(0, -1).includes(tags[2])
  ) {
    return { raw, severity: 'Unrated', category: 'Uncategorized', detail: raw };
  }
  return {
    raw,
    severity: tags[1],
    category: tags[2],
    detail: raw.slice(tags[0].length),
  };
}

type RankedFinding = ReturnType<typeof parseFinding> & {
  assessment?: FindingAssessment;
  roles: Set<CodeReview['role']>;
  originals: string[];
};

const masked = /\[(?:redacted|omitted|line omitted)\]/;

// Preserve both independent verdicts, but present one task for an exact repeat.
// Never combine two reports just because masking left them with identical text.
export function rankedFindings(reviews: readonly CodeReview[] = []) {
  const items: RankedFinding[] = [];
  const seen = new Map<string, RankedFinding>();
  for (const review of reviews) {
    for (const [index, raw] of (review.findings ?? []).entries()) {
      const parsed = parseFinding(raw);
      const previous = seen.get(parsed.detail);
      if (!previous) {
        const item = {
          ...parsed,
          assessment: review.assessments?.[index],
          roles: new Set([review.role]),
          originals: [raw],
        };
        items.push(item);
        if (!masked.test(parsed.detail)) seen.set(parsed.detail, item);
        continue;
      }
      previous.roles.add(review.role);
      previous.originals.push(raw);
      if (
        severities.indexOf(parsed.severity) <
        severities.indexOf(previous.severity)
      ) {
        previous.severity = parsed.severity;
        if (previous.category !== 'Security')
          previous.category = parsed.category;
      }
      if (parsed.category === 'Security') previous.category = 'Security';
      if (previous.severity !== 'Unrated')
        previous.raw = `[${previous.severity}][${previous.category}] ${previous.detail}`;
    }
  }
  return items.sort(
    (a, b) =>
      severities.indexOf(a.severity) - severities.indexOf(b.severity) ||
      Number(b.category === 'Security') - Number(a.category === 'Security'),
  );
}

// Share a row for the same line and category. Each differently worded report
// still has its own severity, fix, verification, filter matches and rating.
export function groupFindings(reviews: readonly CodeReview[]) {
  type Group = { primary: RankedFinding; related?: RankedFinding };
  const groups: Group[] = [];
  const waiting = new Map<string, Group[]>();
  for (const finding of rankedFindings(reviews)) {
    const { category, detail, roles } = finding;
    const location = /^([\w.-]+(?:\/[\w.-]+)*:[1-9]\d{0,8}) — /.exec(detail);
    if (
      !location ||
      roles.size !== 1 ||
      category === 'Uncategorized' ||
      masked.test(detail)
    ) {
      groups.push({ primary: finding });
      continue;
    }
    const key = location[1] + ' ' + category;
    const pending = waiting.get(key) ?? [];
    const other = pending[0];
    if (other && other.primary.roles.has('bugs') !== roles.has('bugs')) {
      other.related = finding;
      pending.shift();
    } else {
      const group = { primary: finding };
      groups.push(group);
      pending.push(group);
      waiting.set(key, pending);
    }
  }
  return groups;
}

export function filterReview(
  job: PullRequestReview,
  filters: typeof noFilters,
) {
  const { severity, category, rating, search } = filters;
  const query = search.trim().toLowerCase();
  if (severity === 'all' && category === 'all' && rating === 'all' && !query)
    return job;
  const matches = new Set(
    rankedFindings(job.reviews)
      .filter(
        (finding) =>
          (severity === 'all' || severity === finding.severity) &&
          (category === 'all' || category === finding.category) &&
          finding.raw.toLowerCase().includes(query),
      )
      .flatMap((finding) => finding.originals),
  );
  const reviews = job.reviews?.map((review) => {
    // Masked reports can share the same visible text but have different ratings.
    // Keep the assessment paired with its original position in this role.
    const keepIndex = (index: number) => {
      if (!matches.has(review.findings?.[index])) return false;
      if (rating === 'all') return true;
      const entry = review.assessments?.[index];
      return !!entry && (entry.decision ?? 'pending') === rating;
    };
    return {
      ...review,
      findings: (review.findings ?? []).filter((_, index) => keepIndex(index)),
      assessments: review.assessments?.filter((_, index) => keepIndex(index)),
    };
  });
  const securityWarning =
    rating === 'all' &&
    category === 'Security' &&
    severity === 'all' &&
    !query &&
    ((job.review_progress?.flagged_files ?? 0) > 0 ||
      reviews?.some((review) =>
        Object.values(review.security ?? {}).some(
          (status) => status === 'incomplete' || status === 'finding',
        ),
      ));
  return securityWarning || reviews?.some((review) => review.findings.length)
    ? { ...job, reviews }
    : null;
}
