// Live updates over Server-Sent Events (GET /api/junctions/{id}/stream).
//   event: state -> replace the junction in the cache (the server never sends an older version)
//   event: audit -> prepend to every cached history view of this junction whose filters match
// EventSource reconnects by itself; after a gap we refetch history so no audit line is missed.
import { type InfiniteData, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { AuditEntry, HistoryFilters, HistoryPage, JunctionState } from "../api/types";
import { prependAudit } from "../lib/logic";
import { applyState, keys } from "./queries";

export type Connection = "connecting" | "live" | "offline";

export function useJunctionStream(id: string | undefined): Connection {
  const qc = useQueryClient();
  const [conn, setConn] = useState<Connection>("connecting");

  useEffect(() => {
    if (!id) return;
    setConn("connecting");
    const es = new EventSource(api.streamUrl(id));
    let hadGap = false;
    let snapshotNext = false; // the first "state" after each (re)connect is the server's snapshot

    es.onopen = () => {
      setConn("live");
      snapshotNext = true;
      if (hadGap) void qc.invalidateQueries({ queryKey: keys.historyAll(id) }); // fill what we missed
      hadGap = false;
    };
    es.onerror = () => {
      setConn("offline"); // EventSource keeps retrying (server sent "retry: 2000")
      hadGap = true;
    };
    es.addEventListener("state", (e) => {
      // Only the connect snapshot is forced (it is the truth even if the DB was reset and versions
      // restarted). Later events go through the version guard: a command's HTTP response (v10) can
      // arrive before the SSE event for v9, and v9 must not briefly overwrite it.
      applyState(qc, JSON.parse((e as MessageEvent<string>).data) as JunctionState, snapshotNext);
      snapshotNext = false;
    });
    es.addEventListener("audit", (e) => {
      const entry = JSON.parse((e as MessageEvent<string>).data) as AuditEntry;
      for (const q of qc.getQueryCache().findAll({ queryKey: keys.historyAll(id) })) {
        const filters = (q.queryKey[2] ?? {}) as HistoryFilters;
        qc.setQueryData<InfiniteData<HistoryPage>>(q.queryKey, (data) =>
          data && { ...data, pages: prependAudit(data.pages, entry, filters) });
      }
    });
    return () => es.close();
  }, [id, qc]);

  return conn;
}
