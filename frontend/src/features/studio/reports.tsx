import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty";
import { AppLink } from "@/components/app-link";
import { DateTimeField } from "@/components/date-time-field";
import { useTimeFormat } from "@/components/timezone";
import { Hint } from "@/components/hint";
import { SelectMenu } from "@/components/select-menu";
import { Field, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Spinner } from "@/components/ui/spinner";
import { useRef, useState, type FormEvent } from "react";
import { Mascot } from "../../brand";
import { useStudioSelection } from "./selection";
import {
  ArrowLeft,
  ArrowRight,
  FileText,
  MessageSquare,
  Plus,
  Square,
  WandSparkles,
} from "lucide-react";
import {
  ErrorNotice,
  Feedback,
  RetryJob,
  ScopeLabel,
  Loading,
  Markdown,
  PageHeading,
  OlderRecords,
  ScopePicker,
  Sources,
  StatusBadge,
  WorkerState,
} from "./components";
import {
  customWindow,
  errorMessage,
  isActive,
  jobProgress,
  WORKSPACE,
  type CreatedWork,
  type Report,
  type Scope,
  type StudioOverview,
} from "./model";
import {
  useReport,
  useStudio,
  useStudioAction,
  useStudioCollection,
} from "./queries";

function ReportComposer({
  onCreated,
}: {
  onCreated: (report: Report) => void;
}) {
  const [scope, setScope] = useState<Scope>(WORKSPACE);
  const [period, setPeriod] = useState<"day" | "week" | "custom">("day");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [title, setTitle] = useState("");
  const [prompt, setPrompt] = useState("");
  const [validation, setValidation] = useState<string | null>(null);
  const create = useStudioAction<CreatedWork>();
  const submitting = useRef(false);
  function submit(event: FormEvent) {
    event.preventDefault();
    if (submitting.current) return;
    setValidation(null);
    try {
      const window = period === "custom" ? customWindow(start, end) : {};
      submitting.current = true;
      create.mutate(
        {
          name: "report_create",
          payload: {
            scope,
            period,
            ...window,
            ...(title.trim() ? { title: title.trim() } : {}),
            prompt: prompt.trim(),
          },
        },
        {
          onSuccess: (result) => {
            if (result.report) onCreated(result.report);
          },
          onSettled: () => {
            submitting.current = false;
          },
        },
      );
    } catch (error) {
      setValidation(errorMessage(error));
    }
  }
  return (
    <section className="panel studio-report-composer">
      <div className="studio-section-heading">
        <h2>Generate a report</h2>
        <p className="muted">
          Summarize recorded evidence for a scope and period.
        </p>
      </div>
      <form className="studio-form" onSubmit={submit} noValidate>
        <FieldGroup>
          <div className="studio-form-row">
            <ScopePicker scope={scope} onChange={setScope} id="report-scope" />
            <Field className="studio-field">
              <FieldLabel htmlFor="report-period">Reporting period</FieldLabel>
              <SelectMenu
                id="report-period"
                aria-label="Reporting period"
                value={period}
                onValueChange={(value) => setPeriod(value as typeof period)}
                options={[
                  { value: "day", label: "Past day" },
                  { value: "week", label: "Past week" },
                  { value: "custom", label: "Custom window" },
                ]}
              />
            </Field>
          </div>
          {period === "custom" ? (
            <div className="studio-date-range">
              <DateTimeField
                id="report-start"
                label="Start time"
                value={start}
                onChange={setStart}
              />
              <DateTimeField
                id="report-end"
                label="End time"
                value={end}
                onChange={setEnd}
              />
            </div>
          ) : null}
          <Field className="studio-field">
            <FieldLabel htmlFor="report-title">
              Title <span className="muted">optional</span>
            </FieldLabel>
            <Input
              id="report-title"
              maxLength={120}
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              placeholder="Operations report"
            />
          </Field>
          <Field className="studio-field">
            <FieldLabel htmlFor="report-prompt">
              Focus <span className="muted">optional</span>
            </FieldLabel>
            <Textarea
              id="report-prompt"
              rows={3}
              maxLength={4000}
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
              placeholder="What should this report examine?"
            />
          </Field>
          <p className="studio-small muted">
            Reports describe recorded coverage and gaps. A report does not
            establish historical uptime.
          </p>
          {validation ? (
            <div className="studio-field-error" role="alert">
              {validation}
            </div>
          ) : null}
          {create.error ? <ErrorNotice error={create.error} /> : null}
          <Button type="submit" size="lg" disabled={create.isPending}>
            {create.isPending ? (
              <Spinner aria-hidden="true" data-icon="inline-start" />
            ) : (
              <Plus data-icon="inline-start" aria-hidden="true" />
            )}
            {create.isPending ? "Saving report job…" : "Generate report"}
          </Button>
        </FieldGroup>
      </form>
    </section>
  );
}
function ReportDetail({
  id,
  summary,
  visible,
  overview,
  onRetry,
  onBack,
}: {
  id: string;
  summary?: Report;
  visible: boolean;
  overview: StudioOverview;
  onRetry: (id: string) => void;
  onBack: () => void;
}) {
  const formatTime = useTimeFormat();
  const query = useReport(id, summary?.updated, visible);
  const cancel = useStudioAction();
  const improve = useStudioAction<CreatedWork>();
  const [improvement, setImprovement] = useState<CreatedWork | null>(null);
  const detail = query.data?.report;
  const report =
    summary && (!detail || summary.updated > detail.updated)
      ? { ...detail, ...summary }
      : (detail ?? summary);
  if (!report)
    return (
      <section className="panel studio-report-detail">
        <Button
          variant="ghost"
          size="lg"
          className="studio-back"
          onClick={onBack}
        >
          <ArrowLeft data-icon="inline-start" aria-hidden="true" />
          Back to reports
        </Button>
        {query.isPending ? (
          <Loading>Loading report…</Loading>
        ) : (
          <ErrorNotice
            error={query.error ?? new Error("Report unavailable.")}
            retry={() => void query.refetch()}
          />
        )}
      </section>
    );
  const detailIsCurrent = Boolean(detail && detail.updated >= report.updated);
  return (
    <article className="panel studio-report-detail">
      <header className="studio-report-header">
        <Button
          variant="ghost"
          size="icon-lg"
          className="studio-back"
          aria-label="Back to reports"
          onClick={onBack}
        >
          <ArrowLeft aria-hidden="true" />
        </Button>
        <div>
          <div className="studio-title-line">
            <h2>{report.title}</h2>
            <StatusBadge status={report.status} />
          </div>
          <p className="studio-small muted">
            <ScopeLabel scope={report.scope} /> ·{" "}
            {formatTime(report.window_start)} to {formatTime(report.window_end)}
          </p>
        </div>
        <Hint label="Open report conversation">
          <Button asChild variant="ghost" size="icon-lg">
            <AppLink
              href={`/studio?session=${report.session_id}`}
              aria-label="Open report conversation"
            >
              <MessageSquare aria-hidden="true" />
            </AppLink>
          </Button>
        </Hint>
      </header>
      <div className="studio-report-body">
        {report.status === "succeeded" &&
        !detailIsCurrent &&
        (query.isPending || query.isFetching) ? (
          <Loading>Loading report…</Loading>
        ) : null}
        {query.error ? (
          <ErrorNotice error={query.error} retry={() => void query.refetch()} />
        ) : null}
        {query.isError && !detail ? (
          <p className="muted">
            Saved report details are unavailable. Try the read again.
          </p>
        ) : null}
        {isActive(report.status) ? (
          <div className="studio-report-pending">
            <Mascot pose={report.status === "queued" ? "waiting" : "glasses"} />
            <h3>
              {overview.worker.status === "stale"
                ? "Waiting for Studio"
                : report.status === "queued"
                  ? "Report is queued"
                  : "Report is being written"}
            </h3>
            <p>
              {jobProgress(overview.worker, report.status, formatTime)} You can leave and
              return later.
            </p>
            <Button
              variant="outline"
              size="lg"
              disabled={cancel.isPending || cancel.isSuccess}
              onClick={() =>
                cancel.mutate({
                  name: "job_cancel",
                  payload: { job_id: report.job_id },
                })
              }
            >
              <Square data-icon="inline-start" aria-hidden="true" />
              {cancel.isPending
                ? "Cancelling…"
                : cancel.isSuccess
                  ? "Checking job status…"
                  : "Cancel job"}
            </Button>
          </div>
        ) : null}
        {report.error ? <ErrorNotice error={new Error(report.error)} /> : null}
        {["failed", "interrupted"].includes(report.status) &&
        !overview.sessions.some(
          (session) =>
            session.id === report.session_id &&
            (session.archived || session.active_job_id),
        ) &&
        !overview.reports.some(
          (other) =>
            other.session_id === report.session_id &&
            other.created > report.created,
        ) ? (
          <RetryJob
            id={report.job_id}
            onSaved={({ report }) => {
              if (report) onRetry(report.id);
            }}
          />
        ) : null}
        {report.content ? (
          <Markdown>{report.content}</Markdown>
        ) : query.isSuccess &&
          detailIsCurrent &&
          detail &&
          (detail.content === null || detail.content === "") &&
          !isActive(report.status) &&
          !report.error ? (
          <p className="muted">No report content was recorded for this job.</p>
        ) : null}
        {cancel.error ? <ErrorNotice error={cancel.error} /> : null}
        {report.sources?.length ? (
          <Sources sources={report.sources} title="Report evidence" />
        ) : null}
      </div>
      <footer className="studio-report-footer">
        <div className="studio-small muted">
          Saved {formatTime(report.updated)} · Preference revision{" "}
          {report.preference_revision}
        </div>
        {report.status === "succeeded" && report.content ? (
          <>
            <Feedback type="report" id={report.id} rating={report.feedback} />
            <div className="studio-report-improve">
              <Button
                variant="outline"
                size="lg"
                disabled={improve.isPending || Boolean(improvement)}
                onClick={() =>
                  improve.mutate(
                    {
                      name: "improvement_create",
                      payload: { scope: report.scope, report_id: report.id },
                    },
                    { onSuccess: setImprovement },
                  )
                }
              >
                {improve.isPending ? (
                  <Spinner aria-hidden="true" data-icon="inline-start" />
                ) : (
                  <WandSparkles data-icon="inline-start" aria-hidden="true" />
                )}
                {improvement ? "Improvement job saved" : "Propose improvements"}
              </Button>
              <span className="studio-small muted">
                Proposals need your review in Workflow.
              </span>
            </div>
            {improvement ? (
              <AppLink
                className="studio-inline-link"
                href={`/studio?session=${improvement.session.id}`}
              >
                Open improvement session{" "}
                <ArrowRight size={14} aria-hidden="true" />
              </AppLink>
            ) : null}
            {improve.error ? <ErrorNotice error={improve.error} /> : null}
          </>
        ) : null}
      </footer>
    </article>
  );
}
function SavedReports({
  data,
  selectedId,
  onSelect,
}: {
  data: StudioOverview;
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const formatTime = useTimeFormat();
  const reports = useStudioCollection(
    "reports",
    data.reports,
    data.has_more.reports,
  );
  return (
    <section className="panel studio-saved-reports" tabIndex={-1}>
      <div className="studio-section-heading">
        <h2>
          Saved reports <span className="muted">{reports.items.length}</span>
        </h2>
      </div>
      {reports.items.length ? (
        <div className="studio-report-list">
          {reports.items.map((report) => (
            <Button
              variant="ghost"
              type="button"
              key={report.id}
              onClick={() => onSelect(report.id)}
              className="studio-report-list-item"
              aria-pressed={selectedId === report.id}
            >
              <span className="studio-report-list-icon">
                <FileText size={16} aria-hidden="true" />
              </span>
              <span className="studio-report-list-text">
                <strong>{report.title}</strong>
                <span>
                  <ScopeLabel scope={report.scope} /> ·{" "}
                  {formatTime(report.created)}
                </span>
              </span>
              <StatusBadge status={report.status} />
            </Button>
          ))}
        </div>
      ) : (
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <FileText aria-hidden="true" />
            </EmptyMedia>
            <EmptyTitle>No saved reports</EmptyTitle>
            <EmptyDescription>
              Generate a report from the application evidence OpsWatch has
              recorded.
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      )}
      <OlderRecords
        label="reports"
        more={reports.hasMore}
        loading={reports.isLoading}
        error={reports.error}
        load={reports.loadOlder}
      />
    </section>
  );
}
export function ReportsPage() {
  const query = useStudio();
  const {
    selected,
    mobileDetail,
    visible,
    stage,
    select,
    selectCreated,
    back,
  } = useStudioSelection("report");
  const data = query.data;
  return (
    <div className="studio-page">
      <PageHeading
        title="Reports"
        action={data ? <WorkerState compact worker={data.worker} /> : null}
      >
        Saved operational reports, grounded in recorded evidence.
      </PageHeading>
      {query.isPending ? (
        <Loading />
      ) : query.isError && !data ? (
        <ErrorNotice error={query.error} retry={() => void query.refetch()} />
      ) : data ? (
        <>
          {query.error ? (
            <ErrorNotice
              error={query.error}
              retry={() => void query.refetch()}
            />
          ) : null}
          <div
            ref={stage}
            className={`studio-reports-grid ${mobileDetail ? "show-detail" : ""}`}
          >
            <div className="studio-reports-sidebar">
              <ReportComposer
                onCreated={(report) => selectCreated(report.id)}
              />
              <SavedReports
                data={data}
                selectedId={selected}
                onSelect={select}
              />
            </div>
            <div className="studio-report-detail-wrap">
              {selected ? (
                <ReportDetail
                  key={selected}
                  visible={visible}
                  id={selected}
                  overview={data}
                  onRetry={selectCreated}
                  summary={data.reports.find(
                    (report) => report.id === selected,
                  )}
                  onBack={back}
                />
              ) : (
                <section className="panel studio-report-placeholder">
                  <Mascot pose="glasses" size={96} />
                  <h2>Read a saved report</h2>
                  <p>
                    Select a report to inspect its findings, coverage, and
                    source references.
                  </p>
                </section>
              )}
            </div>
          </div>
        </>
      ) : null}
    </div>
  );
}
