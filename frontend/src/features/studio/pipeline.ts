import { jobPresentation } from "../../components";
import type { Incident, PullRequestReview, Snapshot } from "../../types";
import { groupsFor } from "../monitoring/incidents";
import { investigationActive } from "../monitoring/incident-agent";
import { originalEvidence, trustedPullRequest } from "../monitoring/repair-outcome";
import { agentWork, repairBlocked, reviewWork, scanInProgress, scanWork, workActive } from "../monitoring/work-status";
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
      "Read agent findings and check draft pull requests. You decide what to merge and deploy.",
    link: { label: "Agent reviews", href: "/reviews" },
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

function reviewDecision(job: PullRequestReview, deliveryOnly: boolean) {
  if (!deliveryOnly && job.status === "partial")
    return {
      state: "Partial review",
      action: "Inspect review",
      detail: "Check the hidden changes manually before you merge.",
    };
  if (!deliveryOnly && job.status === "changes_requested")
    return {
      state: "Agents suggest changes",
      action: "Read findings",
      detail: job.coverage_limited
        ? "Read the findings and check the hidden changes manually."
        : "Read the findings before you merge.",
    };
  if (job.comment_status === "failed")
    return {
      state: "GitHub comment failed",
      action: "Check delivery",
      detail: `GitHub did not confirm delivery of review ${job.id}.`,
    };
  return {
    state: "Review did not finish",
    action: "Inspect review",
    detail: job.error || "Check why the review stopped.",
  };
}

function reviewTasks(data: Snapshot, criticalRefs: Set<string>) {
  const tasks: Task[] = [];
  const inReview = new Set<string>();
  let running = 0;
  const repositories = new Map(
    data.review_repositories?.map(({ id, github }) => [id, github]),
  );
  for (const scan of scanWork(data)) {
    if (scanInProgress(scan)) {
      running += 1;
      continue;
    }
    const critical = scan.by_severity?.critical ?? 0;
    const high = scan.by_severity?.high ?? 0;
    const urgent = critical + high > 0;
    tasks.push({
      id: scan.id,
      stage: "review",
      title: repositories.get(scan.repository) ?? scan.repository,
      state: urgent ? "Security findings" : scan.status === "partial" ? "Partial scan" : "Scan stopped",
      critical: critical > 0,
      detail: urgent
        ? `${critical} critical · ${high} high${scan.status === "partial" ? " · Partial coverage" : ""}`
        : scan.error || scan.warnings?.[0] || "Check the scan coverage and try again.",
      updated: scan.updated,
      action: "Inspect scan",
      href: `/reviews?${new URLSearchParams({ repository: scan.repository, scan: scan.id })}`,
    });
  }
  for (const entry of reviewWork(data)) {
    const { job, active, attention, deliveryOnly } = entry;
    const linked = deliveryOnly ? undefined : entry.linked;
    if (active) running += 1;
    // Don't ask the owner to merge a fix while its PR is being reviewed,
    // or show a second decision when the agents have findings for that PR.
    if (linked && (active || attention)) inReview.add(linked.id);
    if (!attention) continue;
    const repository = repositories.get(job.repository) ?? job.repository;
    tasks.push({
      id: job.id,
      stage: "review",
      title: `${repository} #${job.number}`,
      ...reviewDecision(job, deliveryOnly),
      critical: !!linked && criticalRefs.has(linked.incident),
      service: linked?.service,
      ref: linked?.incident,
      updated: job.updated,
      href: "/reviews",
    });
  }
  return { tasks, inReview, running };
}

/**
 * Place each open incident in exactly one stage, from recorded state only.
 * Use the same work and review queues as the dashboard navigation.
 */
export function pipeline(data: Snapshot, problems: Problem[]): Pipeline {
  const open = data.incidents.filter((item) => item.status === "open");
  const criticalRefs = new Set(
    open.filter((item) => item.severity === "critical").map((item) => item.ref),
  );
  const reviews = reviewTasks(data, criticalRefs);
  const tasks = reviews.tasks;
  const running: Pipeline["running"] = {
    detect: 0,
    investigate: 0,
    fix: 0,
    review: reviews.running,
    confirm: 0,
    learn: 0,
  };
  let settled = 0;
  let stopped = 0;
  const openRefs = new Set(open.map((item) => item.ref));
  const serviceName = (target?: string) =>
    data.services.find((service) => service.id === target)?.name;
  const work = agentWork(data);
  const repairs = new Map(
    work.flatMap(({ job, current }) =>
      current && !("session_id" in job)
        ? [[job.incident, job] as const]
        : [],
    ),
  );

  // Pull requests need a decision even after their incident goes quiet.
  // Merged repairs whose deployment or recovery is unverified also stay in Confirm.
  const confirmHandled = new Set<string>();
  for (const { job, current, active, review, blocked } of work) {
    if ("session_id" in job) continue;
    if (active) running.fix += 1;
    if (review && !reviews.inReview.has(job.id))
      tasks.push({
        id: job.id,
        stage: "review",
        title: job.title || job.incident,
        state: "Pull request ready",
        detail: job.summary || "Read the diff and the checks, then merge it.",
        critical: criticalRefs.has(job.incident),
        updated: job.updated,
        service: job.service,
        ref: job.incident,
        href: trustedPullRequest(job) ?? "/agents",
        action: "Review PR",
      });
    if (job.status === "merged" && current) {
      const verification = job.verification ?? {
        status: "unknown",
        label: "Deployment link unknown",
        summary:
          "Verification evidence is missing. Confirm the deployed revision and fresh production checks.",
        environment: "production",
        manual_verification_required: true,
      };
      if (verification.status === "verified") {
        if (!openRefs.has(job.incident)) settled += 1;
      } else if (!openRefs.has(job.incident)) {
        const targetRef = verification.recurred_incident || job.incident;
        if (!openRefs.has(targetRef)) {
          confirmHandled.add(job.incident);
          tasks.push({
            id: job.id,
            stage: "confirm",
            title: job.title || job.incident,
            state: verification.label,
            detail:
              verification.summary ||
              "Verify the deployed revision and fresh production checks.",
            critical: ["probe_failed", "rolled_back", "recurred"].includes(
              verification.status,
            ),
            updated: job.updated,
            service: job.service,
            ref: targetRef,
            href: `/incidents?ref=${encodeURIComponent(targetRef)}`,
            action: "Inspect timeline",
          });
        }
      }
      continue;
    }
    if (!openRefs.has(job.incident)) {
      if (job.status === "merged" && job.verification?.status === "verified")
        settled += 1;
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
    if (latest?.status === "merged") {
      if (confirmHandled.has(item.ref)) continue;
      const ver = latest.verification;
      tasks.push({
        ...task,
        stage: "confirm",
        state: ver ? ver.label : "Fix merged, incident still open",
        detail:
          ver?.summary ||
          "Check that the fix is deployed. If it is, the original failure is still happening.",
        action: ver ? "Inspect timeline" : "Compare checks",
      });
    } else if (!latest && item.timeline?.status === "recurred")
      tasks.push({
        ...task,
        stage: "confirm",
        state: item.timeline.label,
        detail:
          item.timeline.summary ||
          "The same failure returned after an earlier repair. Automatic repairs are paused.",
        action: "Review recurrence",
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
