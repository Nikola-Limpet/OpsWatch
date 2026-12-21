import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ReportsPage, StudioPage, WorkflowPage } from "./pages";
import { studioKeys } from "./queries";
import type { Snapshot } from "../../types";
import { choose } from "../../test/select";
import { TooltipProvider } from "@/components/ui/tooltip";

const api = vi.hoisted(() => ({
  request: vi.fn(),
  action: vi.fn(),
  snapshot: {
    automation: undefined as undefined | {
      notifications: string; telegram_enabled: boolean; warning_after_seconds: number;
    },
    projects: [] as { id: string; name: string }[],
    services: [] as { id: string; name: string; environment: string }[],
    incidents: [] as object[],
    repairs: [] as object[],
    investigations: [] as object[],
    pr_reviews: [] as Snapshot["pr_reviews"],
    review_failed_deliveries: undefined as number | undefined,
    review_repositories: [] as Snapshot["review_repositories"],
    auto_reviews: undefined as Snapshot["auto_reviews"],
    review_worker: undefined as Snapshot["review_worker"],
    monitor: { status: "running", last_cycle: 1 },
    summary: { total: 0, unknown: 0 },
  },
}));
vi.mock("../../api", () => ({
  ...api,
  useSnapshot: () => ({ data: api.snapshot }),
}));
/** The default `api.action` mock, wrapped by tests that change one action. */
type SavedAction = (...args: unknown[]) => Promise<Record<string, unknown>>;
const sessionId = "00000000-0000-4000-8000-000000000001";
const messageId = "00000000-0000-4000-8000-000000000002";
const preferences = {
  revision: 1,
  principles: ["Read the evidence"],
  stack: ["Python"],
  review_focus: [],
  verification: ["Run tests"],
  notes: "",
  workflow: ["evidence", "hypothesis", "plan", "verify", "report", "learn"],
  updated: 1,
};
const pstack = {
  name: "pstack",
  repository: "https://github.com/cursor/plugins",
  revision: "9580c23600000000000000000000000000000000",
  synced: "2026-01-01",
  license: "MIT",
  adaptation:
    "Read-only workflow guidance adapted for OpsWatch investigations.",
  playbooks: [
    {
      id: "investigation",
      title: "Investigation",
      description: "Understand the recorded issue.",
      used_for: "Chats, reports and all other incidents",
      url: "https://github.com/cursor/plugins/tree/main/pstack",
      steps: ["Collect evidence", "Compare hypotheses"],
    },
    {
      id: "perf-issue",
      title: "Performance issue",
      description: "Measure before optimizing.",
      url: "https://github.com/cursor/plugins/tree/main/pstack",
      steps: ["Measure the slow path", "Verify the change"],
    },
    {
      id: "reflection",
      title: "Reflection",
      description: "Learn from the result.",
      url: "https://github.com/cursor/plugins/tree/main/pstack",
      steps: ["Review the evidence"],
    },
  ],
  principles: [
    {
      id: "evidence",
      title: "Use evidence",
      summary: "Explain conclusions with recorded observations.",
      url: "https://github.com/cursor/plugins/tree/main/pstack",
    },
  ],
};
const context = {
  generated_at: 1,
  scope: { kind: "workspace", id: null },
  coverage: {
    counts: { services: 0 },
    included: { services: 0 },
    historical_measurements: false,
    truncated: false,
  },
  sources: [],
  notes: [],
  assumptions: [],
  monitor: { status: "unknown", last_cycle: null },
};
const session = {
  id: sessionId,
  title: "Recorded investigation",
  role: "chat",
  scope: { kind: "workspace", id: null },
  created: 1,
  updated: 1,
  last_message: "",
  active_job_id: null,
  archived: false,
};
function overview(overrides = {}) {
  return {
    sessions: [session],
    reports: [],
    problems: [],
    preferences,
    pstack,
    worker: {
      status: "not_started",
      queued: 0,
      active_job_id: null,
      last_cycle: null,
    },
    context,
    counts: {},
    has_more: {},
    ...overrides,
  };
}
function mount(component: React.ReactNode) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <TooltipProvider>{component}</TooltipProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}
beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  window.matchMedia = vi.fn().mockReturnValue({
    matches: false,
    addEventListener() {},
    removeEventListener() {},
  });
  window.history.replaceState({}, "", "/studio");
  api.snapshot.projects = [];
  api.snapshot.services = [];
  api.snapshot.automation = undefined;
  api.request.mockResolvedValue(overview());
  api.action.mockImplementation(async (_path, body) => {
    if (body.action === "session_read")
      return {
        session,
        messages: [
          {
            id: messageId,
            session_id: sessionId,
            role: "assistant",
            content: "There is no recorded incident evidence yet.",
            status: "complete",
            job_id: null,
            created: 1,
            updated: 1,
            sources: [],
          },
        ],
        jobs: [],
        has_more: false,
        next_before: null,
        context,
      };
    return {};
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
describe("persistent Studio interfaces", () => {
  it("returns to the selected session without discarding the composer or unrelated URL state", async () => {
    const user = userEvent.setup();
    vi.mocked(window.matchMedia).mockReturnValue({
      ...window.matchMedia(""),
      matches: true,
    });
    window.history.replaceState({ route: 42 }, "", "/studio?view=saved#history");
    mount(<StudioPage />);
    const row = await screen.findByRole("button", { name: /Recorded investigation/ });
    expect(api.action).not.toHaveBeenCalled();
    await user.click(row);
    expect(window.location.search).toBe(`?view=saved&session=${sessionId}`);
    const input = await screen.findByRole("textbox", { name: "Message" });
    await user.type(input, "Keep this draft");
    await user.click(screen.getByRole("button", { name: "Back to sessions" }));
    expect(window.location.search).toBe("?view=saved");
    expect(window.location.hash).toBe("#history");
    expect(window.history.state).toEqual({ route: 42 });
    expect(row).toHaveFocus();
    await user.click(row);
    expect(screen.getByRole("textbox", { name: "Message" })).toHaveValue("Keep this draft");
  });
  it.each([
    ["session", "pending"],
    ["session", "failed"],
    ["report", "pending"],
    ["report", "failed"],
  ])(
    "lets a phone user leave a %s deep link when the read is %s",
    async (kind, state) => {
      const user = userEvent.setup();
      vi.mocked(window.matchMedia).mockReturnValue({
        ...window.matchMedia(""),
        matches: true,
      });
      const path = kind === "session" ? "/studio" : "/reports";
      window.history.replaceState({}, "", `${path}?${kind}=${messageId}&view=saved`);
      if (state === "failed") {
        api.action.mockRejectedValue(new Error("Record unavailable"));
      } else {
        api.action.mockImplementation(() => new Promise(() => {}));
      }
      mount(kind === "session" ? <StudioPage /> : <ReportsPage />);
      if (state === "failed") await screen.findByText(/Record unavailable/);
      const back = await screen.findByRole("button", { name: `Back to ${kind}s` });
      await user.click(back);
      if (state === "pending") expect(api.action.mock.calls[0][2].aborted).toBe(true);
      expect(window.location.search).toBe("?view=saved");
      const heading = screen.getByRole("heading", {
        name: kind === "session" ? "Sessions" : /Saved reports/,
      });
      expect(heading.closest('[tabindex="-1"]')).toHaveFocus();
    },
  );
  it("keeps the recorded feedback selected when a saved conversation is reopened", async () => {
    const user = userEvent.setup();
    let rating: "helpful" | "unhelpful" | null = null;
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "feedback") {
        rating = body.payload.rating;
        return { feedback: { rating } };
      }
      if (body.action === "session_read")
        return {
          session,
          messages: [
            {
              id: messageId,
              session_id: sessionId,
              role: "assistant",
              content: "A saved finding.",
              status: "complete",
              feedback: rating,
              job_id: null,
              created: 1,
              updated: 1,
              sources: [],
            },
          ],
          jobs: [],
          has_more: false,
          next_before: null,
          context,
        };
      return {};
    });
    const first = mount(<StudioPage />);
    await user.click(await screen.findByRole("button", { name: "Helpful" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Helpful" })).toHaveAttribute(
        "aria-pressed",
        "true",
      ),
    );
    first.unmount();
    mount(<StudioPage />);
    expect(
      await screen.findByRole("button", { name: "Helpful" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Unhelpful" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });
  it("resolves saved scope identities to recorded project and service names", async () => {
    api.snapshot.projects = [{ id: "project-hash", name: "Northstar" }];
    api.snapshot.services = [
      { id: "service-hash", name: "Checkout API", environment: "production" },
    ];
    const projectSession = {
      ...session,
      scope: { kind: "project", id: "project-hash" },
    };
    api.request.mockResolvedValue(overview({ sessions: [projectSession] }));
    api.action.mockResolvedValue({
      session: projectSession,
      messages: [],
      jobs: [],
      has_more: false,
      next_before: null,
      context: { ...context, scope: { kind: "service", id: "service-hash" } },
    });
    mount(<StudioPage />);
    expect(await screen.findByText("Project · Northstar")).toBeInTheDocument();
    expect(screen.getByText("Service · Checkout API")).toBeInTheDocument();
  });
  it("loads older saved sessions and includes them in the existing search", async () => {
    const user = userEvent.setup();
    const older = {
      ...session,
      id: "00000000-0000-4000-8000-000000000010",
      title: "Earlier scoped investigation",
      updated: 0.5,
    };
    api.request.mockResolvedValue(overview({ has_more: { sessions: true } }));
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "collection_read")
        return { items: [older], has_more: false, next_before: null };
      if (body.action === "session_read")
        return {
          session,
          messages: [],
          jobs: [],
          has_more: false,
          next_before: null,
          context,
        };
      return {};
    });
    mount(<StudioPage />);
    await user.click(
      await screen.findByRole("button", { name: "Load older sessions" }),
    );
    await screen.findByRole("button", { name: /Earlier scoped investigation/ });
    await user.type(
      screen.getByRole("textbox", { name: "Search sessions" }),
      "Earlier scoped",
    );
    expect(
      screen.getByRole("button", { name: /Earlier scoped investigation/ }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: /Recorded investigation Investigator/,
      }),
    ).toBeNull();
    expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
      action: "collection_read",
      payload: { collection: "sessions", before: sessionId, limit: 20 },
    }, expect.any(AbortSignal));
  });
  it.each(["reports", "problems"] as const)(
    "loads older %s without duplicating records already in the overview",
    async (collection) => {
      const user = userEvent.setup();
      const current = {
        id: "00000000-0000-4000-8000-000000000020",
        title: "Current saved work",
        updated: 2,
        created: 2,
        scope: session.scope,
        status: collection === "reports" ? "succeeded" : "proposed",
        summary: "Current proposal",
        priority: "medium",
        validation: "Check the next sample",
        revision: 1,
        notes: "",
        evidence_refs: [],
        source_report_id: null,
      };
      const older = {
        ...current,
        id: "00000000-0000-4000-8000-000000000021",
        title: "Earlier saved work",
        updated: 1,
        created: 1,
      };
      api.request.mockResolvedValue(
        overview({ [collection]: [current], has_more: { [collection]: true } }),
      );
      api.action.mockImplementation(async (_path, body) =>
        body.action === "collection_read"
          ? { items: [current, older], has_more: false, next_before: null }
          : {},
      );
      mount(collection === "reports" ? <ReportsPage /> : <WorkflowPage />);
      await user.click(
        await screen.findByRole("button", {
          name: `Load older ${collection === "problems" ? "proposals" : collection}`,
        }),
      );
      expect(
        await screen.findByRole("button", { name: /Earlier saved work/ }),
      ).toBeInTheDocument();
      expect(
        screen.getAllByRole("button", { name: /Current saved work/ }),
      ).toHaveLength(1);
      expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
        action: "collection_read",
        payload: { collection, before: current.id, limit: 20 },
      }, expect.any(AbortSignal));
    },
  );
  it("shows which model inputs were included when a saved context is bounded", async () => {
    api.action.mockResolvedValue({
      session,
      messages: [],
      jobs: [],
      has_more: false,
      next_before: null,
      context: {
        ...context,
        coverage: {
          ...context.coverage,
          truncated: true,
          prompt: {
            limit_bytes: 60000,
            bytes: 49000,
            available: {
              history: 15,
              feedback: 8,
              existing_problems: 12,
              preference_items: 10,
              preference_notes_characters: 400,
            },
            selected: {
              history: 8,
              feedback: 8,
              existing_problems: 12,
              preference_items: 10,
              preference_notes_characters: 400,
            },
            included: {
              history: 4,
              feedback: 2,
              existing_problems: 3,
              preference_items: 6,
              preference_notes_characters: 200,
            },
            truncated: true,
            omissions: [
              "history",
              "feedback",
              "existing_problems",
              "preference review_focus",
              "preference notes",
            ],
          },
        },
      },
    });
    mount(<StudioPage />);
    expect(
      await screen.findByRole("button", { name: /Model input coverage/ }),
    ).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Services").parentElement).toHaveTextContent(
      "None recorded",
    );
    expect(screen.getByText("Projects").parentElement).toHaveTextContent(
      "Unverified",
    );
    expect(screen.getByText("Recent messages").parentElement).toHaveTextContent(
      "4 / 15",
    );
    expect(screen.getByText("Saved feedback").parentElement).toHaveTextContent(
      "2 / 8",
    );
    expect(screen.getByText("Open proposals").parentElement).toHaveTextContent(
      "3 / 12",
    );
    expect(
      screen.getByText("Preference items").parentElement,
    ).toHaveTextContent("6 / 10");
    expect(screen.getByText("Conversation history")).toBeInTheDocument();
    expect(screen.getByText("Review focus preferences")).toBeInTheDocument();
    expect(screen.getByText("49,000 / 60,000 bytes")).toBeInTheDocument();
  });
  it("saves the selected pstack playbook with a new session", async () => {
    const user = userEvent.setup();
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "session_create")
        return {
          session: {
            ...session,
            role: body.payload.role,
            playbook: body.payload.playbook,
          },
        };
      if (body.action === "session_read")
        return {
          session,
          messages: [],
          jobs: [],
          has_more: false,
          next_before: null,
          context,
        };
      return {};
    });
    mount(<StudioPage />);
    const start = await screen.findByRole("button", { name: "New session" });
    expect(screen.queryByRole("radio", { name: "Improvement agent" })).toBeNull();
    await user.click(start);
    await user.click(
      await screen.findByRole("radio", { name: "Improvement agent" }),
    );
    const playbook = screen.getByRole("combobox", { name: "Pstack playbook" });
    expect(playbook).toHaveTextContent("Reflection");
    await choose(playbook, "Performance issue", user);
    expect(api.action).not.toHaveBeenCalledWith(
      "/api/studio/actions",
      expect.objectContaining({ action: "session_create" }),
    );
    await user.click(screen.getByRole("button", { name: "Create session" }));
    await waitFor(() =>
      expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
        action: "session_create",
        payload: {
          role: "improvement",
          scope: { kind: "workspace", id: null },
          playbook: "perf-issue",
        },
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Create session" })).toBeNull(),
    );
  });
  it("states when each playbook is used and where its text came from", async () => {
    const user = userEvent.setup();
    mount(<WorkflowPage />);
    await user.click(await screen.findByRole("button", { name: /^Agent playbooks/ }));
    const source = screen.getByRole("link", { name: /Source revision/ });
    expect(source).toHaveAttribute(
      "href",
      `https://github.com/cursor/plugins/commit/${pstack.revision}`,
    );
    await user.click(
      screen.getByRole("button", { name: /Chats, reports and all other incidents/ }),
    );
    expect(screen.getByText("Collect evidence")).toBeInTheDocument();
    expect(
      screen.getByText("Explain conclusions with recorded observations."),
    ).toBeInTheDocument();
    expect(screen.getByText(pstack.adaptation)).toBeInTheDocument();
  });
  it("asks for a guidance check only after a monthly comparison was missed", async () => {
    const user = userEvent.setup();
    const synced = (days: number) =>
      overview({
        pstack: {
          ...pstack,
          synced: new Date(Date.now() - days * 86_400_000).toISOString().slice(0, 10),
        },
      });
    api.request.mockResolvedValue(synced(10));
    const recent = mount(<WorkflowPage />);
    expect(await screen.findByText(/^Synced 1\d days ago$/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Agent playbooks/ }));
    expect(screen.queryByText(/update-pstack/)).toBeNull();
    recent.unmount();
    api.request.mockResolvedValue(synced(60));
    mount(<WorkflowPage />);
    expect(await screen.findByText(/Check for updates/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Agent playbooks/ }));
    expect(screen.getByText(/update-pstack\.py --check/)).toBeInTheDocument();
  });
  it("sends the typed message to the selected saved session and preserves server evidence", async () => {
    const user = userEvent.setup();
    mount(<StudioPage />);
    await screen.findByText("There is no recorded incident evidence yet.");
    await user.type(
      screen.getByRole("textbox", { name: "Message" }),
      "What is recorded?",
    );
    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() =>
      expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
        action: "message_send",
        payload: { session_id: sessionId, content: "What is recorded?" },
      }),
    );
    expect(
      screen.queryByText(/looked at your application context/i),
    ).toBeNull();
  });
  it("keeps a failed message in the composer and does not retry its action", async () => {
    const user = userEvent.setup();
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "session_read")
        return {
          session,
          messages: [],
          jobs: [],
          has_more: false,
          next_before: null,
          context,
        };
      if (body.action === "message_send")
        throw new Error("The local worker is unavailable.");
      return {};
    });
    mount(<StudioPage />);
    const input = await screen.findByRole("textbox", { name: "Message" });
    await user.type(input, "Keep my question");
    await user.click(screen.getByRole("button", { name: "Send message" }));
    await screen.findByText("The local worker is unavailable.");
    await waitFor(() =>
      expect((input as HTMLTextAreaElement).value).toBe("Keep my question"),
    );
    expect(
      api.action.mock.calls.filter(
        ([, body]) => body.action === "message_send",
      ),
    ).toHaveLength(1);
  });
  it("loads older saved messages without removing the latest response", async () => {
    const user = userEvent.setup();
    const olderId = "00000000-0000-4000-8000-000000000003";
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "session_read")
        return {
          session,
          messages: [
            {
              id: body.payload.before ? olderId : messageId,
              session_id: sessionId,
              role: "assistant",
              content: body.payload.before
                ? "Earlier recorded response."
                : "Latest recorded response.",
              status: "complete",
              job_id: null,
              created: body.payload.before ? 1 : 2,
              updated: 2,
              sources: [],
            },
          ],
          jobs: [],
          has_more: !body.payload.before,
          next_before: body.payload.before ? null : messageId,
          context,
        };
      return {};
    });
    mount(<StudioPage />);
    await screen.findByText("Latest recorded response.");
    await user.click(
      screen.getByRole("button", { name: "Load older messages" }),
    );
    await screen.findByText("Earlier recorded response.");
    expect(screen.getByText("Latest recorded response.")).toBeInTheDocument();
    expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
      action: "session_read",
      payload: { session_id: sessionId, limit: 20, before: messageId },
    }, expect.any(AbortSignal));
  });
  it("offers Undo after archiving and keeps the saved conversation", async () => {
    const user = userEvent.setup();
    let archived = false;
    const read = api.action.getMockImplementation() as SavedAction;
    api.action.mockImplementation(async (path, body, signal) => {
      if (body.action === "session_update") {
        archived = body.payload.archived;
        return { session: { ...session, archived, updated: 2 } };
      }
      const result = await read(path, body, signal);
      return body.action === "session_read"
        ? { ...result, session: { ...session, archived } }
        : result;
    });
    mount(<StudioPage />);
    await screen.findByText("There is no recorded incident evidence yet.");
    await user.click(screen.getByRole("button", { name: "Archive session" }));
    expect(
      await screen.findByText("Session archived. Its messages stay saved."),
    ).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();
    expect(
      screen.getByText("There is no recorded incident evidence yet."),
    ).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Undo archive" }));
    expect(
      await screen.findByRole("textbox", { name: "Message" }),
    ).toBeVisible();
    const updates = api.action.mock.calls
      .map(([, body]) => body)
      .filter((body) => body.action === "session_update");
    expect(updates.map((body) => body.payload)).toEqual([
      { session_id: sessionId, archived: true },
      { session_id: sessionId, archived: false },
    ]);
  });
  it("explains why a running session cannot be archived yet", async () => {
    const user = userEvent.setup();
    const jobId = "00000000-0000-4000-8000-000000000005";
    const read = api.action.getMockImplementation() as SavedAction;
    api.action.mockImplementation(async (path, body, signal) => {
      const result = await read(path, body, signal);
      return body.action === "session_read"
        ? {
            ...result,
            session: { ...session, active_job_id: jobId },
            jobs: [
              { id: jobId, session_id: sessionId, kind: "chat", status: "running", error: null },
            ],
          }
        : result;
    });
    mount(<StudioPage />);
    const archive = await screen.findByRole("button", { name: "Archive session" });
    await waitFor(() => expect(archive).toHaveAttribute("aria-disabled", "true"));
    await user.hover(archive);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Archive session after the current job finishes or is cancelled.",
    );
    await user.click(archive);
    expect(
      api.action.mock.calls.some(([, body]) => body.action === "session_update"),
    ).toBe(false);
  });
  it("cancels the selected session queued job through the persistent action", async () => {
    const user = userEvent.setup();
    const jobId = "00000000-0000-4000-8000-000000000004";
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "session_read")
        return {
          session: { ...session, active_job_id: jobId },
          messages: [
            {
              id: messageId,
              session_id: sessionId,
              role: "assistant",
              content: "",
              status: "queued",
              job_id: jobId,
              created: 1,
              updated: 1,
              sources: [],
            },
          ],
          jobs: [
            {
              id: jobId,
              session_id: sessionId,
              kind: "chat",
              status: "queued",
              error: null,
            },
          ],
          has_more: false,
          next_before: null,
          context,
        };
      return {};
    });
    mount(<StudioPage />);
    await user.click(await screen.findByRole("button", { name: "Cancel job" }));
    await waitFor(() =>
      expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
        action: "job_cancel",
        payload: { job_id: jobId },
      }),
    );
  });
  it("keeps edited preferences visible after a revision conflict", async () => {
    const user = userEvent.setup();
    api.action.mockRejectedValue(
      new Error("Preference revision conflict. Reload saved preferences."),
    );
    mount(<WorkflowPage />);
    await user.click(
      await screen.findByRole("button", { name: /^Engineering preferences/ }),
    );
    const field = screen.getByRole("textbox", {
      name: "Engineering principles",
    });
    await user.clear(field);
    await user.type(field, "Keep this draft");
    await user.click(screen.getByRole("button", { name: "Save preferences" }));
    await screen.findByText(/Preference revision conflict/);
    expect((field as HTMLTextAreaElement).value).toBe("Keep this draft");
    expect(api.action).toHaveBeenCalledWith(
      "/api/studio/actions",
      expect.objectContaining({
        action: "preferences_update",
        payload: expect.objectContaining({
          revision: 1,
          principles: ["Keep this draft"],
        }),
      }),
    );
  });
  it("keeps a preferences draft when its section is closed and reopened", async () => {
    const user = userEvent.setup();
    mount(<WorkflowPage />);
    const section = await screen.findByRole("button", {
      name: /^Engineering preferences/,
    });
    await user.click(section);
    const name = "Engineering principles";
    await user.clear(screen.getByRole("textbox", { name }));
    await user.type(screen.getByRole("textbox", { name }), "Keep this draft");
    await user.click(section);
    expect(screen.queryByRole("textbox", { name })).toBeNull();
    await user.click(section);
    expect(screen.getByRole("textbox", { name })).toHaveValue("Keep this draft");
  });
  it("reloads the current saved preference revision after a conflict", async () => {
    const user = userEvent.setup();
    api.action.mockRejectedValue(
      new Error(
        "Preferences changed. Reload their current revision before saving.",
      ),
    );
    mount(<WorkflowPage />);
    await user.click(
      await screen.findByRole("button", { name: /^Engineering preferences/ }),
    );
    const field = screen.getByRole("textbox", {
      name: "Engineering principles",
    });
    await user.clear(field);
    await user.type(field, "Unsaved draft");
    await user.click(screen.getByRole("button", { name: "Save preferences" }));
    await screen.findByText(/Preferences changed/);
    api.request.mockResolvedValue(
      overview({
        preferences: {
          ...preferences,
          revision: 2,
          principles: ["Current saved principle"],
        },
      }),
    );
    await user.click(
      screen.getByRole("button", { name: "Reload saved preferences" }),
    );
    await waitFor(() =>
      expect((field as HTMLTextAreaElement).value).toBe(
        "Current saved principle",
      ),
    );
    expect(screen.getByText("Revision 2")).toBeInTheDocument();
  });
  it.each(["failed", "interrupted", "cancelled"])(
    "shows a saved %s report error without loading while its detail read waits",
    async (status) => {
      const user = userEvent.setup();
      const report = {
        id: "00000000-0000-4000-8000-000000000033",
        title: "Stopped report",
        scope: session.scope,
        session_id: sessionId,
        job_id: messageId,
        status,
        period: "day",
        window_start: 1,
        window_end: 2,
        created: 2,
        updated: 2,
        preference_revision: 1,
        error: "The agent response could not be validated.",
        sources: [],
      };
      api.request.mockResolvedValue(overview({ reports: [report] }));
      api.action.mockImplementation(() => new Promise(() => {}));
      mount(<ReportsPage />);
      await user.click(await screen.findByRole("button", { name: /Stopped report/ }));
      expect(screen.getByText(report.error)).toBeInTheDocument();
      expect(screen.queryByText("Loading report…")).toBeNull();
      expect(screen.queryByRole("button", { name: "Cancel job" })).toBeNull();
      expect(screen.queryByText("No report content was recorded for this job.")).toBeNull();
    },
  );
  it("replaces stale running details when a newer saved report summary has failed", async () => {
    const user = userEvent.setup();
    const report = {
      id: "00000000-0000-4000-8000-000000000035",
      title: "Report that stopped",
      scope: session.scope,
      session_id: sessionId,
      job_id: messageId,
      status: "running",
      period: "day",
      window_start: 1,
      window_end: 2,
      created: 2,
      updated: 2,
      preference_revision: 1,
      error: null,
      sources: [],
    };
    api.request.mockResolvedValue(overview({ reports: [report] }));
    api.action.mockResolvedValue({ report: { ...report, content: null } });
    const { client } = mount(<ReportsPage />);
    await user.click(await screen.findByRole("button", { name: /Report that stopped/ }));
    await screen.findByRole("heading", { name: "Report is being written" });
    await act(async () => {
      client.setQueryData(studioKeys.overview, overview({
        reports: [{ ...report, status: "failed", updated: 3, error: "Hourly agent limit reached." }],
      }));
    });
    await screen.findByText("Hourly agent limit reached.");
    expect(screen.queryByRole("heading", { name: "Report is being written" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel job" })).toBeNull();
  });
  it.each(["failed", "running"])(
    "refreshes cached %s details when a newer summary records recovered success",
    async (status) => {
      const user = userEvent.setup();
      const report = {
        id: "00000000-0000-4000-8000-000000000036",
        title: "Recovered report",
        scope: session.scope,
        session_id: sessionId,
        job_id: messageId,
        status,
        period: "day",
        window_start: 1,
        window_end: 2,
        created: 2,
        updated: 2,
        preference_revision: 1,
        content: null,
        error: status === "failed" ? "Response validation failed." : null,
        sources: [],
      };
      let finishRead!: (value: unknown) => void;
      const refreshedRead = new Promise((resolve) => {
        finishRead = resolve;
      });
      api.request.mockResolvedValue(overview({ reports: [report] }));
      api.action.mockResolvedValueOnce({ report });
      api.action.mockImplementation(() => refreshedRead);
      const { client } = mount(<ReportsPage />);
      await user.click(await screen.findByRole("button", { name: /Recovered report/ }));
      await waitFor(() =>
        expect(client.getQueryData(studioKeys.report(report.id))).toEqual({ report }),
      );
      const recovered = { ...report, status: "succeeded", updated: 3, error: null };
      const { content: _content, ...summary } = recovered;
      await act(async () => {
        client.setQueryData(studioKeys.overview, overview({ reports: [summary] }));
      });
      await screen.findByText("Loading report…");
      expect(screen.queryByText("No report content was recorded for this job.")).toBeNull();
      expect(screen.queryByText("Response validation failed.")).toBeNull();
      expect(api.action.mock.calls.filter(([, body]) => body.action === "report_read")).toHaveLength(2);
      await act(async () => {
        finishRead({ report: { ...recovered, content: "Recovered report findings." } });
      });
      await screen.findByText("Recovered report findings.");
      expect(screen.queryByText("Loading report…")).toBeNull();
      expect(screen.queryByText("No report content was recorded for this job.")).toBeNull();
    },
  );
  it("finishes saving a report after its create response while a refresh is still pending", async () => {
    const user = userEvent.setup();
    const report = {
      id: "00000000-0000-4000-8000-000000000034",
      title: "New saved report",
      scope: session.scope,
      session_id: sessionId,
      job_id: messageId,
      status: "queued",
      period: "day",
      window_start: 1,
      window_end: 2,
      created: 2,
      updated: 2,
      preference_revision: 1,
      content: null,
      error: null,
      sources: [],
    };
    api.request.mockResolvedValueOnce(overview());
    api.request.mockImplementation(() => new Promise(() => {}));
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "report_create") return { report, session };
      if (body.action === "report_read") return { report };
      return {};
    });
    mount(<ReportsPage />);
    await user.click(await screen.findByRole("button", { name: "Generate report" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Generate report" })).toBeEnabled(),
    );
    await screen.findByRole("heading", { name: "New saved report" });
    expect(window.location.search).toBe(`?report=${report.id}`);
    expect(api.action.mock.calls.filter(([, body]) => body.action === "report_create")).toHaveLength(1);
  });
  it("keeps an unacknowledged create pending and ignores another form submission", async () => {
    const user = userEvent.setup();
    api.action.mockImplementation(() => new Promise(() => {}));
    mount(<ReportsPage />);
    const button = await screen.findByRole("button", { name: "Generate report" });
    await user.click(button);
    expect(await screen.findByRole("button", { name: "Saving report job…" })).toBeDisabled();
    fireEvent.submit(button.closest("form")!);
    await act(async () => {});
    expect(screen.getByRole("button", { name: "Saving report job…" })).toBeDisabled();
    expect(api.action.mock.calls.filter(([, body]) => body.action === "report_create")).toHaveLength(1);
  });
  it("preserves the report draft after create fails and permits an explicit retry", async () => {
    const user = userEvent.setup();
    api.action.mockRejectedValue(new Error("The report could not be saved."));
    mount(<ReportsPage />);
    const title = await screen.findByRole("textbox", { name: /Title/ });
    await user.type(title, "Keep this report draft");
    await user.click(screen.getByRole("button", { name: "Generate report" }));
    await screen.findByText("The report could not be saved.");
    expect(title).toHaveValue("Keep this report draft");
    expect(api.action.mock.calls.filter(([, body]) => body.action === "report_create")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Generate report" }));
    await waitFor(() =>
      expect(api.action.mock.calls.filter(([, body]) => body.action === "report_create")).toHaveLength(2),
    );
  });
  it("shows loading while a saved report summary waits for its full content", async () => {
    const user = userEvent.setup();
    const report = {
      id: "00000000-0000-4000-8000-000000000030",
      title: "Delayed saved report",
      scope: session.scope,
      session_id: sessionId,
      job_id: messageId,
      status: "succeeded",
      period: "day",
      window_start: 1,
      window_end: 2,
      created: 2,
      updated: 2,
      preference_revision: 1,
      error: null,
      sources: [],
    };
    let finishRead!: (value: unknown) => void;
    const detailRead = new Promise((resolve) => {
      finishRead = resolve;
    });
    api.request.mockResolvedValue(overview({ reports: [report] }));
    api.action.mockImplementation(async (_path, body) =>
      body.action === "report_read" ? detailRead : {},
    );
    mount(<ReportsPage />);
    await user.click(
      await screen.findByRole("button", { name: /Delayed saved report/ }),
    );
    expect(
      screen.queryByText("No report content was recorded for this job."),
    ).toBeNull();
    expect(screen.getByText("Loading report…")).toBeInTheDocument();
    await act(async () =>
      finishRead({
        report: { ...report, content: "The full saved findings." },
      }),
    );
    await screen.findByText("The full saved findings.");
  });
  it("keeps failed report reads unavailable and retries without claiming an empty report", async () => {
    const user = userEvent.setup();
    const report = {
      id: "00000000-0000-4000-8000-000000000031",
      title: "Unavailable saved report",
      scope: session.scope,
      session_id: sessionId,
      job_id: messageId,
      status: "succeeded",
      period: "day",
      window_start: 1,
      window_end: 2,
      created: 2,
      updated: 2,
      preference_revision: 1,
      error: null,
      sources: [],
    };
    api.request.mockResolvedValue(overview({ reports: [report] }));
    api.action.mockRejectedValue(new Error("Detail relay unavailable."));
    mount(<ReportsPage />);
    await user.click(
      await screen.findByRole("button", { name: /Unavailable saved report/ }),
    );
    await screen.findByText("Detail relay unavailable.");
    expect(
      screen.queryByText("No report content was recorded for this job."),
    ).toBeNull();
    expect(
      screen.getByRole("heading", { name: "Unavailable saved report" }),
    ).toBeInTheDocument();
    api.action.mockResolvedValue({
      report: { ...report, content: "Recovered saved findings." },
    });
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByText("Recovered saved findings.");
  });
  it("reports empty content only after a successful full report read explicitly returns it", async () => {
    const user = userEvent.setup();
    const report = {
      id: "00000000-0000-4000-8000-000000000032",
      title: "Empty saved report",
      scope: session.scope,
      session_id: sessionId,
      job_id: messageId,
      status: "succeeded",
      period: "day",
      window_start: 1,
      window_end: 2,
      created: 2,
      updated: 2,
      preference_revision: 1,
      error: null,
      sources: [],
    };
    api.request.mockResolvedValue(overview({ reports: [report] }));
    api.action.mockResolvedValue({ report: { ...report, content: null } });
    mount(<ReportsPage />);
    await user.click(
      await screen.findByRole("button", { name: /Empty saved report/ }),
    );
    await screen.findByText("No report content was recorded for this job.");
  });
  it("reads a saved report and records feedback on that report", async () => {
    const user = userEvent.setup();
    const reportId = "00000000-0000-4000-8000-000000000005";
    let report = {
      feedback: null as "helpful" | "unhelpful" | null,
      id: reportId,
      title: "Recorded coverage report",
      scope: session.scope,
      session_id: sessionId,
      job_id: messageId,
      status: "succeeded",
      period: "day",
      window_start: 1,
      window_end: 2,
      created: 2,
      updated: 2,
      preference_revision: 1,
      content: "## Coverage\nOnly the recorded check is available.",
      error: null,
      sources: ["check:recorded"],
    };
    api.request.mockResolvedValue(
      overview({ reports: [{ ...report, content: undefined }] }),
    );
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "feedback") {
        report = { ...report, feedback: body.payload.rating };
        return {};
      }
      return body.action === "report_read" ? { report } : {};
    });
    mount(<ReportsPage />);
    await user.click(
      await screen.findByRole("button", { name: /Recorded coverage report/ }),
    );
    await screen.findByText("Only the recorded check is available.");
    await user.click(screen.getByRole("button", { name: "Helpful" }));
    await screen.findByText("Feedback saved");
    expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
      action: "feedback",
      payload: {
        subject_type: "report",
        subject_id: reportId,
        rating: "helpful",
      },
    });
  });
  it("restores open proposals when navigation clears the linked problem", async () => {
    const id = "00000000-0000-4000-8000-000000000006";
    const previous = window.location.href;
    try {
      window.history.replaceState({}, "", "/workflow?problem=" + id);
      api.request.mockResolvedValue(overview({ problems: [{
        id, title: "Finished proposal", summary: "Reviewed", priority: "high",
        status: "done", scope: session.scope, evidence_refs: [], validation: "Check",
        source_job_id: messageId, source_report_id: null, created: 1, updated: 1,
        revision: 1, notes: "",
      }] }));
      mount(<WorkflowPage />);
      expect(await screen.findByRole("heading", { name: "Finished proposal" })).toBeVisible();
      act(() => {
        window.history.replaceState({}, "", "/workflow");
        window.dispatchEvent(new PopStateEvent("popstate"));
      });
      expect(screen.queryByText("Finished proposal")).toBeNull();
      expect(screen.getByRole("combobox", { name: "Show" })).toHaveTextContent("Open proposals");
    } finally {
      window.history.replaceState({}, "", previous);
    }
  });

  it("saves an explicit problem review with its current revision", async () => {
    const user = userEvent.setup();
    const problemId = "00000000-0000-4000-8000-000000000006";
    let problem = {
      id: problemId,
      title: "Review repeated errors",
      summary: "Two recorded incidents share an error.",
      priority: "high",
      status: "proposed",
      scope: session.scope,
      evidence_refs: ["incident:recorded"],
      validation: "Check whether the next observation repeats the error.",
      source_job_id: messageId,
      source_report_id: null,
      created: 1,
      updated: 1,
      revision: 1,
      notes: "",
    };
    api.request.mockImplementation(async () =>
      overview({ problems: [problem] }),
    );
    api.action.mockImplementation(async (_path, body) => {
      if (body.action === "problem_update") {
        problem = { ...problem, ...body.payload, revision: 2 };
        return { problem };
      }
      return {};
    });
    mount(<WorkflowPage />);
    expect(
      within(await screen.findByRole("article")).getByRole("heading", {
        name: "Review repeated errors",
      }),
    ).toBeVisible();
    await choose(
      screen.getByRole("combobox", { name: "Review status" }),
      "Accepted",
      user,
    );
    await user.type(
      screen.getByRole("textbox", { name: "Your review notes" }),
      "Investigate next",
    );
    await user.click(screen.getByRole("button", { name: "Save review" }));
    await screen.findByText("Review saved");
    expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
      action: "problem_update",
      payload: {
        problem_id: problemId,
        revision: 1,
        status: "accepted",
        notes: "Investigate next",
      },
    });
  });
  it("rejects an invalid custom report window before creating a job", async () => {
    const user = userEvent.setup();
    mount(<ReportsPage />);
    await screen.findByRole("heading", { name: "Reports" });
    await choose(await screen.findByLabelText("Reporting period"), "Custom window", user);
    await user.click(screen.getByRole("button", { name: "Generate report" }));
    await screen.findByText(/Choose a start and end time/);
    expect(api.action).not.toHaveBeenCalledWith(
      "/api/studio/actions",
      expect.objectContaining({ action: "report_create" }),
    );
  });
  it("sends the custom report window chosen from the calendar", async () => {
    const user = userEvent.setup();
    mount(<ReportsPage />);
    await choose(await screen.findByLabelText("Reporting period"), "Custom window", user);
    const year = new Date().getFullYear();
    const month = new Date().getMonth();
    for (const [label, day] of [["Start time", 10], ["End time", 12]] as const) {
      await user.click(screen.getByLabelText(label));
      const date = new Date(year, month, day).toLocaleDateString();
      await user.click(
        document.querySelector<HTMLElement>(`[data-day="${date}"]`)!,
      );
      await waitFor(() => expect(screen.queryByRole("grid")).toBeNull());
    }
    fireEvent.change(screen.getByLabelText("End time, time of day"), {
      target: { value: "14:30" },
    });
    await user.click(screen.getByRole("button", { name: "Generate report" }));
    await waitFor(() =>
      expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
        action: "report_create",
        payload: expect.objectContaining({
          period: "custom",
          window_start: new Date(year, month, 10).getTime() / 1000,
          window_end: new Date(year, month, 12, 14, 30).getTime() / 1000,
        }),
      }),
    );
  });
});

it("preserves a draft when overview order changes and reads only the changed conversation", async () => {
  const { client } = mount(<StudioPage />);
  const input = await screen.findByRole("textbox", { name: "Message" });
  await userEvent.type(input, "Draft for this service");
  const other = { ...session, id: messageId, updated: 2, title: "Other session" };
  await act(async () => {
    client.setQueryData(studioKeys.overview, overview({ sessions: [other, session] }));
  });
  await screen.findByText("Other session");
  expect(input).toHaveValue("Draft for this service");
  expect(api.action).toHaveBeenCalledTimes(1);
  await act(async () => {
    client.setQueryData(studioKeys.overview, overview({ sessions: [other, { ...session, updated: 3 }] }));
  });
  await waitFor(() => expect(api.action).toHaveBeenCalledTimes(2));
  expect(api.action.mock.calls[1][1].payload.session_id).toBe(sessionId);
});

describe("workflow board", () => {
  const incident = {
    ref: "OW-0007", target: "web", title: "Checkout failed", kind: "application error",
    status: "open", severity: "critical", opened: 1, updated: 2, evidence: { message: "Timeout" },
  };
  afterEach(() => {
    Object.assign(api.snapshot, {
      automation: undefined, services: [], incidents: [], repairs: [], investigations: [],
      auto_reviews: undefined, review_worker: undefined, review_repositories: [], pr_reviews: [],
      review_failed_deliveries: undefined,
      monitor: { status: "running", last_cycle: 1 },
    });
  });

  it("starts an investigation from the next task only when asked", async () => {
    api.snapshot.incidents = [incident];
    api.action.mockResolvedValue({
      session: { id: sessionId }, job: { id: messageId, status: "queued", updated: 3 },
    });
    const user = userEvent.setup();
    mount(<WorkflowPage />);
    const start = await screen.findByRole("button", { name: "Investigate OW-0007" });
    expect(screen.getByRole("link", { name: "Open incident: OW-0007" }))
      .toHaveAttribute("href", "/incidents?ref=OW-0007");
    expect(api.action).not.toHaveBeenCalled();
    await user.click(start);
    expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
      action: "incident_investigate", payload: { incident_ref: "OW-0007" },
    });
  });

  it("filters to a stage, explains it, and returns to the full list", async () => {
    api.snapshot.automation = {
      notifications: "important", telegram_enabled: true, warning_after_seconds: 600,
    };
    api.snapshot.incidents = [incident];
    const user = userEvent.setup();
    mount(<WorkflowPage />);
    const detect = await screen.findByRole("button", { name: /Detect: 1 waiting. Needs you/ });
    await user.click(detect);
    expect(detect).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("heading", { name: "Detect" })).toBeVisible();
    expect(screen.getByText(/Telegram skips warnings that clear in under 10 minutes/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Review: 0 waiting. Clear/ }));
    expect(screen.getByText("Nothing waiting in Review")).toBeVisible();
    expect(screen.queryByText("Checkout failed")).toBeNull();
    await user.click(screen.getByRole("button", { name: /Review: 0 waiting. Clear/ }));
    expect(screen.getByRole("heading", { name: "Next up" })).toBeVisible();
    expect(screen.getByText("Checkout failed")).toBeVisible();
  });

  it("links PR decisions to Agent reviews and keeps the repair stage independent", async () => {
    api.snapshot.review_repositories = [{ id: "gh-123", github: "example/other" }];
    api.snapshot.pr_reviews = [{
      id: "PR-1234",
      number: 4,
      repository: "gh-123",
      pr_url: "https://github.com/example/other/pull/4",
      status: "changes_requested",
      updated: 4,
    }];
    const user = userEvent.setup();
    mount(<WorkflowPage />);
    await user.click(await screen.findByRole("button", { name: /Review: 1 waiting. Needs you/ }));
    const board = within(screen.getByRole("region", { name: "Your work" }));
    expect(board.getByRole("link", { name: "Agent reviews" })).toHaveAttribute("href", "/reviews");
    expect(board.getByRole("link", { name: "Read findings: example/other #4" }))
      .toHaveAttribute("href", "/reviews");
    await user.click(board.getByRole("button", { name: /Fix: 0 waiting. Clear/ }));
    expect(board.getByRole("link", { name: "Agent work" })).toHaveAttribute("href", "/agents");
    expect(board.queryByText("example/other #4")).toBeNull();
  });

  it("accounts for delivery failures omitted from the review history", async () => {
    api.snapshot.review_failed_deliveries = 3;
    mount(<WorkflowPage />);
    const reviews = await screen.findByRole("button", { name: /Review: 3 waiting. Needs you/ });
    await userEvent.click(reviews);
    expect(screen.getByText(/3 total · 3 outside the available history/)).toBeVisible();
    expect(screen.queryByText("Nothing waiting in Review")).toBeNull();
  });

  it("never reports a clear Review stage after a failed account scan", async () => {
    api.snapshot.review_worker = { status: "running" };
    api.snapshot.auto_reviews = {
      enabled: true,
      account: "example",
      interval_seconds: 120,
      max_per_day: 4,
      last_scan: { checked: 0, failed: 7, queued: 0, limit_reached: false, finished_at: 3 },
    };
    const user = userEvent.setup();
    mount(<WorkflowPage />);
    const reviews = await screen.findByRole("button", { name: /Review: 0 waiting. Unverified/ });
    expect(screen.getByRole("link", { name: "Check Agent reviews" })).toHaveAttribute("href", "/reviews");
    await user.click(reviews);
    expect(screen.getByText(/account scan failed for @example/)).toBeVisible();
    expect(screen.queryByText("Nothing waiting in Review")).toBeNull();
  });

  it("does not report a clear state or start agents while the monitor is stale", async () => {
    api.snapshot.monitor = { status: "stale", last_cycle: 1 };
    const view = mount(<WorkflowPage />);
    expect(await screen.findByText(/The monitor is not confirmed online/)).toBeVisible();
    expect(screen.getByRole("button", { name: /Detect: 0 waiting. Unverified/ })).toBeVisible();
    view.unmount();
    api.snapshot.incidents = [incident];
    mount(<WorkflowPage />);
    expect(await screen.findByText("Checkout failed")).toBeVisible();
    expect(screen.queryByRole("button", { name: /Investigate OW-/ })).toBeNull();
  });
});

it("loads saved history with a stale worker and retries only on request", async () => {
  const user = userEvent.setup();
  api.request.mockResolvedValue(overview({
    worker: { status: "stale", queued: 2, last_cycle: 1, active_job_id: null },
  }));
  api.action.mockImplementation(async (_, body) => body.action === "session_read"
    ? {
        session, context, messages: [], has_more: false,
        jobs: [{ id: messageId, status: "interrupted", updated: 1, error: "Lost heartbeat" }],
      }
    : { session: { ...session, updated: 2 }, job: { id: "retry", status: "queued" } });
  mount(<StudioPage />);
  await screen.findByText("Lost heartbeat");
  await user.click(screen.getByRole("button", { name: /Worker heartbeat stale/ }));
  expect(screen.getByText(/Last heartbeat/)).toBeVisible();
  expect(api.action).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: "Retry job" }));
  expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
    action: "job_retry", payload: { job_id: messageId },
  });
  expect(await screen.findByText(/Waiting for a fresh Studio heartbeat/)).toBeVisible();
  expect(screen.queryByText(/Working with recorded context/)).toBeNull();
});

it("never offers to cancel a completed retry while the old conversation refreshes", async () => {
  api.action.mockImplementation(async (_, body) => body.action === "session_read"
    ? {
        session, context, messages: [], has_more: false,
        jobs: [{ id: messageId, status: "interrupted", updated: 1, error: "Lost heartbeat" }],
      }
    : {
        session: { ...session, updated: 3 },
        job: { id: "retry", session_id: sessionId, status: "succeeded" },
      });
  mount(<StudioPage />);
  await userEvent.click(await screen.findByRole("button", { name: "Retry job" }));
  await screen.findByRole("button", { name: "Retry saved" });
  expect(screen.queryByRole("button", { name: "Cancel job" })).toBeNull();
  expect(screen.getByRole("button", { name: "Send message" })).toBeVisible();
});

it.each(["report", "improvement"])("opens the saved %s output from its assistant reply", async kind => {
  api.action.mockResolvedValue({
    session: { ...session, role: kind }, context, has_more: false,
    messages: [{ id: messageId, role: "assistant", status: "complete", created: 1, content: "Review findings" }],
    jobs: [{ id: "job", message_id: messageId, kind, status: "succeeded",
      report_id: kind === "report" ? "result" : null, problem_ids: ["proposal"] }],
  });
  mount(<StudioPage />);
  expect(await screen.findByRole("link", { name: /Open saved report|Review proposals/ }))
    .toHaveAttribute("href", kind === "report" ? "/reports?report=result" : "/workflow?problem=proposal#problems");
});

it("fetches the report text if another tab's retry already finished", async () => {
  const failed = {
    id: sessionId, title: "Prior report", session_id: sessionId, job_id: messageId,
    scope: session.scope, updated: 1, created: 1, status: "failed", error: "Failed previously",
    window_start: 1, window_end: 2, period: "day", sources: [],
  };
  const saved = { ...failed, id: messageId, status: "succeeded", title: "Saved result", error: null, updated: 3 };
  window.history.replaceState({}, "", `/reports?report=${sessionId}`);
  api.request.mockResolvedValue(overview({ reports: [failed] }));
  api.action.mockImplementation(async (_, body) => {
    if (body.action === "job_retry") return { report: saved };
    return {
      report: body.payload.report_id === messageId
        ? { ...saved, content: "The completed retry has text." }
        : failed,
    };
  });
  mount(<ReportsPage />);
  await userEvent.click(await screen.findByRole("button", { name: "Retry job" }));
  expect(await screen.findByText("The completed retry has text.")).toBeVisible();
  expect(api.action.mock.calls.filter(([, body]) => body.action === "job_retry")).toHaveLength(1);
});

it("opens a fresh report after retrying a failed report by job ID", async () => {
  const report = {
    id: sessionId, title: "Prior report", session_id: sessionId, job_id: messageId,
    scope: session.scope, updated: 1, created: 1, status: "failed", error: "Failed previously",
  };
  const next = { ...report, id: messageId, status: "queued", title: "New report", error: null };
  window.history.replaceState({}, "", `/reports?report=${sessionId}`);
  api.request.mockResolvedValue(overview({ reports: [report] }));
  api.action.mockImplementation(async (_, body) => ({
    report: body.action === "job_retry" || body.payload.report_id === messageId ? next : report,
  }));
  mount(<ReportsPage />);
  await userEvent.click(await screen.findByRole("button", { name: "Retry job" }));
  await screen.findByRole("heading", { name: "New report" });
  expect(window.location.search).toBe(`?report=${messageId}`);
  expect(api.action).toHaveBeenCalledWith("/api/studio/actions", {
    action: "job_retry", payload: { job_id: messageId },
  });
});

it("keeps the user's selection when a session creation finishes late", async () => {
  const user = userEvent.setup();
  const other = { ...session, id: messageId, title: "Pinned service" };
  const created = { ...session, id: "new", title: "Newly saved", updated: 4 };
  let finish!: (value: unknown) => void;
  const waiting = new Promise(resolve => { finish = resolve; });
  api.request.mockResolvedValue(overview({ sessions: [session, other] }));
  api.action.mockImplementation(async (_, body) => body.action === "session_create"
    ? waiting
    : { session: body.payload.session_id === messageId ? other : session, context, messages: [], jobs: [] });
  mount(<StudioPage />);
  await screen.findByRole("textbox", { name: "Message" });
  await user.click(screen.getByRole("button", { name: "New session" }));
  await user.click(screen.getByRole("button", { name: "Create session" }));
  await user.click(screen.getByRole("button", { name: /Pinned service/ }));
  await screen.findByRole("heading", { name: "Pinned service" });
  await act(async () => finish({ session: created }));
  await screen.findByRole("button", { name: /Newly saved/ });
  expect(window.location.search).toBe(`?session=${messageId}`);
  expect(screen.getByRole("heading", { name: "Pinned service" })).toBeVisible();
});

it("keeps an idle conversation open without issuing periodic relay reads", async () => {
  vi.useFakeTimers();
  try {
    mount(<StudioPage />);
    for (let i = 0; i < 8; i++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    }
    expect(api.request.mock.calls.length).toBeGreaterThan(1);
    expect(api.action).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});
