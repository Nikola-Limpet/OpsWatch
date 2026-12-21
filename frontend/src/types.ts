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
export interface DeploymentRevision {
  deployment_id?: string | null;
  commit_sha?: string | null;
  repository?: string | null;
  branch?: string | null;
  state?: string | null;
  deployed_at?: number | null;
  matched_at?: number | null;
  observed_at?: number | null;
  source?: string | null;
  repair_ref?: string | null;
  incident_ref?: string | null;
  rollback?: boolean;
}
export interface TimelineStep {
  key: 'incident' | 'patch' | 'pr' | 'deployment' | 'verification' | 'recurrence';
  title: string;
  status: string;
  label: string;
  detail: string;
  at?: number | null;
  identifiers?: Record<string, string | number | boolean | null>;
}
export interface RecurrenceInfo {
  incident_ref: string;
  prior_incident_ref: string;
  prior_repair_ref: string;
  detected_at: number;
  after_verified_recovery: boolean;
  auto_repair_paused: boolean;
  alerted_at?: number | null;
  failing_revision?: DeploymentRevision | null;
  last_known_working_revision?: DeploymentRevision | null;
}
export interface IncidentTimeline {
  target: string;
  environment: string;
  incident_ref: string;
  repair_ref?: string | null;
  prior_incident_ref?: string | null;
  reviewed_commit?: string | null;
  merge_commit?: string | null;
  provider_revision?: DeploymentRevision | null;
  status: string;
  label: string;
  summary: string;
  manual_verification_required: boolean;
  verified_at?: number | null;
  last_known_working_revision?: DeploymentRevision | null;
  recurrence?: RecurrenceInfo | null;
  steps: TimelineStep[];
}
export interface RepairVerificationSummary {
  status: string;
  label: string;
  summary: string;
  environment: string;
  deployment_status?: string | null;
  manual_verification_required: boolean;
  verified_at?: number | null;
  provider_revision?: DeploymentRevision | null;
  last_known_working_revision?: DeploymentRevision | null;
  recurred_incident?: string | null;
  after_verified_recovery?: boolean;
  auto_repair_paused?: boolean;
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
  timeline?: IncidentTimeline | null;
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
type SecurityCheck = 'unaffected' | 'reviewed' | 'finding' | 'incomplete';
export interface FindingAssessment {
  id: string;
  decision: 'confirmed' | 'false_positive' | null;
}

export interface CodeReview {
  assessments?: FindingAssessment[];
  security?: Record<'access' | 'privacy' | 'delivery', SecurityCheck>;
  role: 'bugs' | 'quality';
  round: number;
  verdict: 'pass' | 'changes_requested' | 'blocked';
  summary: string;
  findings: string[];
}
export type NightlyThreads = Partial<
  Record<'coding' | 'bugs' | 'quality' | 'bugs2' | 'quality2', string>
>;

export interface NightlyJob {
  id: string;
  nightly_threads?: NightlyThreads;
  nightly_thread_history?: Partial<
    Record<keyof NightlyThreads, readonly { call: number; path: string }[]>
  >;
}

export interface ReviewFix extends NightlyJob {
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
export interface ReviewCallTiming {
  timed_calls?: number;
  total_call_ms?: number;
  slowest_call_ms?: number;
}
export interface PullRequestReview extends NightlyJob {
  local_metrics?: ReviewCallTiming & {
    model?: string;
    stop_reason?: string;
    queue_wait_ms?: number;
    elapsed_ms: number;
    to_findings_ms?: number;
    calls: number;
    nightly_calls?: number;
    usage_calls?: number;
    input_tokens?: number;
    cached_input_tokens?: number;
    output_tokens?: number;
  };
  pr_state?: 'merged' | 'closed' | null;
  open_observed_at?: number | null;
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
    flagged_files?: number;
    lock_files?: number;
    binary_files?: number;
    filtered_files?: number;
    generated_files?: number;
    corrections?: number;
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
export interface ScanFinding {
  kind: 'dependency' | 'configuration' | 'credential' | 'workflow' | 'asset';
  severity: 'critical' | 'high' | 'medium' | 'low' | 'unknown';
  rule: string;
  path: string;
  line?: number | null;
  title?: string;
  package?: string;
  installed?: string;
  fixed?: string | null;
}
export interface RepositoryScan {
  id: string;
  repository: string;
  base: string;
  updated: number;
  status: 'queued' | 'preparing' | 'scanning' | 'interrupted' | 'failed' | 'partial' | 'complete';
  head_sha?: string | null;
  error?: string | null;
  warnings?: string[];
  summary_only?: boolean;
  files?: number;
  omitted_files?: number;
  binary_files?: number;
  checked_assets?: number;
  configs?: number;
  database_updated?: number | null;
  manifests?: number;
  checked_manifests?: number;
  packages?: number;
  unresolved?: number;
  unresolved_paths?: string[];
  inventory?: { path: string; packages: number }[];
  finding_count?: number;
  by_severity?: Partial<Record<ScanFinding['severity'], number>>;
  by_kind?: Partial<Record<ScanFinding['kind'], number>>;
  findings?: ScanFinding[];
}
export interface Repair extends NightlyJob {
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
  merge_commit_sha?: string | null;
  merged_at?: number | null;
  reviews?: CodeReview[];
  review_round?: number;
  legacy_destination?: boolean;
  reviewable?: boolean;
  superseded_by?: string | null;
  pr_url?: string | null;
  verification?: RepairVerificationSummary | null;
  updated: number;
  target?: string;
  service?: string;
  title?: string;
}
export interface QuerySample extends Check {
  history?: [number, number][];
  name: string;
  target?: string;
}
export interface Snapshot {
  local_outcomes?: boolean;
  /** Null until a relay receives its first snapshot from the local monitor. */
  generated_at: number | null;
  timezone: string;
  monitor: {
    status: string;
    last_cycle: number | null;
    restart_required?: boolean;
    /** Older snapshots omit this. Null means the worker could not read its delay marker. */
    verification_deferred?: boolean | null;
    verification_delay_seconds?: number;
  };
  review_worker?: {
    status: string;
    last_cycle?: number | null;
    advisories?: {
      status: 'current' | 'missing' | 'stale' | 'unavailable';
      updated_at: number | null;
    } | null;
  };
  repair_worker?: { status: string; last_cycle?: number | null };
  studio_worker?: { status: string; last_cycle?: number | null };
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
  repository_scans?: RepositoryScan[];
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
