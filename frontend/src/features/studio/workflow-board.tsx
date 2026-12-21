import { AppLink } from "@/components/app-link";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { ArrowRight, ArrowUpRight, Bot, ChevronRight } from "lucide-react";
import { useState } from "react";
import { useSnapshot } from "../../api";
import { age, Empty, safeURL } from "../../components";
import type { Incident, Snapshot } from "../../types";
import { useIncidentInvestigation } from "../monitoring/incident-agent";
import {
  automaticReviewWarnings,
  reviewDeliveryFailures,
  reviewWorkerOnline,
} from "../monitoring/work-status";
import { ErrorNotice, Loading } from "./components";
import type { Problem } from "./model";
import {
  pipeline,
  stages,
  type Pipeline,
  type StageId,
  type Task,
} from "./pipeline";

const PAGE = 6;

function stageNote(
  id: StageId,
  waiting: number,
  work: Pipeline,
  fresh: boolean,
  reviewStatus: string,
) {
  const progress = work.running[id]
    ? `${work.running[id]} ${id === "learn" ? "accepted" : "running"}`
    : "";
  if (waiting) return progress ? `Needs you · ${progress}` : "Needs you";
  if (progress) return progress;
  if (id === "confirm" && work.settled) return `${work.settled} merged`;
  if (id === "detect" && !fresh) return "Unverified";
  if (id === "review" && reviewStatus) return reviewStatus;
  return "Clear";
}

function notificationDelay(data: Snapshot) {
  const policy = data.automation;
  const delay = policy?.warning_after_seconds;
  if (!policy?.telegram_enabled || policy.notifications !== "important" || !delay)
    return null;
  const [amount, unit] = delay % 60 ? [delay, "second"] : [delay / 60, "minute"];
  return `Telegram skips warnings that clear in under ${amount} ${unit}${amount === 1 ? "" : "s"}.`;
}

function InvestigateButton({ item, data }: { item: Incident; data: Snapshot }) {
  const { start, pending } = useIncidentInvestigation(item, data);
  return (
    <>
      <Button
        variant="outline"
        disabled={pending}
        aria-busy={pending || undefined}
        aria-label={`Investigate ${item.ref}`}
        onClick={() => start.mutate()}
      >
        {pending ? (
          <Spinner data-icon="inline-start" aria-hidden="true" />
        ) : (
          <Bot data-icon="inline-start" aria-hidden="true" />
        )}
        {pending ? "Starting…" : "Investigate"}
      </Button>
      {start.error ? <ErrorNotice error={start.error} /> : null}
    </>
  );
}

function TaskRow({
  task,
  data,
  fresh,
  showStage,
}: {
  task: Task;
  data: Snapshot;
  fresh: boolean;
  showStage: boolean;
}) {
  const external = !task.href.startsWith("/");
  const href = external ? safeURL(task.href) : task.href;
  const label = `${task.action}: ${task.ref ?? task.title}`;
  return (
    <li className="workflow-task">
      {showStage ? (
        <span className="workflow-task-stage">
          {stages.find((stage) => stage.id === task.stage)?.label}
        </span>
      ) : null}
      <div className="workflow-task-body">
        <h3>{task.title}</h3>
        <p className="workflow-task-meta">
          <span className={task.critical ? "critical" : undefined}>
            {task.critical ? `Critical · ${task.state}` : task.state}
          </span>
          {task.service ? <span>{task.service}</span> : null}
          {task.ref ? <span className="mono">{task.ref}</span> : null}
          <span>{age(task.updated)}</span>
        </p>
        <p className="workflow-task-detail">{task.detail}</p>
      </div>
      <div className="workflow-task-action">
        {task.investigate && fresh ? (
          <InvestigateButton item={task.investigate} data={data} />
        ) : null}
        {href ? (
          <Button asChild variant={task.investigate && fresh ? "ghost" : "outline"}>
            {external ? (
              <a
                href={href}
                aria-label={label}
                target="_blank"
                rel="noopener noreferrer"
              >
                {task.action}
                <ArrowUpRight data-icon="inline-end" aria-hidden="true" />
              </a>
            ) : (
              <AppLink href={href} aria-label={label}>
                {task.action}
                <ArrowRight data-icon="inline-end" aria-hidden="true" />
              </AppLink>
            )}
          </Button>
        ) : null}
      </div>
    </li>
  );
}

/** The recorded state of every stage, then the decisions waiting for the owner. */
export function WorkflowBoard({ problems }: { problems: Problem[] }) {
  const { data, isError } = useSnapshot();
  const [selected, setSelected] = useState<StageId | null>(null);
  const [limit, setLimit] = useState(PAGE);
  if (!data) return isError ? null : <Loading />;
  const fresh = !isError && data.monitor.status === "running";
  const work = pipeline(data, problems);
  const reviewsOnline = !isError && reviewWorkerOnline(data);
  const warnings = automaticReviewWarnings(data.auto_reviews, reviewsOnline);
  const { notice, omitted } = reviewDeliveryFailures(data);
  if (notice) warnings.push(notice);
  const scan = data.auto_reviews?.last_scan;
  const reviewStatus = reviewsOnline && !scan?.failed ? "At limit" : "Unverified";
  const showWarnings = warnings.length > 0 && (!selected || selected === "review");
  const stage = stages.find((item) => item.id === selected);
  const tasks = stage
    ? work.tasks.filter((task) => task.stage === stage.id)
    : work.tasks;
  const delay = stage?.id === "detect" ? notificationDelay(data) : null;
  return (
    <section className="panel workflow-board" aria-label="Your work">
      <ol className="workflow-stages" aria-label="Workflow stages">
        {stages.map((item, index) => {
          const waiting = work.tasks.filter(
            (task) => task.stage === item.id,
          ).length + (item.id === "review" ? omitted : 0);
          const note = stageNote(
            item.id, waiting, work, fresh, warnings.length ? reviewStatus : "",
          );
          return (
            <li key={item.id}>
              <Button
                variant="ghost"
                type="button"
                aria-description={item.purpose}
                aria-pressed={selected === item.id}
                data-waiting={waiting > 0 || undefined}
                onClick={() => {
                  setSelected(selected === item.id ? null : item.id);
                  setLimit(PAGE);
                }}
              >
                <span className="workflow-stage-label">
                  <span className="workflow-stage-step" aria-hidden="true">
                    {index + 1}
                  </span>
                  {item.label}
                </span>{" "}
                <strong>
                  {waiting} <span>waiting</span>
                </strong>{" "}
                <span className="workflow-stage-note">{note}</span>
              </Button>
              <ChevronRight aria-hidden="true" />
            </li>
          );
        })}
      </ol>
      <div className="workflow-next">
        <header>
          <div>
            <h2>{stage ? stage.label : "Next up"}</h2>
            <p className="muted">
              {stage
                ? stage.purpose
                : "Critical incidents first, then the work closest to done."}
              {delay ? ` ${delay}` : null}
            </p>
          </div>
          {stage ? (
            <AppLink className="text-link" href={stage.link.href}>
              {stage.link.label} <ArrowRight size={14} aria-hidden="true" />
            </AppLink>
          ) : null}
        </header>
        {!fresh ? (
          <output className="callout warning workflow-notice">
            The monitor is not confirmed online. This is the last recorded state,
            so newer failures may be missing.
          </output>
        ) : null}
        {showWarnings ? (
          <output className="callout warning workflow-notice">
            {warnings.join(" ")}{" "}
            {!stage ? <AppLink href="/reviews">Check Agent reviews</AppLink> : null}
          </output>
        ) : null}
        {tasks.length ? (
          <ul className="workflow-tasks" data-stage={stage?.id}>
            {tasks.slice(0, limit).map((task) => (
              <TaskRow
                key={task.id}
                task={task}
                data={data}
                fresh={fresh}
                showStage={!stage}
              />
            ))}
          </ul>
        ) : null}
        {!tasks.length && !showWarnings ? (
          <Empty
            title={stage ? `Nothing waiting in ${stage.label}` : "Nothing needs you"}
            mascot="waiting"
          >
            {fresh
              ? `${data.summary.total} services monitored${data.summary.unknown ? `, ${data.summary.unknown} unverified` : ""}. Last cycle ${age(data.monitor.last_cycle)}.`
              : "No decisions were waiting in the last recorded state."}
          </Empty>
        ) : null}
        {tasks.length > limit ? (
          <Button variant="ghost" onClick={() => setLimit(tasks.length)}>
            Show {tasks.length - limit} more
          </Button>
        ) : null}
        {work.stopped && (!stage || stage.id === "fix") ? (
          <p className="muted workflow-notice">
            {work.stopped} earlier {work.stopped === 1 ? "fix" : "fixes"} stopped
            without a pull request. Their incidents are no longer open.{" "}
            <AppLink href="/agents">See why in Agent work</AppLink>
          </p>
        ) : null}
      </div>
    </section>
  );
}
