// Play the PLC: answer the pending command by hand, or choose how the simulator answers.
import { useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { ReceivedState, SimMode } from "../api/types";
import { applyState, keys } from "../hooks/queries";
import { useAction } from "../hooks/useAction";
import { Button, Card } from "./ui";

const SIM: { mode: SimMode; label: string; delay?: number; hint: string }[] = [
  { mode: "AUTO_ACK", label: "Auto ACK", hint: "controller confirms every command after 200 ms" },
  { mode: "MANUAL", label: "Manual", hint: "nobody answers: use the buttons above" },
  { mode: "AUTO_ACK_DELAYED", label: "Delayed 5s", delay: 5000, hint: "ACK after 5s > 3s timeout -> DEGRADED" },
];

export function ControllerPanel({ state }: { state: ReceivedState }) {
  const qc = useQueryClient();
  const jid = state.junction_id;
  // ACK/NACK carry the command id the operator is looking at: if that command already timed out
  // and a new one is pending, the server answers 409 STALE_COMMAND instead of confirming a command
  // the operator never saw.
  const reply = useAction(
    (r: "ACK" | "NACK" | "OFFLINE", commandId?: string) =>
      api.controllerReply(jid, r, commandId, r === "ACK" ? "" : "operator console"),
    { success: (res) => { applyState(qc, res.state); return undefined; } },
  );
  const sim = useAction((m: SimMode, delay?: number) => api.setSim(jid, m, delay), {
    success: () => {
      void qc.invalidateQueries({ queryKey: keys.junction(jid) }); // controller_sim is not part of SSE state changes
      return undefined;
    },
  });
  const p = state.pending;

  return (
    <Card title="Controller (PLC)">
      <p className="mb-2 text-xs text-slate-600">
        {p ? <>Waiting for reply to <b>{p.command_id}</b> ({p.stage} {p.group ?? ""})</> : "No command waiting for a reply."}
      </p>
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" disabled={!p || reply.pending} onClick={() => reply.run("ACK", p?.command_id)}>ACK</Button>
        <Button variant="warning" disabled={!p || reply.pending} onClick={() => reply.run("NACK", p?.command_id)}>NACK</Button>
        <Button variant="danger" disabled={reply.pending} onClick={() => reply.run("OFFLINE")}>OFFLINE</Button>
      </div>
      <div className="mt-3 flex flex-wrap items-center gap-1 text-xs">
        <span className="mr-1 text-slate-500">Simulator:</span>
        {SIM.map((s) => (
          <button key={s.mode} type="button" title={s.hint} disabled={sim.pending}
                  onClick={() => sim.run(s.mode, s.delay)}
                  className={`rounded-full px-2.5 py-1 ring-1 ${state.controller_sim.mode === s.mode
                    ? "bg-slate-800 text-white ring-slate-800" : "bg-white ring-slate-300 hover:bg-slate-50"}`}>
            {s.label}
          </button>
        ))}
      </div>
    </Card>
  );
}
