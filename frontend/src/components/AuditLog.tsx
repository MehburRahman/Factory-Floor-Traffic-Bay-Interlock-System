// The immutable audit log: filtered SERVER-side (type / direction / mode), new lines arrive live
// over SSE (only if they match the filters), older pages load with the server's cursor.
import { type ChangeEvent, useState } from "react";
import type { Direction, HistoryFilters, Mode } from "../api/types";
import { DIRECTIONS, MODES } from "../api/types";
import { useHistory } from "../hooks/queries";
import { describeError } from "../hooks/useAction";
import { fmtTime, summarizeDetails } from "../lib/logic";
import { Button, Card, inputClass } from "./ui";

export const EVENT_TYPES = [
  "VEHICLE_ARRIVED", "VEHICLE_CLEARED", "TELEMETRY_STALE", "RED_LIGHT_VIOLATION", "CLEAR_UNKNOWN_VEHICLE",
  "TRANSITION_STARTED", "COMMAND_SENT", "STAGE_CONFIRMED", "WATCHDOG_FIRED",
  "CONTROLLER_NACK", "CONTROLLER_TIMEOUT", "CONTROLLER_OFFLINE", "STALE_ACK", "STALE_NACK",
  "MODE_CHANGED", "RECOVERY_STARTED", "RECOVERY_COMPLETED", "RESET_REQUESTED", "INVARIANT_VIOLATION",
  "MANUAL_ACCEPTED", "MANUAL_EXTENDED", "MANUAL_SUPERSEDED", "MANUAL_RELEASED", "MANUAL_EXPIRED",
  "MANUAL_CANCELLED", "MANUAL_CANCELLED_BY_EMERGENCY", "COMMAND_REJECTED",
  "EMERGENCY_PREEMPT", "EMERGENCY_QUEUED", "EMERGENCY_REROUTED", "EMERGENCY_RETARGET", "EMERGENCY_NEXT",
  "EMERGENCY_CLEARED", "EMERGENCY_TIMEOUT", "EMERGENCY_BLOCKED_SAFE_MODE", "JUNCTION_CREATED",
];

const ALARM = /VIOLATION|OFFLINE|TIMEOUT|NACK|REJECTED|BLOCKED|WATCHDOG/;
const EMERGENCY = /^EMERGENCY_/;

export function AuditLog({ junctionId }: { junctionId: string }) {
  const [filters, setFilters] = useState<HistoryFilters>({});
  const h = useHistory(junctionId, filters);
  const rows = h.data?.pages.flatMap((p) => p.items) ?? [];
  const set = (k: keyof HistoryFilters) => (e: ChangeEvent<HTMLSelectElement>) =>
    setFilters((f) => ({ ...f, [k]: e.target.value || undefined }));

  return (
    <Card title="Audit log (immutable)" right={<span className="text-xs text-slate-400">newest first · live</span>}>
      <div className="mb-2 flex flex-wrap gap-2 text-xs">
        <select className={inputClass} value={filters.event_type ?? ""} onChange={set("event_type")} aria-label="event type">
          <option value="">All event types</option>
          {EVENT_TYPES.map((t) => <option key={t}>{t}</option>)}
        </select>
        <select className={inputClass} value={filters.direction ?? ""} onChange={set("direction")} aria-label="direction">
          <option value="">All directions</option>
          {DIRECTIONS.map((d: Direction) => <option key={d}>{d}</option>)}
        </select>
        <select className={inputClass} value={filters.mode ?? ""} onChange={set("mode")} aria-label="mode">
          <option value="">All modes</option>
          {MODES.map((m: Mode) => <option key={m}>{m}</option>)}
        </select>
      </div>
      {h.isPending && <p className="text-xs text-slate-500">Loading history…</p>}
      {h.isError && <p className="text-xs text-red-600">Could not load history: {describeError(h.error)}</p>}
      <div className="max-h-[28rem] overflow-auto">
        <table className="w-full text-left text-xs">
          <thead className="sticky top-0 bg-white text-slate-500">
            <tr><th className="py-1 pr-2">time</th><th className="pr-2">event</th><th className="pr-2">dir</th>
                <th className="pr-2">mode</th><th className="pr-2">actor</th><th>details</th></tr>
          </thead>
          <tbody className="font-mono">
            {rows.map((r) => (
              <tr key={r.id} className={`border-t border-slate-100 align-top ${ALARM.test(r.event_type)
                ? "bg-amber-50" : EMERGENCY.test(r.event_type) ? "bg-red-50" : ""}`}>
                <td className="whitespace-nowrap py-0.5 pr-2 text-slate-500">
                  {fmtTime(r.ts)}
                </td>
                <td className="pr-2 font-semibold">{r.event_type}</td>
                <td className="pr-2">{r.direction ?? ""}</td>
                <td className="pr-2">{r.mode}</td>
                <td className="pr-2">{r.actor}</td>
                <td className="break-all text-slate-600">{summarizeDetails(r.details)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {!h.isPending && rows.length === 0 && <p className="py-2 text-xs text-slate-500">No entries match these filters.</p>}
      </div>
      {h.hasNextPage && (
        <Button className="mt-2" disabled={h.isFetchingNextPage} onClick={() => void h.fetchNextPage()}>
          {h.isFetchingNextPage ? "Loading…" : "Load older"}
        </Button>
      )}
    </Card>
  );
}
