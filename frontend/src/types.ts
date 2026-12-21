export type Health =
  | 'healthy'
  | 'warning'
  | 'critical'
  | 'unknown'
  | 'stale'
  | 'resolved'
  | 'quiet'
  | 'disabled';
export interface Check {
  kind: string;
  key?: string;
  title: string;
  checked: number | null;
  stale?: boolean;
  healthy: boolean | number | null;
  evidence: Record<string, unknown>;
}
export interface Service {
  id: string;
  name: string;
  kind?: string;
  provider: string;
  account?: string;
  environment: string;
  status: Health;
  checked: number | null;
  latency_ms: number | null;
  threshold_ms: number;
  url?: string | null;
  favicon?: string | null;
  enabled?: boolean;
  open_incidents?: number;
  checks: Check[];
}
export interface Project {
  id: string;
  name: string;
  enabled_count: number;
  services: Service[];
}
export interface Incident {
  id?: number;
  ref: string;
  target: string;
  key?: string;
  title: string;
  kind: string;
  status: string;
  severity: Health;
  opened: number;
  updated: number;
  occurrences?: number;
  evidence: Record<string, unknown>;
  next_step?: string;
  action?: string;
  repair?: { available: boolean; reason?: string };
  links?: { text: string; url: string }[];
}
export interface Investigation {
  id: string;
  incident: string;
  session_id: string;
  status: string;
  summary: string;
  updated: number;
  title?: string;
  service?: string;
}
export interface CodeReview {
  role: 'bugs' | 'quality';
  round: number;
  verdict: 'pass' | 'changes_requested' | 'blocked';
  summary: string;
  findings: string[];
}
export interface ReviewFix {
  id: string;
  status:
    | 'queued'
    | 'preparing'
    | 'coding'
    | 'validating'
    | 'reviewing'
    | 'publishing'
    | 'cancel_requested'
    | 'pushed'
    | 'blocked'
    | 'cancelled'
    | 'interrupted';
  summary: string;
  error?: string;
  failed_check?: string;
  review_round?: number;
  check_count?: number;
  review_note?: string;
  commit_url?: string;
  updated: number;
}
export interface PullRequestReview {
  pr_state?: 'merged' | 'closed' | null;
  id: string;
  fix?: { available: boolean; checks: number; job: ReviewFix | null };
  automatic?: boolean;
  superseded?: boolean;
  coverage_limited?: boolean;
  review_progress?: {
    batches: number;
    completed: number;
    files: number;
    omitted_files: number;
    masked_lines: number;
  } | null;
  comment_status?: 'pending' | 'posted' | 'failed' | 'skipped' | null;
  comment_url?: string | null;
  repository: string;
  number: number;
  pr_url: string;
  status:
    | 'queued'
    | 'reviewing'
    | 'passed'
    | 'partial'
    | 'changes_requested'
    | 'blocked'
    | 'interrupted';
  reviews?: CodeReview[];
  head_sha?: string | null;
  updated: number;
  error?: string | null;
}
export interface Repair {
  id: string;
  incident: string;
  status: string;
  summary?: string;
  error?: string | null;
  blocked_phase?: string | null;
  interrupted_phase?: string | null;
  retry_of?: string | null;
  retried_by?: string | null;
  prior_pr?: string | null;
  failed_check?: string | null;
  check_count?: number;
  commit_sha?: string | null;
  reviews?: CodeReview[];
  review_round?: number;
  legacy_destination?: boolean;
  reviewable?: boolean;
  superseded_by?: string | null;
  pr_url?: string | null;
  updated: number;
  target?: string;
  service?: string;
  title?: string;
}
export interface QuerySample extends Check {
  name: string;
  target?: string;
}
export interface Snapshot {
  generated_at: number;
  timezone: string;
  monitor: { status: string; last_cycle: number | null; restart_required?: boolean };
  review_worker?: { status: string; last_cycle?: number | null };
  repair_worker?: { status: string; last_cycle?: number | null };
  summary: {
    total: number;
    healthy: number;
    attention: number;
    unknown: number;
    open_incidents: number;
  };
  services: Service[];
  projects: Project[];
  selection_editable: boolean;
  incidents: Incident[];
  incidents_limit?: number;
  history_limited?: boolean;
  queries: QuerySample[];
  repairs: Repair[];
  review_repositories?: { id: string; github: string }[];
  pr_reviews?: PullRequestReview[];
  review_failed_deliveries?: number;
  auto_reviews?: {
    account?: string | null;
    post_comments?: boolean;
    enabled: boolean;
    interval_seconds: number;
    max_per_day: number;
    last_scan?: {
      checked: number;
      waiting?: number;
      failed: number;
      queued: number;
      finished_at: number;
      limit_reached: boolean;
    } | null;
  };
  investigations?: Investigation[];
  repair_incidents?: Incident[];
  automation?: {
    auto_fix?: boolean;
    daily_limit?: number;
    notifications?: 'all' | 'important';
    telegram_enabled?: boolean;
    telegram_unavailable?: boolean;
    warning_after_seconds?: number;
  };
}
