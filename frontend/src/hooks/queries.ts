// Server state lives in TanStack Query's cache, filled by fetches AND by the SSE stream.
// There is deliberately NO optimistic update anywhere: a lamp only changes when the server says so
// (that is the whole point of desired vs actual).
import { type InfiniteData, type QueryClient, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { HistoryFilters, HistoryPage, JunctionState, JunctionSummary, ReceivedState } from "../api/types";
import { received } from "../api/client";
import type { Connection } from "./useJunctionStream";

export const keys = {
  junctions: ["junctions"] as const,
  junction: (id: string) => ["junction", id] as const,
  history: (id: string, f: HistoryFilters) => ["history", id, f] as const,
  historyAll: (id: string) => ["history", id] as const,
};

/** Store a state unless the cache already has a NEWER one (a slow fetch must not overwrite a
 *  fresher SSE update). Also refreshes that junction's row in the summary list. */
export function applyState(qc: QueryClient, state: JunctionState | ReceivedState, force = false): void {
  const fresh = "received_at_ms" in state ? state : received(state);
  qc.setQueryData<ReceivedState>(keys.junction(state.junction_id), (prev) =>
    !force && prev && prev.version > fresh.version ? prev : fresh);
  qc.setQueryData<JunctionSummary[]>(keys.junctions, (list) =>
    list?.map((j) => (j.junction_id === state.junction_id ? { ...j, ...pickSummary(state) } : j)));
}

function pickSummary(s: JunctionState): Partial<JunctionSummary> {
  const { mode, desired_stage, desired_group, actual_stage, actual_group, controller_status, degraded_reason,
          queue_sizes, version } = s;
  return { mode, desired_stage, desired_group, actual_stage, actual_group, controller_status, degraded_reason,
           queue_sizes, version };
}

export function useJunctions() {
  return useQuery({ queryKey: keys.junctions, queryFn: api.junctions, refetchInterval: 5000 });
}

/** One junction. Live via SSE; if the stream is down, fall back to polling every 2s (plan 15.2). */
export function useJunction(id: string | undefined, conn: Connection) {
  const qc = useQueryClient();
  return useQuery({
    queryKey: keys.junction(id ?? ""),
    enabled: !!id,
    queryFn: async () => {
      const fresh = await api.junction(id!);
      const prev = qc.getQueryData<ReceivedState>(keys.junction(id!));
      return prev && prev.version > fresh.version ? prev : fresh;
    },
    refetchInterval: conn === "offline" ? 2000 : false,
    retry: 1,
  });
}

export function useHistory(id: string | undefined, filters: HistoryFilters) {
  return useInfiniteQuery<HistoryPage, Error, InfiniteData<HistoryPage>, readonly unknown[], number | null>({
    queryKey: keys.history(id ?? "", filters),
    enabled: !!id,
    queryFn: ({ pageParam }) => api.history(id!, filters, pageParam),
    initialPageParam: null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
}
