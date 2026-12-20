import { jobPresentation } from "../../components";
import type { Incident, Snapshot } from "../../types";
import { groupsFor } from "../monitoring/incidents";
import { investigationActive } from "../monitoring/incident-agent";
import { originalEvidence } from "../monitoring/repair-outcome";
import { agentWork, repairBlocked, workActive } from "../monitoring/work-status";
import type { Problem } from "./model";

/** Where work can be, in the order it moves. */
export const stages = [
  {
    id: "detect",
    label: "Detect",
    purpose:
      "The monitor records failures and gaps in its own coverage. You decide what to investigate.",
    link: { label: "All incidents", href: "/incidents" },
  },
  {
    id: "investigate",
    label: "Investigate",
    purpose:
      "An agent finds the likely cause from recorded evidence. It cannot change code.",
    link: { label: "Agent Studio", href: "/studio" },
  },
  {
    id: "fix",
    label: "Fix",
    purpose:
      "The repair worker writes a fix on its own branch, runs your checks and gets two independent reviews.",
    link: { label: "Agent work", href: "/agents" },
  },
  {
    id: "review",
    label: "Review",
    purpose:
      "You read the draft pull request and merge it. Nothing merges or deploys by itself.",
    link: { label: "Agent work", href: "/agents" },
  },
  {
    id: "confirm",
    label: "Confirm",
    purpose:
      "After you deploy, compare fresh checks with the original failure. Quiet logs alone do not prove recovery.",
    link: { label: "Projects", href: "/projects" },
  },
  {
    id: "learn",
    label: "Learn",
    purpose:
      "Agents turn repeated problems into proposals. Accepting one records your decision and starts nothing.",
    link: { label: "Reports", href: "/reports" },
  },
] as const;
export type StageId = (typeof stages)[number]["id"];

export interface Task {
  id: string;
  stage: StageId;
  title: string;
  state: string;
  detail: string;
  critical: boolean;
  updated: number;
  service?: string;
  ref?: string;
  href: string;
  action: string;
  /** Set when one agent request can move this task to the next stage. */
  investigate?: Incident;
}

export interface Pipeline {
  tasks: Task[];
  running: Record<StageId, number>;
  /** Merged fixes whose incident is no longer open. */
  settled: number;
  /** Stopped fixes whose incident is no longer open. */
  stopped: number;
}

/**
 * Critical incidents come first, then the work closest to done. Finishing a
 * fix is worth more than starting another one. Change the order here.
 */
export function byUrgency(a: Task, b: Task) {
  const order: StageId[] = [
    "confirm",
    "review",
    "fix",
    "investigate",
    "detect",
    "learn",
  ];
  return (
    Number(b.critical) - Number(a.critical) ||
    order.indexOf(a.stage) - order.indexOf(b.stage) ||
    b.updated - a.updated
  );
}

/**
 * Place each open incident in exactly one stage, from recorded state only.
 * Agent statuses come from `agentWork`, which also feeds the navigation counts.
 */
export function pipeline(data: Snapshot, problems: Problem[]): Pipeline {
  const tasks: Task[] = [];
  const running: Pipeline["running"] = {
    detect: 0,
    investigate: 0,
    fix: 0,
    review: 0,
    confirm: 0,
    learn: 0,
  };
  let settled = 0;
  let stopped = 0;
  const open = data.incidents.filter((item) => item.status === "open");
  const openRefs = new Set(open.map((item) => item.ref));
  const serviceName = (target?: string) =>
    data.services.find((service) => service.id === target)?.name;
  const work = agentWork(data);
  const repairs = new Map(
    work.flatMap(({ job, current }) =>
      current && !("number" in job) && !("session_id" in job)
        ? [[job.incident, job] as const]
        : [],
    ),
  );

  // Pull requests need a decision even after their incident goes quiet.
  for (const { job, active, review, blocked } of work) {
    if ("session_id" in job) continue;
    if ("number" in job) {
      if (active) running.review += 1;
      if (review || blocked)
        tasks.push({
          id: job.id,
          stage: "review",
          title: `${job.repository} #${job.number}`,
          state: review ? "Reviewers asked for changes" : "Review did not finish",
          detail: job.error || "Read the findings before you merge.",
          critical: false,
          updated: job.updated,
          href: "/agents",
          action: "Read findings",
        });
      continue;
    }
    if (active) running.fix += 1;
    if (review)
      tasks.push({
        id: job.id,
        stage: "review",
        title: job.title || job.incident,
        state: "Pull request ready",
        detail: job.summary || "Read the diff and the checks, then merge it.",
        critical: open.some(
          (item) => item.ref === job.incident && item.severity === "critical",
        ),
        updated: job.updated,
        service: job.service,
        ref: job.incident,
        href: job.pr_url || "/agents",
        action: "Review PR",
      });
    if (!openRefs.has(job.incident)) {
      if (job.status === "merged") settled += 1;
      if (blocked) stopped += 1;
    }
  }

  for (const group of groupsFor(open, data)) {
    const item = group.items[0];
    const repair = repairs.get(item.ref);
    const investigation = data.investigations?.find(
      (job) => job.incident === item.ref,
    );
    if (workActive(repair)) continue;
    if (investigationActive(investigation)) {
      running.investigate += 1;
      continue;
    }
    if (repair?.status === "pr_open") continue;
    const others = group.items.length - 1;
    const name = serviceName(item.target);
    const task = {
      id: item.ref,
      title: item.title,
      critical: item.severity === "critical",
      updated: item.updated,
      service: others
        ? `${name ?? item.target} and ${others} more`
        : (name ?? item.target),
      ref: item.ref,
      href: `/incidents?ref=${encodeURIComponent(item.ref)}`,
    };
    const latest =
      repair && repair.updated >= (investigation?.updated ?? 0)
        ? repair
        : undefined;
    if (latest?.status === "merged")
      tasks.push({
        ...task,
        stage: "confirm",
        state: "Fix merged, incident still open",
        detail:
          "Check that the fix is deployed. If it is, the original failure is still happening.",
        action: "Compare checks",
      });
    else if (latest && repairBlocked(latest))
      tasks.push({
        ...task,
        stage: "fix",
        state: jobPresentation(latest).label,
        detail:
          latest.error ||
          latest.summary ||
          "The worker stopped without a recorded reason.",
        action: "See what it needs",
      });
    else if (investigation)
      tasks.push({
        ...task,
        stage: "investigate",
        state:
          investigation.status === "succeeded"
            ? "Findings ready"
            : "Investigation stopped",
        detail:
          investigation.summary || "Open the conversation to read the result.",
        href: `/studio?session=${encodeURIComponent(investigation.session_id)}`,
        action:
          investigation.status === "succeeded" ? "Read findings" : "Open session",
      });
    else {
      const gap = item.kind === "monitoring";
      tasks.push({
        ...task,
        stage: "detect",
        state: gap ? "Monitoring gap" : "Not investigated",
        detail:
          item.next_step ||
          (gap
            ? "The monitor cannot read this service, so its health is unverified."
            : "Open the incident to see which check failed."),
        action: gap ? "Restore access" : "Open incident",
        investigate: !gap && originalEvidence(item) ? item : undefined,
      });
    }
  }

  for (const problem of problems) {
    if (["accepted", "in_progress"].includes(problem.status)) running.learn += 1;
    if (problem.status !== "proposed") continue;
    tasks.push({
      id: problem.id,
      stage: "learn",
      title: problem.title,
      state: `${problem.priority[0].toUpperCase()}${problem.priority.slice(1)} priority proposal`,
      detail: problem.summary,
      critical: false,
      updated: problem.updated,
      href: `/workflow?problem=${encodeURIComponent(problem.id)}#problems`,
      action: "Decide",
    });
  }
  return { tasks: tasks.sort(byUrgency), running, settled, stopped };
}
