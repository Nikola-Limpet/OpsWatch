import { Spinner } from "@/components/ui/spinner";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SelectGroup, SelectItem, SelectLabel } from "@/components/ui/select";
import { Disclosure } from "@/components/disclosure";
import { Hint } from "@/components/hint";
import { SelectMenu } from "@/components/select-menu";
import { Field, FieldLabel } from "@/components/ui/field";
import { useEffect, useState, useContext, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { AppLink } from "@/components/app-link";
import { PageActions } from "@/components/page-actions";
import { useTimeFormat } from "@/components/timezone";
import {
  AlertCircle,
  Clock3,
  FileText,
  Info,
  ThumbsDown,
  ThumbsUp,
} from "lucide-react";
import ReactMarkdown from "react-markdown";
import { useSnapshot } from "../../api";
import { Mascot } from "../../brand";
import { age } from "../../components";
import {
  errorMessage,
  humanize,
  scopeName,
  type CreatedWork,
  type FeedbackRating,
  type InputCoverage,
  type Scope,
  type Source,
  type StudioContext,
  type StudioOverview,
} from "./model";
import { useStudioAction } from "./queries";

export function PageHeading({
  title,
  children,
  action,
}: {
  title: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  const target = useContext(PageActions);
  if (target) {
    return (
      <>
        {action && createPortal(action, target)}
        <p className="sr-only">{children}</p>
      </>
    );
  }
  return (
    <header className="studio-heading">
      <div>
        <h1>{title}</h1>
        <p>{children}</p>
      </div>
      {action}
    </header>
  );
}
export function Loading({
  children = "Loading saved work…",
}: {
  children?: ReactNode;
}) {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setSlow(true), 8000);
    return () => window.clearTimeout(timer);
  }, []);
  return (
    <div className="studio-loading" role="status">
      <Mascot pose="waiting" size={64} />
      <span>{children}</span>
      {slow ? (
        <span className="studio-small muted">
          Waiting for your computer to return saved work. This read can take up
          to a minute and won’t start an agent.
        </span>
      ) : null}
    </div>
  );
}
export function ErrorNotice({
  error,
  retry,
}: {
  error: unknown;
  retry?: () => void;
}) {
  return (
    <Alert className="studio-error" variant="destructive">
      <AlertCircle aria-hidden="true" />
      <AlertDescription>{errorMessage(error)}</AlertDescription>
      {retry ? (
        <Button variant="ghost" size="lg" onClick={retry}>
          Try again
        </Button>
      ) : null}
    </Alert>
  );
}
export function StatusBadge({ status }: { status: string }) {
  return (
    <Badge
      variant="secondary"
      className={`studio-status studio-status-${status}`}
    >
      {humanize(status)}
    </Badge>
  );
}
export function OlderRecords({
  label,
  more,
  loading,
  error,
  load,
}: {
  label: string;
  more: boolean;
  loading: boolean;
  error: unknown;
  load: () => void;
}) {
  if (!more && !error) return null;
  return (
    <div className="studio-older-records">
      {error ? <ErrorNotice error={error} /> : null}
      <Button
        variant="outline"
        size="lg"
        type="button"
        aria-label={`Load older ${label}`}
        disabled={loading}
        onClick={load}
      >
        {loading ? (
          <Spinner data-icon="inline-start" aria-hidden="true" />
        ) : null}
        {loading ? "Loading…" : `Load older ${label}`}
      </Button>
    </div>
  );
}
export function ScopePicker({
  scope,
  onChange,
  id = "studio-scope",
  disabled = false,
}: {
  scope: Scope;
  onChange: (scope: Scope) => void;
  id?: string;
  disabled?: boolean;
}) {
  const snapshot = useSnapshot();
  const value =
    scope.kind === "workspace" ? "workspace" : `${scope.kind}:${scope.id}`;
  return (
    <Field className="studio-select-label" orientation="horizontal">
      <FieldLabel htmlFor={id}>Scope</FieldLabel>
      <SelectMenu
        id={id}
        aria-label="Scope"
        value={value}
        disabled={disabled}
        onValueChange={(next) => {
          const [kind, ...identity] = next.split(":");
          onChange(
            kind === "workspace"
              ? { kind, id: null }
              : { kind: kind as "project" | "service", id: identity.join(":") },
          );
        }}
      >
        <SelectGroup>
          <SelectItem value="workspace">Whole workspace</SelectItem>
        </SelectGroup>
        {(snapshot.data?.projects?.length ?? 0) > 0 ? (
          <SelectGroup>
            <SelectLabel>Projects</SelectLabel>
            {snapshot.data?.projects.map((project) => (
              <SelectItem
                key={project.id}
                value={`project:${project.id}`}
              >
                {project.name}
              </SelectItem>
            ))}
          </SelectGroup>
        ) : null}
        {(snapshot.data?.services?.length ?? 0) > 0 ? (
          <SelectGroup>
            <SelectLabel>Services</SelectLabel>
            {snapshot.data?.services.map((service) => (
              <SelectItem
                key={service.id}
                value={`service:${service.id}`}
              >
                {service.name} · {service.environment}
              </SelectItem>
            ))}
          </SelectGroup>
        ) : null}
        {scope.kind !== "workspace" &&
        ![
          ...(snapshot.data?.projects ?? []),
          ...(snapshot.data?.services ?? []),
        ].some((item) => item.id === scope.id) ? (
          <SelectGroup>
            <SelectItem value={value}>
              {scopeName(scope, snapshot.data)}
            </SelectItem>
          </SelectGroup>
        ) : null}
      </SelectMenu>
    </Field>
  );
}
export function ScopeLabel({ scope }: { scope: Scope }) {
  const snapshot = useSnapshot();
  return <>{scopeName(scope, snapshot.data)}</>;
}
export function WorkerState({
  worker,
  compact = false,
}: {
  worker: StudioOverview["worker"];
  compact?: boolean;
}) {
  const formatTime = useTimeFormat();
  const labels = {
    running: "Worker online",
    stale: "Worker heartbeat stale",
    not_started: worker.queued ? "Waiting for first heartbeat" : "Worker idle",
  };
  const className = `studio-worker studio-worker-${worker.status}`;
  const label = (
    <>
      <span className="studio-worker-label">
        <span className="studio-state-dot" aria-hidden="true" />
        {labels[worker.status]}
      </span>
      {worker.queued > 0 ? <span>{worker.queued} queued</span> : null}
    </>
  );
  const limited = worker.budget?.available === 0;
  const warning = worker.settings_invalid || worker.unreadable_records;
  const details = (
    <>
      {worker.last_cycle ? (
        <span>Last heartbeat {formatTime(worker.last_cycle)}</span>
      ) : null}
      {worker.settings_invalid ? (
        <span role="alert">
          Check the local configuration. Studio is showing the last valid settings.
        </span>
      ) : null}
      {worker.unreadable_records ? (
        <span role="alert">
          Some history could not be read. Inspect the local database before retrying.
        </span>
      ) : null}
      {worker.status === "stale" ? (
        <span>
          Check the local Studio worker. Saved work is still available.
        </span>
      ) : null}
      {limited && worker.budget ? (
        <span className="muted">
          {worker.budget.used}/{worker.budget.limit} hourly runs used
          {worker.budget.next_available_at
            ? ` · Next slot ${formatTime(worker.budget.next_available_at)}`
            : ""}
        </span>
      ) : null}
    </>
  );
  if (compact && (worker.last_cycle || worker.status === "stale" || limited || warning)) {
    return (
      <Disclosure
        className={`${className} studio-worker-compact`}
        label={
          <>
            {label}
            {limited ? <span>Hourly limit reached</span> : null}
            {warning ? <span>Needs attention</span> : null}
          </>
        }
      >
        <div className="studio-worker-details">{details}</div>
      </Disclosure>
    );
  }
  return (
    <span className={className}>
      {label}
      {details}
    </span>
  );
}
export function Sources({
  sources,
  title = "Context sources",
  total,
}: {
  sources: (Source | string)[];
  title?: string;
  total?: number;
}) {
  const formatTime = useTimeFormat();
  if (!sources.length)
    return <p className="studio-small muted">No source references recorded.</p>;
  return (
    <Disclosure
      className="disclosure-panel studio-sources"
      label={
        <>
          <FileText data-icon="inline-start" aria-hidden="true" />
          <span>{title}</span>
          <span className="muted">
            {sources.length}
            {total && total > sources.length ? ` / ${total}` : ""}
          </span>
        </>
      }
    >
      <ul>
        {sources.map((source, index) => (
          <li
            key={
              typeof source === "string"
                ? source
                : `${source.kind}:${source.id}:${index}`
            }
          >
            {typeof source === "string" ? (
              <code>{source}</code>
            ) : (
              <>
                <strong>{source.label || source.id}</strong>
                <span className="studio-source-meta">
                  {source.kind} · <code>{source.id}</code>
                </span>
                <span className="studio-source-meta">
                  {formatTime(source.observed_at)}
                  {source.stale ? " · Stale observation" : ""}
                </span>
              </>
            )}
          </li>
        ))}
      </ul>
    </Disclosure>
  );
}
export function Feedback({
  type,
  id,
  rating,
}: {
  type: "message" | "report" | "problem";
  id: string;
  rating?: FeedbackRating;
}) {
  const mutation = useStudioAction();
  const selected = rating ?? null;
  const rate = (rating: "helpful" | "unhelpful") =>
    mutation.mutate({
      name: "feedback",
      payload: { subject_type: type, subject_id: id, rating },
    });
  return (
    <div className="studio-feedback">
      <span className="studio-small muted">
        {selected ? "Feedback saved" : "Was this useful?"}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon-lg"
        aria-label="Helpful"
        aria-pressed={selected === "helpful"}
        disabled={mutation.isPending}
        onClick={() => rate("helpful")}
      >
        <ThumbsUp aria-hidden="true" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="icon-lg"
        aria-label="Unhelpful"
        aria-pressed={selected === "unhelpful"}
        disabled={mutation.isPending}
        onClick={() => rate("unhelpful")}
      >
        <ThumbsDown aria-hidden="true" />
      </Button>
      {mutation.error ? (
        <span role="alert" className="studio-feedback-error">
          {errorMessage(mutation.error)}
        </span>
      ) : null}
    </div>
  );
}
const markdownComponents = {
  a: ({ href, children }: { href?: string; children?: ReactNode }) => (
    <a href={href} target="_blank" rel="noreferrer noopener">
      {children}
    </a>
  ),
  img: ({ alt }: { alt?: string }) => (
    <span className="muted">{alt ? `[Image: ${alt}]` : "[Image omitted]"}</span>
  ),
};
export function Markdown({ children }: { children: string }) {
  return (
    <div className="studio-markdown">
      <ReactMarkdown skipHtml components={markdownComponents}>
        {children}
      </ReactMarkdown>
    </div>
  );
}
const inputLabels: Record<string, string> = {
  history: "Recent messages",
  feedback: "Saved feedback",
  existing_problems: "Open proposals",
  preference_items: "Preference items",
  preference_notes_characters: "Preference notes · characters",
  report_content_bytes: "Saved report · bytes",
};
function omissionLabel(value: string) {
  const labels: Record<string, string> = {
    history: "Conversation history",
    feedback: "Feedback records",
    existing_problems: "Existing proposals",
    "preference notes": "Preference notes",
    "preference principles": "Engineering principles",
    "preference stack": "Technology stack preferences",
    "preference review_focus": "Review focus preferences",
    "preference verification": "Verification expectations",
    "report content": "Saved report content",
    "report source summaries": "Report source summaries",
    "context services": "Recorded services",
    "context projects": "Recorded projects",
    "context checks": "Recorded checks",
    "context incidents": "Recorded incidents",
    "context queries": "Query observations",
    "context repairs": "Repair history",
  };
  return labels[value] ?? humanize(value);
}
function PromptCoverage({ coverage }: { coverage: InputCoverage }) {
  const metrics = Object.entries(inputLabels).filter(
    ([key]) =>
      ["history", "feedback", "existing_problems", "preference_items"].includes(
        key,
      ) ||
      coverage.available[key] > 0 ||
      coverage.included[key] > 0,
  );
  const count = (value: number | undefined) =>
    typeof value === "number" ? value.toLocaleString() : "?";
  return (
    <Disclosure
      className="disclosure-panel studio-input-coverage"
      defaultOpen={coverage.truncated}
      label={
        <>
          <span>Model input coverage</span>
          <span className={coverage.truncated ? "studio-warning" : "muted"}>
            {coverage.truncated ? "Limited" : "Recorded"}
          </span>
        </>
      }
    >
      <div className="studio-input-coverage-body">
        <p className="studio-small muted">Included / available for this run</p>
        <dl className="studio-input-counts">
          {metrics.map(([key, label]) => (
            <div key={key}>
              <dt>{label}</dt>
              <Hint
                label={
                  typeof coverage.selected[key] === "number"
                    ? `${count(coverage.selected[key])} selected before the input size limit`
                    : undefined
                }
              >
                <dd>
                  {count(coverage.included[key])}
                  {" / "}
                  <span className="muted">
                    {count(coverage.available[key])}
                  </span>
                </dd>
              </Hint>
            </div>
          ))}
        </dl>
        <p className="studio-input-size">
          {count(coverage.bytes)} / {count(coverage.limit_bytes)} bytes
        </p>
        {coverage.omissions.length ? (
          <div className="studio-input-omissions">
            <p>Omitted or shortened</p>
            <ul>
              {coverage.omissions.map((item) => (
                <li key={item}>{omissionLabel(item)}</li>
              ))}
            </ul>
          </div>
        ) : coverage.truncated ? (
          <p className="studio-small muted">
            Some available records were outside this run’s selected input.
          </p>
        ) : null}
      </div>
    </Disclosure>
  );
}
function ContextCount({
  available,
  included,
}: {
  readonly available?: number;
  readonly included?: number;
}) {
  if (available == null) return <dd className="muted">Unverified</dd>;
  if (available === 0) return <dd className="muted">None recorded</dd>;
  return (
    <dd>
      {included ?? "–"}
      <span className="muted"> / {available}</span>
    </dd>
  );
}

export function ContextPanel({
  context,
  preferences,
}: {
  context: StudioContext;
  preferences: StudioOverview["preferences"];
}) {
  const formatTime = useTimeFormat();
  const counts = context.coverage?.counts ?? {};
  const included = context.coverage?.included ?? {};
  const labels: Record<string, string> = {
    services: "Services",
    projects: "Projects",
    checks: "Checks",
    incidents: "Incidents",
    queries: "Query observations",
    repairs: "Repair history",
  };
  return (
    <aside className="panel studio-context" aria-label="Application context">
      <div className="studio-section-heading">
        <h2>Application context</h2>
        <span className="studio-small muted">
          <ScopeLabel scope={context.scope} />
        </span>
      </div>
      <section className="studio-context-section">
        <div className="studio-context-time">
          <Clock3 size={14} aria-hidden="true" />
          <span>
            {context.generated_at ? `Built ${formatTime(context.generated_at)} · ` : null}
            {context.generated_at
              ? age(context.generated_at)
              : "Evidence age unknown"}
          </span>
        </div>
        <dl className="studio-count-list">
          {Object.entries(labels).map(([key, label]) => (
            <div key={key}>
              <dt>{label}</dt>
              <ContextCount available={counts[key]} included={included[key]} />
            </div>
          ))}
        </dl>
        <p className="studio-small muted">
          Included / available in the recorded snapshot
        </p>
      </section>
      {context.pstack ? (
        <section className="studio-context-section">
          <div className="studio-section-title">
            <h3>Pstack playbook</h3>
            <a
              href={context.pstack.url}
              target="_blank"
              rel="noreferrer noopener"
            >
              Read source
            </a>
          </div>
          <p className="studio-pinned-playbook">
            {humanize(context.pstack.playbook)}
          </p>
          <p className="studio-small muted">
            Pinned revision <code>{context.pstack.revision.slice(0, 10)}</code>
          </p>
        </section>
      ) : null}
      <section className="studio-context-section">
        <Sources sources={context.sources ?? []} total={context.source_count} />
        <div className="studio-context-note">
          <Info size={16} aria-hidden="true" />
          <p>
            {context.coverage?.historical_measurements === false
              ? "Historical coverage is limited. Reports use recorded events and observations."
              : "Context uses recorded application evidence."}
          </p>
        </div>
        {context.coverage?.truncated ? (
          <p className="studio-small studio-warning">
            {context.coverage.prompt?.truncated
              ? "The model input omits some available information. Inspect its coverage below."
              : "Context is bounded. Some recorded evidence is omitted."}
          </p>
        ) : null}
        {context.coverage?.prompt ? (
          <PromptCoverage coverage={context.coverage.prompt} />
        ) : null}
        {[...(context.notes ?? []), ...(context.assumptions ?? [])].map(
          (note, i) => (
            <p className="studio-small muted" key={i}>
              {note}
            </p>
          ),
        )}
      </section>
      <section className="studio-context-section">
        <div className="studio-section-title">
          <h3>Your workflow</h3>
          <AppLink href="/workflow">Edit preferences</AppLink>
        </div>
        <ol className="studio-workflow-steps">
          {preferences.workflow.map((step) => (
            <li key={step}>
              <span>{humanize(step)}</span>
            </li>
          ))}
        </ol>
        <p className="studio-small muted">
          Preference revision {preferences.revision}
        </p>
      </section>
    </aside>
  );
}

export function RetryJob({
  id,
  onSaved,
}: {
  id: string;
  onSaved?: (work: CreatedWork) => void;
}) {
  const retry = useStudioAction<CreatedWork>();
  return (
    <div className="studio-retry">
      <Button
        variant="outline"
        disabled={retry.isPending || retry.isSuccess}
        onClick={() =>
          retry.mutate(
            { name: "job_retry", payload: { job_id: id } },
            { onSuccess: onSaved },
          )
        }
      >
        {retry.isPending
          ? "Saving retry…"
          : retry.isSuccess
            ? "Retry saved"
            : "Retry job"}
      </Button>
      <span className="studio-small muted">
        Uses one agent request with fresh evidence and the saved instructions.
        No repairs will run.
      </span>
      {retry.error ? <ErrorNotice error={retry.error} /> : null}
    </div>
  );
}
