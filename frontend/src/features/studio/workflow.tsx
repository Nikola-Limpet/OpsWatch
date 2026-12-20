import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  NativeSelect,
  NativeSelectOption,
} from "@/components/ui/native-select";
import { Field, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Spinner } from "@/components/ui/spinner";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useSnapshot } from "../../api";
import { useEffect, useState, type FormEvent } from "react";
import { useForm } from "@tanstack/react-form";
import {
  ArrowUpRight,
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
  formatTime,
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
import { PstackGuide } from "./pstack";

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
    <section className="panel studio-preferences">
      <div className="studio-section-heading">
        <div className="studio-section-title">
          <h2>Engineering preferences</h2>
          <Badge variant="outline">Revision {base.revision}</Badge>
        </div>
        <p className="muted">
          Saved preferences guide investigations, reports, and improvement
          proposals. Local reviewers use your principles, review focus and
          verification expectations.
        </p>
      </div>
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
                    <Save data-icon="inline-start" />
                  )}
                  {isSubmitting ? "Saving…" : "Save preferences"}
                </Button>
              )}
            </form.Subscribe>
            {saved ? (
              <span className="studio-save-confirmation" role="status">
                <Check size={14} />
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
    </section>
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
          The improvement agent proposes work from recorded evidence and
          feedback.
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
                <WandSparkles data-icon="inline-start" />
              )}
              {create.isPending ? "Saving job…" : "Propose improvements"}
            </Button>
            {created ? (
              <a
                className="studio-inline-link"
                href={`/studio?session=${created.session.id}`}
              >
                Open saved session <ArrowUpRight size={14} />
              </a>
            ) : null}
          </div>
          {created ? (
            <p className="studio-small muted" role="status">
              Improvement job saved. Proposals appear in the problem stack when
              the local worker finishes.
            </p>
          ) : null}
        </FieldGroup>
      </form>
    </section>
  );
}
function ProblemReview({ problem }: { problem: Problem }) {
  const [base, setBase] = useState(problem);
  const [status, setStatus] = useState<ProblemStatus>(problem.status);
  const [notes, setNotes] = useState(problem.notes ?? "");
  const update = useStudioAction<{ problem: Problem }>();
  const refresh = useReloadStudio();
  const [saved, setSaved] = useState(false);
  async function reload() {
    try {
      const current = (await refresh.mutateAsync()).problems.find(
        (item) => item.id === problem.id,
      );
      if (!current)
        throw new Error("This problem is no longer in the current snapshot.");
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
          <Badge
            variant="secondary"
            className={`studio-priority-${problem.priority}`}
          >
            {problem.priority} priority
          </Badge>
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
      <Sources sources={problem.evidence_refs ?? []} title="Problem evidence" />
      {problem.source_report_id ? (
        <a
          className="studio-inline-link"
          href={`/reports?report=${problem.source_report_id}`}
        >
          Read source report <ArrowUpRight size={14} />
        </a>
      ) : null}
      <form className="studio-problem-form" onSubmit={submit}>
        <FieldGroup>
          {problem.revision !== base.revision ? (
            <div className="studio-revision-notice">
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
            <NativeSelect
              id={`problem-status-${problem.id}`}
              value={status}
              onChange={(event) => {
                setSaved(false);
                setStatus(event.target.value as ProblemStatus);
              }}
            >
              {problemStates.map((state) => (
                <NativeSelectOption key={state} value={state}>
                  {humanize(state)}
                </NativeSelectOption>
              ))}
            </NativeSelect>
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
              disabled={update.isPending || problem.revision !== base.revision}
            >
              {update.isPending ? "Saving…" : "Save review"}
            </Button>
            {saved ? (
              <span className="studio-save-confirmation" role="status">
                <Check size={14} />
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
  const [selected, setSelected] = useState(() =>
    new URLSearchParams(window.location.search).get("problem"),
  );
  const [filter, setFilter] = useState(selected ? "all" : "open");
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
    <section id="problems" className="panel studio-problem-stack">
      <div className="studio-section-heading">
        <div className="studio-section-title">
          <h2>Problem stack</h2>
          <Badge variant="outline">{savedProblems.items.length} recorded</Badge>
        </div>
        <p className="muted">
          Review proposals before accepting work. Status changes record your
          decision.
          {missing
            ? savedProblems.hasMore
              ? " Load older problems to find the linked proposal."
              : " The linked proposal is unavailable."
            : null}
        </p>
        <Field className="studio-problem-filter" orientation="horizontal">
          <FieldLabel htmlFor="problem-filter">Show</FieldLabel>
          <NativeSelect
            id="problem-filter"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
          >
            <NativeSelectOption value="open">Open problems</NativeSelectOption>
            <NativeSelectOption value="all">All problems</NativeSelectOption>
            {problemStates.map((state) => (
              <NativeSelectOption key={state} value={state}>
                {humanize(state)}
              </NativeSelectOption>
            ))}
          </NativeSelect>
        </Field>
      </div>
      {visible.length ? (
        <div className="studio-problem-workspace">
          <div className="studio-problem-list" aria-label="Problems">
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
                    className={`studio-small studio-priority-${problem.priority}`}
                  >
                    {problem.priority} priority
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
        <div className="studio-empty-list">
          <ClipboardList size={25} />
          <h3>
            {problems.length
              ? "No problems in this view"
              : "No problems proposed yet"}
          </h3>
          <p>
            {problems.length
              ? "Choose another status to inspect saved problems."
              : "Run the improvement agent to turn recorded evidence into proposals you can review."}
          </p>
        </div>
      )}
      <OlderRecords
        label="problems"
        more={savedProblems.hasMore}
        loading={savedProblems.isLoading}
        error={savedProblems.error}
        load={savedProblems.loadOlder}
      />
    </section>
  );
}
const stages = {
  evidence: {
    owner: "Monitor",
    result: "Check when the service last reported. Open the incident to see which checks failed and whether the collector could reach the service.",
    action: "Inspect incidents",
    href: "/incidents",
  },
  hypothesis: {
    owner: "Investigator",
    result: "Ask for a likely cause and the evidence behind it. The investigator saves its findings in the conversation and cannot change code.",
    action: "Open Agent Studio",
    href: "/studio",
  },
  plan: {
    owner: "Repair worker",
    result: "The local worker tests each fix in isolation. Two agents independently review bugs and code quality. If they request changes, the worker can correct the fix once and repeat the checks and reviews. Both reviews must pass before it opens a draft PR. From Agent work you can also review an existing PR without changing GitHub.",
    action: "Review agent work",
    href: "/agents",
  },
  verify: {
    owner: "Project owner and monitor",
    result: "After deployment, compare fresh checks with the original failure. A quiet interval alone cannot confirm recovery.",
    action: "Check projects",
    href: "/projects",
  },
  report: {
    owner: "Report agent",
    result: "Choose a project and time window. The agent saves a report with recorded incidents, actions and gaps in the evidence.",
    action: "Open reports",
    href: "/reports",
  },
  learn: {
    owner: "Improvement agent",
    result: "Review recurring problems and the evidence for each proposal. Accepting a proposal records your decision without starting a repair.",
    action: "Review proposals",
    href: "#problems",
  },
};

function WorkflowGuide({ steps }: { steps: string[] }) {
  const policy = useSnapshot().data?.automation;
  const delay = policy?.warning_after_seconds;
  const showDelay =
    policy?.telegram_enabled && policy.notifications === "important" &&
    delay !== undefined && delay > 0;
  const known = steps.filter(
    (step): step is keyof typeof stages => Object.hasOwn(stages, step),
  );
  if (!known.length) return null;
  return (
    <Tabs defaultValue={known[0]} className="panel studio-workflow-intro">
      <TabsList aria-label="Engineering workflow">
        {known.map((step) => (
          <TabsTrigger key={step} value={step}>
            {step[0].toUpperCase() + step.slice(1)}
          </TabsTrigger>
        ))}
      </TabsList>
      {known.map((step) => {
        const stage = stages[step];
        return (
          <TabsContent key={step} value={step}>
            <div className="studio-section-heading">
              <h2>{stage.owner}</h2>
              <p className="muted">{stage.result}</p>
              {step === "evidence" && showDelay ? (
                <p className="muted">
                  Telegram skips warnings that clear in under{" "}
                  {delay % 60 === 0
                    ? `${delay / 60} minute${delay === 60 ? "" : "s"}`
                    : `${delay} second${delay === 1 ? "" : "s"}`}.
                </p>
              ) : null}
            </div>
            <Button asChild variant="outline" size="sm">
              <a href={stage.href}>
                {stage.action}<ArrowUpRight data-icon="inline-end" />
              </a>
            </Button>
          </TabsContent>
        );
      })}
    </Tabs>
  );
}

export function WorkflowPage() {
  const query = useStudio();
  const data = query.data;
  return (
    <div className="studio-page">
      <PageHeading
        title="Workflow"
        action={data ? <WorkerState compact worker={data.worker} /> : null}
      >
        Your engineering preferences and reviewable improvement work.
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
          <WorkflowGuide steps={data.preferences.workflow} />
          {data.pstack ? <PstackGuide catalog={data.pstack} /> : null}
          <div className="studio-workflow-grid">
            <PreferenceEditor preferences={data.preferences} />
            <div className="studio-workflow-work">
              <ImprovementComposer />
              <ProblemStack
                problems={data.problems}
                hasMore={data.has_more.problems ?? false}
              />
            </div>
          </div>
        </>
      ) : null}
    </div>
  );
}
