import { Button } from "@/components/ui/button";
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty";
import { SelectMenu } from "@/components/select-menu";
import { Field, FieldLabel } from "@/components/ui/field";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from "@/components/ui/input-group";
import { Spinner } from "@/components/ui/spinner";
import { Checkbox } from "@/components/ui/checkbox";
import { useEffect, useState } from "react";
import {
  FileText,
  MessageSquare,
  Plus,
  Search,
  WandSparkles,
} from "lucide-react";
import { Conversation } from "./chat";
import { Mascot, studioPose } from "../../brand";
import {
  ContextPanel,
  ErrorNotice,
  Loading,
  PageHeading,
  OlderRecords,
  ScopePicker,
  WorkerState,
} from "./components";
import {
  formatTime,
  sessionPreview,
  ROLE_LABELS,
  WORKSPACE,
  type PlaybookId,
  type Scope,
  type StudioRole,
  type StudioSession,
} from "./model";
import { useStudio, useStudioAction, useStudioCollection } from "./queries";
import { useStudioSelection } from "./selection";
import "../../studio.css";
export { ReportsPage } from "./reports";
export { WorkflowPage } from "./workflow";

const roleIcons = { chat: Search, report: FileText, improvement: WandSparkles };
export function StudioPage() {
  const query = useStudio();
  const create = useStudioAction<{ session: StudioSession }>();
  const {
    selected,
    mobileDetail,
    visible,
    stage,
    select,
    selectCreated,
    back,
  } = useStudioSelection("session");
  const [role, setRole] = useState<StudioRole>("chat");
  const [playbook, setPlaybook] = useState<PlaybookId>("investigation");
  const [scope, setScope] = useState<Scope>(WORKSPACE);
  const [search, setSearch] = useState("");
  const [archived, setArchived] = useState(false);
  const data = query.data;
  const savedSessions = useStudioCollection(
    "sessions",
    data?.sessions,
    data?.has_more.sessions,
  );
  const [initialId, setInitialId] = useState<string>();
  const first = savedSessions.items.find((session) => !session.archived)?.id;
  useEffect(() => {
    if (first && !initialId) setInitialId(first);
  }, [first, initialId]);
  const currentId = selected ?? initialId ?? first;
  const sessions =
    savedSessions.items.filter(
      (session) =>
        Boolean(session.archived) === archived &&
        `${session.title} ${session.last_message ?? ""}`
          .toLowerCase()
          .includes(search.toLowerCase()),
    ) ?? [];
  function newSession() {
    create.mutate(
      { name: "session_create", payload: { role, scope, playbook } },
      { onSuccess: (result) => selectCreated(result.session.id) },
    );
  }
  return (
    <div className="studio-page studio-chat-page">
      <PageHeading
        title="Agent Studio"
        action={
          <Button
            size="lg"
            className="studio-new-session"
            onClick={newSession}
            disabled={create.isPending || !data}
          >
            {create.isPending ? (
              <Spinner aria-hidden="true" data-icon="inline-start" />
            ) : (
              <Plus data-icon="inline-start" />
            )}
            <span>{create.isPending ? "Saving session…" : "New session"}</span>
          </Button>
        }
      >
        Choose a role for a new session. Saved conversations keep their original
        role and scope.
      </PageHeading>
      {query.isPending ? (
        <Loading />
      ) : query.isError && !data ? (
        <ErrorNotice error={query.error} retry={() => void query.refetch()} />
      ) : data ? (
        <>
          <div className="studio-toolbar panel">
            <div className="studio-role-picker">
              <span className="studio-toolbar-label">New session role</span>
              <ToggleGroup
                type="single"
                role="radiogroup"
                aria-label="New session role"
                value={role}
                onValueChange={(value) => {
                  if (!value) return;
                  setRole(value as StudioRole);
                  setPlaybook(
                    value === "improvement" ? "reflection" : "investigation",
                  );
                }}
              >
                {(Object.keys(ROLE_LABELS) as StudioRole[]).map((value) => {
                  const Icon = roleIcons[value];
                  return (
                    <ToggleGroupItem value={value} key={value}>
                      <Icon aria-hidden="true" />
                      {ROLE_LABELS[value]}
                    </ToggleGroupItem>
                  );
                })}
              </ToggleGroup>
            </div>
            <ScopePicker scope={scope} onChange={setScope} />
            {data.pstack ? (
              <Field
                className="studio-select-label studio-playbook-select"
                orientation="horizontal"
              >
                <FieldLabel htmlFor="studio-playbook">Playbook</FieldLabel>
                <SelectMenu
                  id="studio-playbook"
                  aria-label="Pstack playbook"
                  value={playbook}
                  onValueChange={(value) => setPlaybook(value as PlaybookId)}
                  options={data.pstack.playbooks.map((item) => ({
                    value: item.id,
                    label: item.title,
                  }))}
                />
              </Field>
            ) : null}
            <WorkerState worker={data.worker} />
          </div>
          {create.error ? <ErrorNotice error={create.error} /> : null}
          {query.error ? (
            <ErrorNotice
              error={query.error}
              retry={() => void query.refetch()}
            />
          ) : null}
          <div
            ref={stage}
            className={`studio-stage ${mobileDetail ? "show-detail" : ""}`}
          >
            <aside
              className="panel studio-sessions"
              aria-label="Sessions"
              tabIndex={-1}
            >
              <div className="studio-session-heading">
                <h2>Sessions</h2>
                <span className="studio-small muted">{sessions.length}</span>
              </div>
              <InputGroup className="studio-search">
                <InputGroupInput
                  id="session-search"
                  placeholder="Search sessions…"
                  value={search}
                  onChange={(event) => setSearch(event.target.value)}
                />
                <InputGroupAddon htmlFor="session-search">
                  <Search aria-hidden="true" />
                  <span className="sr-only">Search sessions</span>
                </InputGroupAddon>
              </InputGroup>
              <Field
                className="studio-archive-toggle"
                orientation="horizontal"
              >
                <Checkbox
                  id="show-archived"
                  checked={archived}
                  onCheckedChange={(checked) => setArchived(checked === true)}
                />
                <FieldLabel htmlFor="show-archived">Show archived</FieldLabel>
              </Field>
              <div className="studio-session-list">
                {sessions.length ? (
                  sessions.map((session) => (
                    <Button
                      variant="ghost"
                      key={session.id}
                      className="studio-session-item"
                      aria-pressed={currentId === session.id}
                      onClick={() => select(session.id)}
                    >
                      <span className="studio-session-title">
                        <strong>{session.title}</strong>
                        {session.active_job_id ? (
                          <span className="studio-small muted">
                            {data.worker.status === "stale"
                              ? "Saved"
                              : data.worker.active_job_id ===
                                  session.active_job_id
                                ? "Running"
                                : data.worker.budget?.available === 0
                                  ? "Budget wait"
                                  : "Queued"}
                          </span>
                        ) : null}
                      </span>
                      <span className="studio-session-preview">
                        {session.last_message
                          ? sessionPreview(session.last_message)
                          : "No messages yet"}
                      </span>
                      <span className="studio-session-meta">
                        <span>{ROLE_LABELS[session.role]}</span>
                        <time>{formatTime(session.updated)}</time>
                      </span>
                    </Button>
                  ))
                ) : (
                  <Empty>
                    <EmptyHeader>
                      <EmptyMedia variant="icon">
                        <MessageSquare aria-hidden="true" />
                      </EmptyMedia>
                      <EmptyTitle>
                      {search
                        ? "No matching sessions"
                        : archived
                          ? "No archived sessions"
                          : "No saved sessions"}
                      </EmptyTitle>
                      <EmptyDescription>
                      {search
                        ? "Try a different search."
                        : "Choose an agent role and scope, then create a session."}
                      </EmptyDescription>
                    </EmptyHeader>
                  </Empty>
                )}
              </div>
              <OlderRecords
                label="sessions"
                more={savedSessions.hasMore}
                loading={savedSessions.isLoading}
                error={savedSessions.error}
                load={savedSessions.loadOlder}
              />
              <div className="studio-session-footer">
                Sessions and messages are saved by OpsWatch.
              </div>
            </aside>
            {currentId ? (
              <Conversation
                key={currentId}
                visible={visible}
                sessionId={currentId}
                overview={data}
                onBack={back}
              />
            ) : (
              <>
                <section className="panel studio-start">
                  <Mascot pose={studioPose(role, "welcome")} size={96} />
                  <h2>Start with your application context</h2>
                  <p>
                    Create a scoped conversation to investigate recorded
                    evidence, write a report, or look for recurring problems.
                  </p>
                  <Button
                    size="lg"
                    disabled={create.isPending}
                    onClick={newSession}
                  >
                    <Plus data-icon="inline-start" />
                    New session
                  </Button>
                </section>
                <ContextPanel
                  context={data.context}
                  preferences={data.preferences}
                />
              </>
            )}
          </div>
        </>
      ) : null}
    </div>
  );
}
