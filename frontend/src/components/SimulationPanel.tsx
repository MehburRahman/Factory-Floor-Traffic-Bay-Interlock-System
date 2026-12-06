// Pretend to be the floor sensors: vehicles arrive / clear, emergency vehicles arrive / leave.
import { useState } from "react";
import { api } from "../api/client";
import { vehicleEvent } from "../api/events";
import type { Direction, ReceivedState, VehicleType } from "../api/types";
import { VEHICLE_TYPES } from "../api/types";
import { useAction } from "../hooks/useAction";
import { configDirections, shortId } from "../lib/logic";
import { Button, Card, Field, inputClass } from "./ui";

const PREFIX: Record<VehicleType, string> = { TRUCK: "TR", FORKLIFT: "FL", EMPLOYEE_VEHICLE: "EV", EMERGENCY: "AMB" };

export function SimulationPanel({ state }: { state: ReceivedState }) {
  const dirs = configDirections(state.config);
  const [dir, setDir] = useState<Direction>(dirs[0]!);
  const [type, setType] = useState<VehicleType>("TRUCK");
  const direction = dirs.includes(dir) ? dir : dirs[0]!; // junction switched to one without this approach
  const jid = state.junction_id;

  const send = useAction(
    (kind: "VEHICLE_ARRIVED" | "VEHICLE_CLEARED", d: Direction, vid: string, vt: VehicleType) =>
      api.postEvent(vehicleEvent(jid, kind, d, vid, vt)),
    { success: (r) => (r.status === "accepted" ? undefined : `telemetry: ${r.status}`) },
  );
  const oldest = (state.queues[direction] ?? [])[0];

  return (
    <Card title="Simulation · sensors">
      <div className="grid grid-cols-2 gap-2">
        <Field label="Direction">
          <select className={inputClass} value={direction} onChange={(e) => setDir(e.target.value as Direction)}>
            {dirs.map((d) => <option key={d}>{d}</option>)}
          </select>
        </Field>
        <Field label="Vehicle type">
          <select className={inputClass} value={type} onChange={(e) => setType(e.target.value as VehicleType)}>
            {VEHICLE_TYPES.filter((t) => t !== "EMERGENCY").map((t) => <option key={t}>{t}</option>)}
          </select>
        </Field>
      </div>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button variant="primary" disabled={send.pending}
                onClick={() => send.run("VEHICLE_ARRIVED", direction, shortId(PREFIX[type]), type)}>
          Vehicle arrives
        </Button>
        <Button disabled={send.pending || !oldest} title={oldest ? `clears ${oldest.vehicle_id}` : "queue empty"}
                onClick={() => oldest && send.run("VEHICLE_CLEARED", direction, oldest.vehicle_id, oldest.vehicle_type)}>
          Vehicle clears
        </Button>
        <Button variant="danger" disabled={send.pending}
                onClick={() => send.run("VEHICLE_ARRIVED", direction, shortId("AMB"), "EMERGENCY")}>
          🚑 Emergency arrives
        </Button>
      </div>
      {state.emergencies.length > 0 && (
        <ul className="mt-3 space-y-1 text-xs">
          {state.emergencies.map((e, i) => (
            <li key={e.vehicle_id} className="flex items-center justify-between rounded bg-red-50 px-2 py-1">
              <span>{i === 0 ? "▶ serving" : `#${i + 1} waiting`} · {e.vehicle_id} from {e.direction} (group {e.group})</span>
              <Button className="!px-2 !py-0.5 text-xs" disabled={send.pending}
                      onClick={() => send.run("VEHICLE_CLEARED", e.direction, e.vehicle_id, "EMERGENCY")}>
                cleared
              </Button>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
