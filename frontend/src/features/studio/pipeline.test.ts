import { describe, expect, it } from "vitest";
import type { Incident, Investigation, PullRequestReview, Repair, Snapshot } from "../../types";
import type { Problem } from "./model";
import { pipeline } from "./pipeline";

const incident = (id: number, values: Partial<Incident> = {}): Incident => ({
  ref: `OW-${id}`,
  target: "web",
  title: `Incident ${id}`,
  kind: "application error",
  status: "open",
  severity: "warning",
  opened: 1,
  updated: 10,
  evidence: { message: "Recorded failure" },
  ...values,
});
const repair = (id: number, status: string, values: Partial<Repair> = {}): Repair => ({
  id: `RF-000${id}`,
  incident: `OW-${id}`,
  status,
  updated: 20,
  ...values,
});
const investigation = (id: number, status: string, updated = 20): Investigation => ({
  id: `job-${id}`,
  incident: `OW-${id}`,
  session_id: `session-${id}`,
  status,
  summary: "Likely cause",
  updated,
});
const review = (number: number, values: Partial<PullRequestReview> = {}): PullRequestReview => ({
  id: `PR-000${number}`,
  repository: "gh-42",
  number,
  pr_url: `https://github.com/example/site/pull/${number}`,
  status: "changes_requested",
  updated: 30,
  ...values,
});
const run = (values: Partial<Snapshot>, problems: Problem[] = []) =>
  pipeline(
    { services: [], incidents: [], repairs: [], ...values } as unknown as Snapshot,
    problems,
  );
const placed = (values: Partial<Snapshot>) =>
  run(values).tasks.map((task) => [task.ref, task.stage, task.state]);

describe("workflow pipeline", () => {
  it("places an open incident in the one stage its latest recorded work reached", () => {
    const incidents = [incident(1)];
    expect(placed({ incidents })).toEqual([["OW-1", "detect", "Not investigated"]]);
    expect(
      placed({ incidents, investigations: [investigation(1, "succeeded")] }),
    ).toEqual([["OW-1", "investigate", "Findings ready"]]);
    expect(
      placed({ incidents, repairs: [repair(1, "blocked", { blocked_phase: "validating" })] }),
    ).toEqual([["OW-1", "fix", "Validation failed"]]);
    expect(
      placed({
        incidents,
        repairs: [repair(1, "pr_open", { pr_url: "https://github.com/a/b/pull/1" })],
      }),
    ).toEqual([["OW-1", "review", "Pull request ready"]]);
    expect(placed({ incidents, repairs: [repair(1, "merged")] })).toEqual([
      ["OW-1", "confirm", "Fix merged, incident still open"],
    ]);
  });

  it("shows running agents as progress instead of asking for a decision", () => {
    const result = run({
      incidents: [incident(1), incident(2)],
      repairs: [repair(1, "coding"), repair(2, "blocked")],
      investigations: [investigation(2, "running", 30)],
    });
    expect(result.tasks).toEqual([]);
    expect(result.running).toMatchObject({ fix: 1, investigate: 1 });
  });

  it("prefers findings that are newer than a stopped fix", () => {
    const values = { incidents: [incident(1)], repairs: [repair(1, "blocked")] };
    expect(
      placed({ ...values, investigations: [investigation(1, "succeeded", 30)] })[0][1],
    ).toBe("investigate");
    expect(
      placed({ ...values, investigations: [investigation(1, "succeeded", 5)] })[0][1],
    ).toBe("fix");
  });

  it("returns an incident to detect when its fix was closed or cancelled", () => {
    for (const status of ["closed", "cancelled"])
      expect(placed({ incidents: [incident(1)], repairs: [repair(1, status)] })[0][1]).toBe("detect");
  });

  it("counts finished work on quiet incidents without asking for a decision", () => {
    const result = run({
      incidents: [incident(1, { status: "resolved" })],
      repairs: [
        repair(1, "merged", {
          verification: {
            status: "verified",
            label: "Verified recovery",
            summary: "Fresh checks passed.",
            environment: "production",
            manual_verification_required: false,
          },
        }),
        repair(2, "blocked"),
      ],
    });
    expect(result).toMatchObject({ tasks: [], settled: 1, stopped: 1 });
  });

  it("keeps an open pull request visible after its incident goes quiet", () => {
    expect(
      placed({
        incidents: [incident(1, { status: "resolved" })],
        repairs: [repair(1, "pr_open", { pr_url: "https://github.com/a/b/pull/1" })],
      }),
    ).toEqual([["OW-1", "review", "Pull request ready"]]);
  });

  it("routes standalone PR decisions and comment failures to Agent reviews", () => {
    const result = run({
      review_repositories: [{ id: "gh-42", github: "example/site" }],
      pr_reviews: [
        review(1),
        review(2, { status: "blocked", error: "Could not load diff." }),
        review(3, { status: "passed", comment_status: "failed" }),
        review(4, { status: "reviewing" }),
        review(5, { status: "passed", comment_status: "pending" }),
        review(6, { status: "passed", comment_status: "posted" }),
      ],
    });
    expect(result.running).toMatchObject({ fix: 0, review: 2 });
    expect(result.tasks.map(({ title, state, href }) => [title, state, href])).toEqual([
      ["example/site #1", "Agents suggest changes", "/reviews"],
      ["example/site #2", "Review did not finish", "/reviews"],
      ["example/site #3", "GitHub comment failed", "/reviews"],
    ]);
    expect(result.tasks[1].detail).toBe("Could not load diff.");
  });

  it.each(["closed", "merged", "pr_open"])(
    "tracks delivery separately from earlier findings on a %s repair PR",
    (status) => {
      const earlier = review(1, {
        automatic: true, comment_status: "failed", updated: 60,
      });
      const latest = review(1, { id: "PR-0002", status: "passed" });
      const repairs = [repair(1, status, { pr_url: earlier.pr_url })];
      const result = run({ repairs, pr_reviews: [latest, earlier] });
      expect(result.tasks.filter((task) => task.id === earlier.id)).toMatchObject([
        { state: "GitHub comment failed", href: "/reviews", action: "Check delivery" },
      ]);
      expect(result.tasks.some((task) => task.state === "Pull request ready"))
        .toBe(status === "pr_open");
      const resolved = run({
        repairs,
        pr_reviews: [latest, { ...earlier, comment_status: "posted" }],
      });
      expect(resolved.tasks.some((task) => task.id === earlier.id)).toBe(false);
    },
  );

  it.each(["pending", "failed"] as const)(
    "keeps a passed repair PR ready while delivery is %s",
    (comment_status) => {
      const job = review(1, { status: "passed", automatic: true, comment_status });
      const result = run({
        incidents: [incident(1)],
        repairs: [repair(1, "pr_open", { pr_url: job.pr_url })],
        pr_reviews: [job],
      });
      expect(result.tasks.find((task) => task.ref === "OW-1")).toMatchObject({
        state: "Pull request ready", href: job.pr_url,
      });
      expect(result.running.review).toBe(comment_status === "pending" ? 1 : 0);
      const deliveries = result.tasks.filter((task) => task.state === "GitHub comment failed");
      expect(deliveries).toHaveLength(comment_status === "failed" ? 1 : 0);
    },
  );

  it.each([true, undefined])(
    "uses the server's current head before a higher job ID (superseded=%s)",
    (superseded) => {
      const current = review(1, { superseded: false });
      const later = review(1, { id: "PR-0002", status: "passed", superseded });
      for (const pr_reviews of [[current, later], [later, current]]) {
        expect(run({ pr_reviews }).tasks).toMatchObject([
          { id: current.id, state: "Agents suggest changes" },
        ]);
      }
    },
  );

  it("keeps only delivery work when newer review attempts are outside the snapshot", () => {
    const result = run({
      pr_reviews: [
        review(1, { superseded: true, comment_status: "pending" }),
        review(2, { superseded: true, comment_status: "failed" }),
        review(3, { superseded: true, comment_status: "posted" }),
        review(4, { superseded: true, status: "reviewing" }),
      ],
    });
    expect(result.running.review).toBe(1);
    expect(result.tasks).toMatchObject([{ id: "PR-0002", state: "GitHub comment failed" }]);
  });

  it("requires a manual check instead of suggesting a merge for a partially reviewed fix", () => {
    const partial = review(1, { status: "partial", coverage_limited: true });
    const result = run({
      incidents: [incident(1)],
      repairs: [repair(1, "pr_open", { pr_url: partial.pr_url })],
      pr_reviews: [partial, review(2, { coverage_limited: true })],
    });
    expect(result.running.review).toBe(0);
    expect(result.tasks).toHaveLength(2);
    expect(result.tasks[0]).toMatchObject({
      stage: "review", state: "Partial review", ref: "OW-1", href: "/reviews",
      detail: "Check the hidden changes manually before you merge.",
    });
    expect(result.tasks[1]).toMatchObject({
      state: "Agents suggest changes",
      detail: "Read the findings and check the hidden changes manually.",
    });
  });

  it("shows one decision for a repair PR with active or superseded findings", () => {
    const pr = "https://github.com/Example/Site/pull/1/";
    const linked = {
      incidents: [incident(1, { severity: "critical" })],
      repairs: [repair(1, "pr_open", { pr_url: pr })],
    };
    const result = run({ ...linked, pr_reviews: [review(1)] });
    expect(result.tasks).toHaveLength(1);
    expect(result.tasks[0]).toMatchObject({
      stage: "review", ref: "OW-1", critical: true, href: "/reviews",
    });
    const active = run({
      ...linked,
      pr_reviews: [review(1, { status: "reviewing" })],
    });
    expect(active.running.review).toBe(1);
    expect(active.tasks).toHaveLength(0);
    const completed = run({
      ...linked,
      pr_reviews: [review(1, { updated: 99 }), review(1, { id: "PR-0002", status: "passed" })],
    });
    expect(completed.tasks).toHaveLength(1);
    expect(completed.tasks[0]).toMatchObject({ state: "Pull request ready", href: pr });
    const settled = run({
      repairs: [
        repair(1, "merged", {
          pr_url: pr,
          verification: {
            status: "verified",
            label: "Verified recovery",
            summary: "Fresh checks passed.",
            environment: "production",
            manual_verification_required: false,
          },
        }),
      ],
      pr_reviews: [review(1)],
    });
    expect(settled).toMatchObject({ tasks: [], settled: 1 });
  });

  it("groups one provider outage into a single task and never offers an agent for it", () => {
    const gap = { kind: "monitoring", evidence: { error: "Token expired" } };
    const services = ["web", "api"].map((id) => ({
      id, name: id, provider: "Railway", account: "default",
    })) as unknown as Snapshot["services"];
    const { tasks } = run({
      services,
      incidents: [incident(1, gap), incident(2, { ...gap, target: "api" })],
    });
    expect(tasks).toHaveLength(1);
    expect(tasks[0]).toMatchObject({ state: "Monitoring gap", service: "web and 1 more" });
    expect(tasks[0].investigate).toBeUndefined();
  });

  it("orders critical incidents first, then the work closest to done", () => {
    const proposal = {
      id: "p", title: "Repeated errors", summary: "Seen twice", priority: "high", status: "proposed", updated: 99,
    } as Problem;
    const { tasks } = run(
      {
        incidents: [
          incident(1),
          incident(2),
          incident(3),
          incident(4),
          incident(5, { severity: "critical" }),
        ],
        repairs: [repair(2, "blocked"), repair(3, "pr_open"), repair(4, "merged")],
      },
      [proposal],
    );
    expect(tasks.map((task) => task.ref ?? task.id)).toEqual([
      "OW-5", "OW-4", "OW-3", "OW-2", "OW-1", "p",
    ]);
  });

  it("keeps unverified merged fixes in confirm and counts only verified fixes as settled", () => {
    const awaiting = repair(1, "merged", {
      verification: {
        status: "awaiting_deployment",
        label: "Awaiting deployment",
        summary: "Still on pre-merge revision.",
        environment: "production",
        manual_verification_required: false,
      },
    });
    const manual = repair(2, "merged", {
      verification: {
        status: "manual_verification_required",
        label: "Needs manual verification",
        summary: "Quiet logs alone cannot confirm the fix.",
        environment: "production",
        manual_verification_required: true,
      },
    });
    const verified = repair(3, "merged", {
      verification: {
        status: "verified",
        label: "Verified recovery",
        summary: "Fresh probes and coverage passed.",
        environment: "production",
        manual_verification_required: false,
      },
    });
    const result = run({
      incidents: [
        incident(1, { status: "resolved" }),
        incident(2, { status: "resolved" }),
        incident(3, { status: "resolved" }),
      ],
      repairs: [awaiting, manual, verified],
    });
    expect(result.settled).toBe(1);
    expect(result.tasks.map((task) => [task.ref, task.stage, task.state])).toEqual([
      ["OW-1", "confirm", "Awaiting deployment"],
      ["OW-2", "confirm", "Needs manual verification"],
    ]);
  });

  it("places an open recurring incident in confirm for owner review", () => {
    const recurring = incident(2, {
      status: "open",
      severity: "critical",
      timeline: {
        target: "web",
        environment: "production",
        incident_ref: "OW-2",
        repair_ref: "RF-0001",
        prior_incident_ref: "OW-1",
        status: "recurred",
        label: "Failure recurred",
        summary: "Recurred after verified recovery. Automatic repairs paused.",
        manual_verification_required: false,
        steps: [],
      },
    });
    expect(placed({ incidents: [recurring] })).toEqual([
      ["OW-2", "confirm", "Failure recurred"],
    ]);
  });

  it("treats omitted and null verification on a resolved merged repair as unknown in confirm until verified", () => {
    const resolved = [incident(1, { status: "resolved" })];
    const omitted = run({
      incidents: resolved,
      repairs: [repair(1, "merged")],
    });
    expect(omitted.settled).toBe(0);
    expect(omitted.tasks.map((task) => [task.ref, task.stage, task.state])).toEqual([
      ["OW-1", "confirm", "Deployment link unknown"],
    ]);

    const unverified = run({
      incidents: resolved,
      repairs: [repair(1, "merged", { verification: null })],
    });
    expect(unverified.settled).toBe(0);
    expect(unverified.tasks.map((task) => [task.ref, task.stage, task.state])).toEqual([
      ["OW-1", "confirm", "Deployment link unknown"],
    ]);

    const verified = run({
      incidents: resolved,
      repairs: [
        repair(1, "merged", {
          verification: {
            status: "verified",
            label: "Verified recovery",
            summary: "Fresh checks passed.",
            environment: "production",
            manual_verification_required: false,
          },
        }),
      ],
    });
    expect(verified.settled).toBe(1);
    expect(verified.tasks).toEqual([]);
  });
});


it("brings the latest urgent or incomplete scan into Workflow with a pinned link", () => {
  const base = { repository: "store", base: "main", updated: 10 };
  const result = run({
    review_repositories: [{ id: "store", github: "owner/store" }],
    repository_scans: [
      { ...base, id: "SC-0001", status: "complete", updated: 55, by_severity: { high: 2 } },
      { ...base, id: "SC-0002", status: "partial", by_severity: { critical: 1 } },
      { ...base, id: "SC-0003", repository: "web", status: "scanning" },
      { ...base, id: "SC-0004", repository: "docs", status: "complete", by_severity: { low: 3 } },
    ],
  });
  expect(result.running.review).toBe(1);
  expect(result.tasks).toHaveLength(1);
  expect(result.tasks[0]).toMatchObject({
    title: "owner/store", state: "Security findings", critical: true, id: "SC-0002",
    detail: "1 critical · 0 high · Partial coverage", href: "/reviews?repository=store&scan=SC-0002",
  });
});
