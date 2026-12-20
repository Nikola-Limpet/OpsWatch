import {
  type InfiniteData,
  skipToken,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { action, request } from "../../api";
import type {
  Report,
  SessionPage,
  StudioOverview,
  StudioSession,
  StudioJob,
} from "./model";
import { isActive } from "./model";
export const studioKeys = {
  overview: ["studio", "overview"] as const,
  session: (id: string | null) => ["studio", "session", id] as const,
  report: (id: string | null) => ["studio", "report", id] as const,
  collection: (collection: string) =>
    ["studio", "collection", collection] as const,
};
interface CollectionItem {
  id: string;
  updated: number;
  feedback?: "helpful" | "unhelpful" | null;
}
interface CollectionState<T> {
  items: T[];
  cursor: string | null;
  hasMore: boolean;
  loadedOlder: boolean;
}
function mergeRecords<T extends CollectionItem>(
  previous: T[],
  incoming: T[],
): T[] {
  const records = new Map(previous.map((item) => [item.id, item]));
  for (const item of incoming) {
    if ((records.get(item.id)?.updated ?? -1) <= item.updated)
      records.set(item.id, item);
  }
  return [...records.values()].sort(
    (a, b) => b.updated - a.updated || b.id.localeCompare(a.id),
  );
}
export function useStudioCollection<T extends CollectionItem>(
  collection: "sessions" | "reports" | "problems",
  initial: T[] | undefined,
  initialHasMore = false,
) {
  const client = useQueryClient();
  const state = useQuery<CollectionState<T>>({
    queryKey: studioKeys.collection(collection),
    queryFn: skipToken,
    enabled: false,
    initialData: {
      items: initial ?? [],
      cursor: initial?.at(-1)?.id ?? null,
      hasMore: initialHasMore,
      loadedOlder: false,
    },
  });
  const current = state.data ?? {
    items: initial ?? [],
    cursor: initial?.at(-1)?.id ?? null,
    hasMore: initialHasMore,
    loadedOlder: false,
  };
  useEffect(() => {
    if (!initial) return;
    client.setQueryData<CollectionState<T>>(
      studioKeys.collection(collection),
      (previous) => {
        const items = mergeRecords(previous?.items ?? [], initial);
        return {
          items,
          cursor: previous?.loadedOlder
            ? previous.cursor
            : (items.at(-1)?.id ?? null),
          hasMore: previous?.loadedOlder ? previous.hasMore : initialHasMore,
          loadedOlder: previous?.loadedOlder ?? false,
        };
      },
    );
  }, [client, collection, initial, initialHasMore]);
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  const load = useMutation({
    retry: false,
    mutationFn: (signal: AbortSignal) =>
      studioAction<{
        items: T[];
        has_more: boolean;
        next_before: string | null;
      }>(
        "collection_read",
        {
          collection,
          limit: 20,
          ...(current.cursor ? { before: current.cursor } : {}),
        },
        signal,
      ),
    onSuccess: (page) =>
      client.setQueryData<CollectionState<T>>(
        studioKeys.collection(collection),
        (previous) => ({
          items: mergeRecords(previous?.items ?? [], page.items),
          cursor: page.next_before,
          hasMore: page.has_more,
          loadedOlder: true,
        }),
      ),
  });
  return {
    items: current.items,
    hasMore: current.loadedOlder ? current.hasMore : initialHasMore,
    loadOlder: () => {
      if (load.isPending) return;
      controller.current = new AbortController();
      load.mutate(controller.current.signal);
    },
    isLoading: load.isPending,
    error: load.error,
  };
}
export function studioAction<T>(
  name: string,
  payload: Record<string, unknown> = {},
  signal?: AbortSignal,
): Promise<T> {
  if (signal)
    return action<T>("/api/studio/actions", { action: name, payload }, signal);
  return action<T>("/api/studio/actions", { action: name, payload });
}
export function useReloadStudio() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: () => request<StudioOverview>("/api/studio"),
    onSuccess: (data) => client.setQueryData(studioKeys.overview, data),
  });
}
export function useStudio() {
  return useQuery({
    queryKey: studioKeys.overview,
    queryFn: () => request<StudioOverview>("/api/studio"),
    retry: false,
    refetchInterval: 5000,
  });
}
export function useStudioAction<T = unknown>() {
  const client = useQueryClient();
  return useMutation({
    retry: false,
    mutationFn: ({
      name,
      payload,
    }: {
      name: string;
      payload: Record<string, unknown>;
    }) => studioAction<T>(name, payload),
    onSuccess: (result, input) => {
      if (
        input.name === "feedback" &&
        ["report", "problem"].includes(String(input.payload.subject_type))
      ) {
        const collection =
          input.payload.subject_type === "report" ? "reports" : "problems";
        client.setQueryData<CollectionState<CollectionItem>>(
          studioKeys.collection(collection),
          (previous) =>
            previous
              ? {
                  ...previous,
                  items: previous.items.map((item) =>
                    item.id === input.payload.subject_id
                      ? {
                          ...item,
                          feedback: input.payload.rating as
                            "helpful" | "unhelpful",
                        }
                      : item,
                  ),
                }
              : previous,
        );
      }
      if (result && typeof result === "object") {
        const report = (result as { report?: Report }).report;
        if (
          report?.id &&
          // A duplicate retry can return the summary of an already completed
          // report. The full text still needs a report_read in that case.
          (report.status !== "succeeded" || report.content) &&
          (input.name === "report_create" || input.name === "job_retry")
        ) {
          client.setQueryData<{ report: Report }>(
            studioKeys.report(report.id),
            (old) =>
              old && old.report.updated >= report.updated ? old : { report },
          );
        }
        for (const collection of ["sessions", "reports", "problems"] as const) {
          const item = (result as Record<string, unknown>)[
            collection.slice(0, -1)
          ];
          if (
            item &&
            typeof item === "object" &&
            "id" in item &&
            "updated" in item
          )
            client.setQueryData<CollectionState<CollectionItem>>(
              studioKeys.collection(collection),
              (previous) =>
                previous
                  ? {
                      ...previous,
                      items: mergeRecords(previous.items, [
                        item as CollectionItem,
                      ]),
                    }
                  : previous,
            );
        }
      }
      // Saving work must not wait for another relay round trip. Only the
      // affected detail needs refreshing. Other reads can stay in flight.
      void client.invalidateQueries({ queryKey: studioKeys.overview });
      const job = (result as { job?: StudioJob } | undefined)?.job;
      const sessionId = input.payload.session_id ?? job?.session_id;
      if (typeof sessionId === "string") {
        void client.invalidateQueries({
          queryKey: studioKeys.session(sessionId),
        });
      }
      if (input.name === "job_cancel" && job?.report_id) {
        void client.invalidateQueries({
          queryKey: studioKeys.report(job.report_id),
        });
      }
      if (input.name === "feedback") {
        if (input.payload.subject_type === "report") {
          void client.invalidateQueries({
            queryKey: studioKeys.report(String(input.payload.subject_id)),
          });
        } else if (input.payload.subject_type === "message") {
          client.setQueriesData<InfiniteData<SessionPage>>(
            { queryKey: ["studio", "session"] },
            (old) =>
              old && {
                ...old,
                pages: old.pages.map((page) => ({
                  ...page,
                  messages: page.messages.map((message) =>
                    message.id === input.payload.subject_id
                      ? {
                          ...message,
                          feedback: input.payload.rating as
                            "helpful" | "unhelpful",
                        }
                      : message,
                  ),
                })),
              },
          );
        }
      }
    },
  });
}

const readOptions = {
  retry: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  staleTime: 15_000,
};

// A summary can change while an older relay response is still in flight.
// Wait for that response, then request each missing revision at most once.
function useDetailRefresh(
  kind: "session" | "report",
  id: string,
  visible: boolean,
  revision: string | undefined,
  query: {
    isFetching: boolean;
    isError: boolean;
    refetch: () => Promise<unknown>;
  },
) {
  const client = useQueryClient();
  const attempted = useRef<string | undefined>(undefined);
  const { isFetching, isError, refetch } = query;
  useEffect(() => {
    if (!visible) {
      attempted.current = undefined;
      void client.cancelQueries({ queryKey: studioKeys[kind](id) });
    } else if (!revision) {
      attempted.current = undefined;
    } else if (!isFetching && !isError && attempted.current !== revision) {
      attempted.current = revision;
      void refetch();
    }
  }, [client, id, kind, visible, revision, isFetching, isError, refetch]);
}

export function useSession(
  id: string,
  visible: boolean,
  summary?: StudioSession,
  running = false,
) {
  const client = useQueryClient();
  const query = useInfiniteQuery({
    ...readOptions,
    enabled: visible,
    queryKey: studioKeys.session(id),
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => {
      // Infinite queries normally replay every page on refresh. Reuse
      // history only when the preceding cursor still matches exactly.
      if (pageParam) {
        const cache = client.getQueryData<InfiniteData<SessionPage>>(
          studioKeys.session(id),
        );
        const page = cache?.pages[cache.pageParams.indexOf(pageParam)];
        if (page) return page;
      }
      return studioAction<SessionPage>(
        "session_read",
        {
          session_id: id,
          limit: 20,
          ...(pageParam ? { before: pageParam } : {}),
        },
        signal,
      );
    },
    getNextPageParam: (last) =>
      last.has_more && last.next_before ? last.next_before : undefined,
    refetchInterval: (q) =>
      !summary && !q.state.error && q.state.data?.pages[0].session.active_job_id
        ? 20_000
        : false,
  });
  const latest = query.data?.pages[0];
  const updated = latest?.session.updated;
  const claimed =
    running &&
    latest?.jobs.some(
      (job) => job.id === summary?.active_job_id && job.status === "queued",
    );
  const changed = updated !== undefined && summary && summary.updated > updated;
  useDetailRefresh(
    "session",
    id,
    visible,
    changed || claimed ? `${summary?.updated}:${running}` : undefined,
    query,
  );
  return query;
}
export function useReport(
  id: string,
  summaryUpdated: number | undefined,
  visible: boolean,
) {
  const query = useQuery({
    queryKey: studioKeys.report(id),
    ...readOptions,
    enabled: visible,
    queryFn: ({ signal }) =>
      studioAction<{ report: Report }>(
        "report_read",
        { report_id: id },
        signal,
      ),
    refetchInterval: (query) =>
      summaryUpdated === undefined &&
      !query.state.error &&
      query.state.data &&
      isActive(query.state.data.report.status)
        ? 20_000
        : false,
  });
  const detailUpdated = query.data?.report.updated;
  useDetailRefresh(
    "report",
    id,
    visible,
    summaryUpdated !== undefined &&
      detailUpdated !== undefined &&
      summaryUpdated > detailUpdated
      ? String(summaryUpdated)
      : undefined,
    query,
  );
  return query;
}
