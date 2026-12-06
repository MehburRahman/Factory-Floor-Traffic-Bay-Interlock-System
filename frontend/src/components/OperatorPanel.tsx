// Operator intents: manual green per direction, return to automatic, RESET after a fault.
// Buttons are disabled with the reason shown when the server would refuse anyway (409).
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api/client";
import type { Command, ReceivedState } from "../api/types";
import { applyState } from "../hooks/queries";
import { useAction } from "../hooks/useAction";
import { configDirections, describeCommandResult, groupOf, manualBlockReason, needsReset, resetSimWarning } from "../lib/logic";
import { Button, Card, Field, inputClass } from "./ui";

const OPERATOR_KEY = "interlock.operator_id";

export function OperatorPanel({ state }: { state: ReceivedState }) {
  const qc = useQueryClient();
  const [operator, setOperator] = useState(() => localStorage.getItem(OPERATOR_KEY) ?? "op-1");
  const [duration, setDuration] = useState(60);
  const cmd = useAction((c: Command) => api.command(state.junction_id, c), {
    success: (r) => {
      applyState(qc, r.state); // the response carries the new state: show it without waiting for SSE
      return describeCommandResult(r);
    },
  });
  const blocked = manualBlockReason(state);
  const op = operator.trim();
  const resetNeeded = needsReset(state);
  const simWarning = resetSimWarning(state);

  return (
    <Card title="Operator">
      <div className="grid grid-cols-2 gap-2">
        <Field label="Operator id (audited)">
          <input className={inputClass} value={operator} maxLength={128}
                 onChange={(e) => { setOperator(e.target.value); localStorage.setItem(OPERATOR_KEY, e.target.value); }} />
        </Field>
        <Field label={`Manual duration (s, max ${state.config.manual_max_s})`}>
          <input className={inputClass} type="number" min={1} max={state.config.manual_max_s} value={duration}
                 onChange={(e) => setDuration(Number(e.target.value))} />
        </Field>
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        {configDirections(state.config).map((d) => (
          <Button key={d} variant="primary" disabled={!!blocked || !op || cmd.pending}
                  title={blocked ?? `Manual green for group ${groupOf(state.config, d)}`}
                  onClick={() => cmd.run({ command: "MANUAL_GREEN_REQUEST", direction: d, operator_id: op, duration_s: duration })}>
            Green {d}
          </Button>
        ))}
        <Button disabled={state.mode !== "MANUAL" || !op || cmd.pending}
                onClick={() => cmd.run({ command: "RETURN_TO_AUTOMATIC", operator_id: op })}>
          Return to auto
        </Button>
        <Button variant="warning" disabled={!resetNeeded || !op || cmd.pending}
                title={resetNeeded ? "Leave DEGRADED/FAIL_SAFE: re-sync through ALL_RED" : "Only needed after a controller fault"}
                onClick={() => cmd.run({ command: "RESET", operator_id: op })}>
          RESET
        </Button>
      </div>
      {simWarning && (
        <p className="mt-2 rounded border border-amber-300 bg-amber-50 px-2 py-1 text-xs text-amber-800" role="note">
          ⚠ {simWarning}
        </p>
      )}
      {blocked && <p className="mt-2 text-xs text-slate-500">Manual green unavailable: {blocked}</p>}
      {!op && <p className="mt-2 text-xs text-red-600">Enter an operator id — every command is audited with it.</p>}
    </Card>
  );
}
