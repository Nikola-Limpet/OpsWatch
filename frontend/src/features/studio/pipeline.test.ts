import { describe, expect, it } from "vitest";
import type { Incident, Investigation, Repair, Snapshot } from "../../types";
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
      repairs: [repair(1, "merged"), repair(2, "blocked")],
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
});
