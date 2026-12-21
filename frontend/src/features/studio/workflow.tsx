import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty";
import { AppLink } from "@/components/app-link";
import { Disclosure } from "@/components/disclosure";
import { SelectMenu } from "@/components/select-menu";
import { useTimeFormat } from "@/components/timezone";
import { useSearchParam } from "@/lib/search-param";
import { Field, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Spinner } from "@/components/ui/spinner";
import { useEffect, useState, type FormEvent } from "react";
import { useForm } from "@tanstack/react-form";
import { Badge as StatusTag } from "../../components";
import { sentenceCase, severityTone } from "../../severity";
import {
  ArrowRight,
  Check,
  ClipboardList,
  Save,
  WandSparkles,
} from "lucide-react";
import {
  ErrorNotice,
  Feedback,
  ScopeLabel,
  Loading,
  PageHeading,
  OlderRecords,
  ScopePicker,
  Sources,
  StatusBadge,
  WorkerState,
} from "./components";
import {
  humanize,
  preferenceLines,
  problemStates,
  validatePreferenceLines,
  WORKSPACE,
  type CreatedWork,
  type Preferences,
  type Problem,
  type ProblemStatus,
  type Scope,
} from "./model";
import {
  useReloadStudio,
  useStudio,
  useStudioAction,
  useStudioCollection,
} from "./queries";

const stateOptions = problemStates.map((value) => ({
  value,
  label: sentenceCase(humanize(value)),
}));
import { PstackGuide } from "./pstack";
import { WorkflowBoard } from "./workflow-board";

type PreferenceFields =
  "principles" | "stack" | "review_focus" | "verification" | "notes";
const listFields: {
  name: Exclude<PreferenceFields, "notes">;
  label: string;
  hint: string;
}[] = [
  {
    name: "principles",
    label: "Engineering principles",
    hint: "One principle per line.",
  },
  {
    name: "stack",
    label: "Technology stack",
    hint: "Languages, frameworks, and infrastructure you want agents to consider.",
  },
  {
    name: "review_focus",
    label: "Review focus",
    hint: "What should receive extra scrutiny?",
  },
  {
    name: "verification",
    label: "Verification expectations",
    hint: "Checks you expect before work is reported complete.",
  },
];
function preferenceValues(preferences: Preferences) {
  return {
    principles: preferences.principles.join("\n"),
    stack: preferences.stack.join("\n"),
    review_focus: preferences.review_focus.join("\n"),
    verification: preferences.verification.join("\n"),
    notes: preferences.notes,
  };
}
function preferenceSummary(preferences: Preferences) {
  return listFields
    .filter(({ name }) => preferences[name].length)
    .map(({ name, label }) => `${label} ${preferences[name].length}`)
    .join(" · ");
}
function PreferenceEditor({ preferences }: { preferences: Preferences }) {
  const [base, setBase] = useState(preferences);
  const [saved, setSaved] = useState(false);
  const save = useStudioAction<{ preferences: Preferences }>();
  const refresh = useReloadStudio();
  const form = useForm({
    defaultValues: preferenceValues(base),
    onSubmit: async ({ value }) => {
      setSaved(false);
      try {
        const result = await save.mutateAsync({
          name: "preferences_update",
          payload: {
            revision: base.revision,
            principles: preferenceLines(value.principles),
            stack: preferenceLines(value.stack),
            review_focus: preferenceLines(value.review_focus),
            verification: preferenceLines(value.verification),
            notes: value.notes.trim(),
          },
        });
        if (result.preferences) {
          setBase(result.preferences);
          form.reset(preferenceValues(result.preferences));
        }
        setSaved(true);
      } catch {
        /* The form keeps this draft and the API error is shown below. */
      }
    },
  });
  async function reload() {
    try {
      const current = (await refresh.mutateAsync()).preferences;
      setBase(current);
      form.reset(preferenceValues(current));
      save.reset();
      setSaved(false);
    } catch {
      /* Keep the draft when the saved revision cannot be loaded. */
    }
  }
  return (
    <Disclosure
      className="panel workflow-reference"
      label={
        <>
          <strong>Engineering preferences</strong>
          <Badge variant="outline">Revision {base.revision}</Badge>
          <span className="muted">{preferenceSummary(base)}</span>
        </>
      }
    >
      <p className="muted workflow-reference-intro">
        Investigations, reports and proposals include all of these. Code fixes
        and reviews use your principles, review focus and verification. See PR
        findings in <AppLink className="text-link" href="/reviews">
          Agent reviews
        </AppLink>.
      </p>
      <form
        className="studio-form"
        onSubmit={(event) => {
          event.preventDefault();
          event.stopPropagation();
          void form.handleSubmit();
        }}
      >
        <FieldGroup>
          {preferences.revision !== base.revision ? (
            <div className="studio-revision-notice" role="status">
              <p>
                A newer preference revision is saved. Your draft still uses
                revision {base.revision}.
              </p>
              <Button
                variant="ghost"
                size="lg"
                type="button"
                disabled={refresh.isPending}
                onClick={() => void reload()}
              >
                {refresh.isPending ? "Loading…" : "Reload saved preferences"}
              </Button>
            </div>
          ) : null}
          {listFields.map(({ name, label, hint }) => (
            <form.Field
              key={name}
              name={name}
              validators={{
                onChange: ({ value }) => validatePreferenceLines(value),
              }}
            >
              {(field) => (
                <Field
                  className="studio-field"
                  data-invalid={field.state.meta.errors.length > 0}
                >
                  <FieldLabel htmlFor={`preference-${name}`}>
                    {label}
                  </FieldLabel>
                  <Textarea
                    id={`preference-${name}`}
                    aria-label={label}
                    value={field.state.value}
                    onChange={(event) => {
                      setSaved(false);
                      field.handleChange(event.target.value);
                    }}
                    onBlur={field.handleBlur}
                    rows={name === "stack" ? 3 : 4}
                    aria-invalid={field.state.meta.errors.length > 0}
                    aria-describedby={`preference-${name}-help`}
                  />
                  <small id={`preference-${name}-help`} className="muted">
                    {hint} Up to 20 lines, 300 characters each.
                  </small>
                  {field.state.meta.errors.map((error, i) => (
                    <span className="studio-field-error" role="alert" key={i}>
                      {String(error)}
                    </span>
                  ))}
                </Field>
              )}
            </form.Field>
          ))}
          <form.Field name="notes">
            {(field) => (
              <Field className="studio-field">
                <FieldLabel htmlFor="preference-notes">
                  Additional notes
                </FieldLabel>
                <Textarea
                  id="preference-notes"
                  rows={4}
                  maxLength={4000}
                  value={field.state.value}
                  onChange={(event) => {
                    setSaved(false);
                    field.handleChange(event.target.value);
                  }}
                  onBlur={field.handleBlur}
                />
              </Field>
            )}
          </form.Field>
          {refresh.error ? <ErrorNotice error={refresh.error} /> : null}
          {save.error ? (
            <>
              <ErrorNotice error={save.error} />
              <Button
                variant="ghost"
                size="lg"
                type="button"
                disabled={refresh.isPending}
                onClick={() => void reload()}
              >
                {refresh.isPending ? "Loading…" : "Reload saved preferences"}
              </Button>
            </>
          ) : null}
          <div className="studio-form-footer">
            <form.Subscribe
              selector={(state) =>
                [state.canSubmit, state.isSubmitting] as const
              }
            >
              {([canSubmit, isSubmitting]) => (
                <Button
                  type="submit"
                  size="lg"
                  disabled={!canSubmit || isSubmitting}
                >
                  {isSubmitting ? (
                    <Spinner aria-hidden="true" data-icon="inline-start" />
                  ) : (
                    <Save data-icon="inline-start" aria-hidden="true" />
                  )}
                  {isSubmitting ? "Saving…" : "Save preferences"}
                </Button>
              )}
            </form.Subscribe>
            {saved ? (
              <span className="studio-save-confirmation" role="status">
                <Check size={14} aria-hidden="true" />
                Preferences saved
              </span>
            ) : null}
          </div>
          <p className="studio-small muted">
            Feedback informs new proposals. It never changes these preferences
            automatically.
          </p>
        </FieldGroup>
      </form>
    </Disclosure>
  );
}
function ImprovementComposer() {
  const [scope, setScope] = useState<Scope>(WORKSPACE);
  const [focus, setFocus] = useState("");
  const [created, setCreated] = useState<CreatedWork | null>(null);
  const create = useStudioAction<CreatedWork>();
  return (
    <section className="panel studio-improvement-composer">
      <div className="studio-section-heading">
        <h2>Look for recurring problems</h2>
        <p className="muted">
          An agent reads recorded incidents and your feedback, then proposes
          work that would prevent them from recurring.
        </p>
      </div>
      <form
        className="studio-form"
        onSubmit={(event) => {
          event.preventDefault();
          create.mutate(
            {
              name: "improvement_create",
              payload: { scope, focus: focus.trim() },
            },
            { onSuccess: setCreated },
          );
        }}
      >
        <FieldGroup>
          <ScopePicker
            scope={scope}
            onChange={setScope}
            id="improvement-scope"
          />
          <Field className="studio-field">
            <FieldLabel htmlFor="improvement-focus">
              Focus <span className="muted">optional</span>
            </FieldLabel>
            <Textarea
              id="improvement-focus"
              rows={3}
              maxLength={4000}
              value={focus}
              onChange={(event) => {
                setFocus(event.target.value);
                setCreated(null);
              }}
              placeholder="What should the agent examine?"
            />
          </Field>
          {create.error ? <ErrorNotice error={create.error} /> : null}
          <div className="studio-form-footer">
            <Button
              variant="outline"
              size="lg"
              type="submit"
              disabled={create.isPending}
            >
              {create.isPending ? (
                <Spinner aria-hidden="true" data-icon="inline-start" />
              ) : (
                <WandSparkles data-icon="inline-start" aria-hidden="true" />
              )}
              {create.isPending ? "Saving job…" : "Propose improvements"}
            </Button>
            {created ? (
              <AppLink
                className="studio-inline-link"
                href={`/studio?session=${created.session.id}`}
              >
                Open saved session <ArrowRight size={14} aria-hidden="true" />
              </AppLink>
            ) : null}
          </div>
          {created ? (
            <p className="studio-small muted" role="status">
              Improvement job saved. Proposals appear on this page when the local
              worker finishes.
            </p>
          ) : null}
        </FieldGroup>
      </form>
    </section>
  );
}
function ProblemReview({ problem }: { problem: Problem }) {
  const formatTime = useTimeFormat();
  const [base, setBase] = useState(problem);
  const [status, setStatus] = useState<ProblemStatus>(problem.status);
  const [notes, setNotes] = useState(problem.notes ?? "");
  const update = useStudioAction<{ problem: Problem }>();
  const refresh = useReloadStudio();
  const [saved, setSaved] = useState(false);
  const outdated = problem.revision !== base.revision;
  const noticeId = `problem-revision-${problem.id}`;
  async function reload() {
    try {
      const current = (await refresh.mutateAsync()).problems.find(
        (item) => item.id === problem.id,
      );
      if (!current)
        throw new Error("This proposal is no longer in the current snapshot.");
      setBase(current);
      setStatus(current.status);
      setNotes(current.notes ?? "");
      setSaved(false);
      update.reset();
    } catch {
      /* Preserve the review draft if loading fails. */
    }
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    setSaved(false);
    update.mutate(
      {
        name: "problem_update",
        payload: {
          problem_id: problem.id,
          revision: base.revision,
          status,
          notes: notes.trim(),
        },
      },
      {
        onSuccess: (result) => {
          if (result.problem) setBase(result.problem);
          setSaved(true);
        },
      },
    );
  }
  return (
    <article className="studio-problem-review">
      <header className="studio-problem-review-header">
        <div className="studio-title-line">
          <h3>{problem.title}</h3>
          <StatusTag
            status={severityTone(problem.priority)}
            label={`${sentenceCase(problem.priority)} priority`}
          />
        </div>
        <p className="studio-small muted">
          <ScopeLabel scope={problem.scope} /> · Proposed{" "}
          {formatTime(problem.created)}
        </p>
      </header>
      <p className="studio-problem-summary">{problem.summary}</p>
      <div className="studio-validation">
        <h4>Validation</h4>
        <p>{problem.validation || "No validation steps were recorded."}</p>
      </div>
      <Sources sources={problem.evidence_refs ?? []} title="Proposal evidence" />
      {problem.source_report_id ? (
        <AppLink
          className="studio-inline-link"
          href={`/reports?report=${problem.source_report_id}`}
        >
          Read source report <ArrowRight size={14} aria-hidden="true" />
        </AppLink>
      ) : null}
      <form className="studio-problem-form" onSubmit={submit}>
        <FieldGroup>
          {outdated ? (
            <div className="studio-revision-notice" id={noticeId}>
              <p>A newer review is saved. Reload it before updating.</p>
              <Button
                variant="ghost"
                size="lg"
                type="button"
                disabled={refresh.isPending}
                onClick={() => void reload()}
              >
                Reload saved review
              </Button>
            </div>
          ) : null}
          <Field className="studio-field">
            <FieldLabel htmlFor={`problem-status-${problem.id}`}>
              Review status
            </FieldLabel>
            <SelectMenu
              id={`problem-status-${problem.id}`}
              aria-label="Review status"
              value={status}
              onValueChange={(value) => {
                setSaved(false);
                setStatus(value as ProblemStatus);
              }}
              options={stateOptions}
            />
          </Field>
          <Field className="studio-field">
            <FieldLabel htmlFor={`problem-notes-${problem.id}`}>
              Your review notes
            </FieldLabel>
            <Textarea
              id={`problem-notes-${problem.id}`}
              rows={3}
              maxLength={4000}
              value={notes}
              onChange={(event) => {
                setSaved(false);
                setNotes(event.target.value);
              }}
            />
          </Field>
          {refresh.error ? <ErrorNotice error={refresh.error} /> : null}
          {update.error ? (
            <>
              <ErrorNotice error={update.error} />
              <Button
                variant="ghost"
                size="lg"
                type="button"
                disabled={refresh.isPending}
                onClick={() => void reload()}
              >
                Reload saved review
              </Button>
            </>
          ) : null}
          <div className="studio-form-footer">
            <Button
              variant="outline"
              size="lg"
              disabled={update.isPending || outdated}
              aria-describedby={outdated ? noticeId : undefined}
            >
              {update.isPending ? "Saving…" : "Save review"}
            </Button>
            {saved ? (
              <span className="studio-save-confirmation" role="status">
                <Check size={14} aria-hidden="true" />
                Review saved
              </span>
            ) : null}
          </div>
        </FieldGroup>
      </form>
      <Feedback type="problem" id={problem.id} rating={problem.feedback} />
    </article>
  );
}
function ProblemStack({
  problems,
  hasMore,
}: {
  problems: Problem[];
  hasMore: boolean;
}) {
  const savedProblems = useStudioCollection("problems", problems, hasMore);
  const linked = useSearchParam("problem");
  const [applied, setApplied] = useState(linked);
  const [selected, setSelected] = useState(linked);
  const [filter, setFilter] = useState(linked ? "all" : "open");
  if (linked !== applied) {
    setApplied(linked);
    setSelected(linked);
    setFilter(linked ? "all" : "open");
  }
  useEffect(() => {
    if (window.location.hash === "#problems") {
      document.getElementById("problems")?.scrollIntoView?.();
    }
  }, []);
  const missing =
    selected && !savedProblems.items.some((problem) => problem.id === selected);
  const weight = { high: 0, medium: 1, low: 2 };
  const visible = savedProblems.items
    .filter(
      (problem) =>
        filter === "all" ||
        (filter === "open" &&
          !["done", "dismissed"].includes(problem.status)) ||
        problem.status === filter,
    )
    .sort(
      (a, b) =>
        weight[a.priority] - weight[b.priority] || b.updated - a.updated,
    );
  const current =
    visible.find((problem) => problem.id === selected) ??
    (missing ? undefined : visible[0]);
  return (
    <section className="panel studio-problem-stack">
      <div className="studio-section-heading">
        <div className="studio-section-title">
          <h2>Proposals</h2>
          <Badge variant="outline">{savedProblems.items.length} recorded</Badge>
        </div>
        <p className="muted">
          Review proposals before accepting work. Status changes record your
          decision.
          {missing
            ? savedProblems.hasMore
              ? " Load older proposals to find the linked one."
              : " The linked proposal is unavailable."
            : null}
        </p>
        <Field className="studio-problem-filter" orientation="horizontal">
          <FieldLabel htmlFor="problem-filter">Show</FieldLabel>
          <SelectMenu
            id="problem-filter"
            aria-label="Show"
            value={filter}
            onValueChange={setFilter}
            options={[
              { value: "open", label: "Open proposals" },
              { value: "all", label: "All proposals" },
              ...stateOptions,
            ]}
          />
        </Field>
      </div>
      {visible.length ? (
        <div className="studio-problem-workspace">
          <div className="studio-problem-list" aria-label="Proposals">
            {visible.map((problem) => (
              <Button
                variant="ghost"
                type="button"
                key={problem.id}
                className="studio-problem-list-item"
                aria-pressed={current?.id === problem.id}
                onClick={() => setSelected(problem.id)}
              >
                <span>
                  <strong>{problem.title}</strong>
                  <span
                    className={`studio-small ${severityTone(problem.priority)}`}
                  >
                    {sentenceCase(problem.priority)} priority
                  </span>
                </span>
                <StatusBadge status={problem.status} />
              </Button>
            ))}
          </div>
          {current ? (
            <ProblemReview key={current.id} problem={current} />
          ) : null}
        </div>
      ) : (
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <ClipboardList aria-hidden="true" />
            </EmptyMedia>
            <EmptyTitle>
              {problems.length ? "No proposals in this view" : "No proposals yet"}
            </EmptyTitle>
            <EmptyDescription>
              {problems.length
                ? "Choose another status to inspect saved proposals."
                : "Run the improvement agent to turn recorded evidence into proposals you can review."}
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      )}
      <OlderRecords
        label="proposals"
        more={savedProblems.hasMore}
        loading={savedProblems.isLoading}
        error={savedProblems.error}
        load={savedProblems.loadOlder}
      />
    </section>
  );
}
export function WorkflowPage() {
  const query = useStudio();
  const data = query.data;
  const linked = useSearchParam("problem");
  const proposals =
    data &&
    (data.problems.length > 0 || data.has_more.problems || linked !== null);
  return (
    <div className="studio-page">
      <PageHeading
        title="Workflow"
        action={data ? <WorkerState compact worker={data.worker} /> : null}
      >
        What needs you now, and how your agents work.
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
          <WorkflowBoard problems={data.problems} />
          <div
            id="problems"
            className="workflow-improvements"
            data-proposals={proposals || undefined}
          >
            {proposals ? (
              <ProblemStack
                problems={data.problems}
                hasMore={data.has_more.problems ?? false}
              />
            ) : null}
            <ImprovementComposer />
          </div>
          <PreferenceEditor preferences={data.preferences} />
          {data.pstack ? <PstackGuide catalog={data.pstack} /> : null}
        </>
      ) : null}
    </div>
  );
}
