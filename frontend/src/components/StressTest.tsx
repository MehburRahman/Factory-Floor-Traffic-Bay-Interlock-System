// Plan 15.3: fire a burst of conflicting requests AT THE SAME TIME and show every answer.
// The backend's per-junction mailbox serialises them, so: one order, one transition at most,
// and the duplicate pair yields exactly one "accepted" + one "duplicate".
import { useState } from "react";
import { api, rawRequest } from "../api/client";
import { vehicleEvent } from "../api/events";
import type { ReceivedState } from "../api/types";
import { configDirections, shortId } from "../lib/logic";
import { Button, Card } from "./ui";

interface Row { label: string; status: number | "error"; outcome: string }

function outcome(body: unknown): string {
  const b = body as { status?: string; error?: { code?: string } } | null;
  return b?.error?.code ?? b?.status ?? "";
}

export function StressTest({ state }: { state: ReceivedState }) {
  const [rows, setRows] = useState<Row[] | null>(null);
  const [transitions, setTransitions] = useState<number | null>(null);
  const [running, setRunning] = useState(false);

  async function run() {
    setRunning(true);
    setTransitions(null);
    const jid = state.junction_id;
    const d = configDirections(state.config);
    const at = (i: number) => d[i % d.length]!;
    const marker = await api.history(jid, { event_type: "TRANSITION_STARTED" }, null, 1).catch(() => null);
    const before = marker?.items[0]?.id ?? 0; // 0 = no transition yet (only meaningful if marker loaded)
    const dup = vehicleEvent(jid, "VEHICLE_ARRIVED", at(3), shortId("FL"), "FORKLIFT");
    const ev = (i: number, type: "TRUCK" | "EMERGENCY" | "FORKLIFT") =>
      vehicleEvent(jid, "VEHICLE_ARRIVED", at(i), shortId(type === "EMERGENCY" ? "AMB" : type.slice(0, 2)), type);
    const requests: [string, Promise<{ status: number; body: unknown }>][] = [
      [`TRUCK arrives ${at(2)}`, rawRequest("POST", "/api/telemetry/events", ev(2, "TRUCK"))],
      [`EMERGENCY arrives ${at(0)}`, rawRequest("POST", "/api/telemetry/events", ev(0, "EMERGENCY"))],
      [`Manual green ${at(3)} (op "stress")`, rawRequest("POST", `/api/junctions/${encodeURIComponent(jid)}/commands`,
        { command: "MANUAL_GREEN_REQUEST", direction: at(3), operator_id: "stress" })],
      [`FORKLIFT arrives ${at(1)}`, rawRequest("POST", "/api/telemetry/events", ev(1, "FORKLIFT"))],
      ["Same event #1", rawRequest("POST", "/api/telemetry/events", dup)],
      ["Same event #2 (duplicate)", rawRequest("POST", "/api/telemetry/events", dup)],
    ];
    const settled = await Promise.allSettled(requests.map(([, p]) => p));
    setRows(settled.map((s, i) => ({
      label: requests[i]![0],
      status: s.status === "fulfilled" ? s.value.status : "error",
      outcome: s.status === "fulfilled" ? outcome(s.value.body) : String(s.reason),
    })));
    const after = await api.history(jid, { event_type: "TRANSITION_STARTED" }, null, 50).catch(() => null);
    setTransitions(marker && after ? after.items.filter((e) => e.id > before).length : null);
    setRunning(false);
  }

  return (
    <Card title="Concurrent stress test">
      <p className="mb-2 text-xs text-slate-600">
        Sends 6 requests at once: 3 vehicles, an emergency, a manual green and the same event twice.
        The junction handles them one at a time — watch the audit log.
      </p>
      <Button variant="danger" disabled={running} onClick={() => void run()}>
        {running ? "Running…" : "⚡ Run stress test"}
      </Button>
      {rows && (
        <table className="mt-3 w-full text-xs">
          <tbody>
            {rows.map((r) => (
              <tr key={r.label} className="border-t border-slate-100">
                <td className="py-1">{r.label}</td>
                <td className={`py-1 font-mono ${r.status === "error" || r.status >= 400 ? "text-amber-700" : "text-emerald-700"}`}>{r.status}</td>
                <td className="py-1 font-mono">{r.outcome}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {transitions !== null && (
        <p className="mt-2 text-xs">
          Transitions started by this burst: <b>{transitions}</b> {transitions <= 1 ? "✓ (never two at once)" : ""}
        </p>
      )}
    </Card>
  );
}
