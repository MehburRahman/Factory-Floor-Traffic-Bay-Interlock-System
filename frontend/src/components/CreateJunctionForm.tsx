// Create a junction with defaults pre-filled (plan 15.2). The server validates the meaning
// (overlapping groups, max < min, ...) and its message is shown inline.
import { useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { api } from "../api/client";
import type { Direction } from "../api/types";
import { applyState, keys } from "../hooks/queries";
import { describeError } from "../hooks/useAction";
import { formatPhaseGroups, JUNCTION_ID_PATTERN, parsePhaseGroups } from "../lib/logic";
import { Button, Card, Field, inputClass } from "./ui";

const PRESETS: Record<string, Record<string, Direction[]>> = {
  "4-way (NS / EW)": { NS: ["NORTH", "SOUTH"], EW: ["EAST", "WEST"] },
  "T-junction (MAIN / SIDE)": { MAIN: ["NORTH", "SOUTH"], SIDE: ["EAST"] },
  "3 phases (N / S / EW)": { N: ["NORTH"], S: ["SOUTH"], EW: ["EAST", "WEST"] },
};
// A group may only hold ONE axis (NORTH/SOUTH or EAST/WEST): the server rejects a mix (invariant 1).
const DEFAULT_PRESET = "4-way (NS / EW)";

// [field, label, default, minimum]. Yellow >= 5s and all-red >= 2s are the brief's mandatory
// clearance (the server rejects less with INVALID_CONFIG); the browser enforces the same minimum.
const TIMINGS = [
  ["yellow_s", "Yellow (s, min 5)", 5, 5], ["all_red_s", "All-red (s, min 2)", 2, 2],
  ["min_green_s", "Min green (s)", 10, 0.1], ["max_green_s", "Max green (s)", 40, 0.1],
  ["ack_timeout_s", "ACK timeout (s)", 3, 0.1],
] as const;

export function CreateJunctionForm({ onCreated, onCancel }: { onCreated: (id: string) => void; onCancel: () => void }) {
  const qc = useQueryClient();
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [groups, setGroups] = useState(formatPhaseGroups(PRESETS[DEFAULT_PRESET]!));
  const [timings, setTimings] = useState<Record<string, number>>(Object.fromEntries(TIMINGS.map(([k, , v]) => [k, v])));
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const phase_groups = parsePhaseGroups(groups);
    if (typeof phase_groups === "string") return setError(phase_groups);
    setBusy(true);
    setError(null);
    try {
      const state = await api.createJunction({ id: id.trim(), name: name.trim() || id.trim(), config: { phase_groups, ...timings } });
      applyState(qc, state);
      await qc.invalidateQueries({ queryKey: keys.junctions });
      onCreated(state.junction_id);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card title="New junction" className="mb-4">
      <form onSubmit={(e) => void submit(e)} className="grid gap-3 md:grid-cols-4">
        <Field label="Id (letters, digits, - _)">
          <input className={inputClass} required pattern={JUNCTION_ID_PATTERN} value={id} onChange={(e) => setId(e.target.value)} placeholder="B" />
        </Field>
        <Field label="Name">
          <input className={inputClass} maxLength={100} value={name} onChange={(e) => setName(e.target.value)} placeholder="Bay 2 crossing" />
        </Field>
        <Field label="Layout preset">
          <select className={inputClass} onChange={(e) => setGroups(formatPhaseGroups(PRESETS[e.target.value] ?? {}))}>
            {Object.keys(PRESETS).map((p) => <option key={p}>{p}</option>)}
          </select>
        </Field>
        <Field label="Phase groups (directions that may be green together)">
          <input className={inputClass} value={groups} onChange={(e) => setGroups(e.target.value)} />
        </Field>
        {TIMINGS.map(([k, label, , min]) => (
          <Field key={k} label={label}>
            <input className={inputClass} type="number" step="0.1" min={min} value={timings[k]}
                   onChange={(e) => setTimings((t) => ({ ...t, [k]: Number(e.target.value) }))} />
          </Field>
        ))}
        <div className="flex items-end gap-2 md:col-span-3">
          <Button type="submit" variant="primary" disabled={busy}>{busy ? "Creating…" : "Create"}</Button>
          <Button onClick={onCancel}>Cancel</Button>
          {error && <span className="text-xs text-red-600">{error}</span>}
        </div>
      </form>
    </Card>
  );
}
