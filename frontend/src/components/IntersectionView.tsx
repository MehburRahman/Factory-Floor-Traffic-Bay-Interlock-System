// The junction at a glance: one signal head + queue per CONFIGURED approach (never hard-coded),
// and the centre shows mode, stage countdown, pending command, manual/emergency info.
import { api } from "../api/client";
import { vehicleEvent } from "../api/events";
import type { Direction, ReceivedState, Vehicle } from "../api/types";
import { useAction } from "../hooks/useAction";
import { configDirections, groupOf, secondsUntil, serverNowMs, stageTiming } from "../lib/logic";
import { SignalHead } from "./SignalHead";
import { Card, fmtS, ModeBadge, PlcBadge, useNow } from "./ui";

const AREA: Record<Direction, string> = {
  NORTH: "col-start-2 row-start-1", WEST: "col-start-1 row-start-2",
  EAST: "col-start-3 row-start-2", SOUTH: "col-start-2 row-start-3",
};
const TYPE_ABBR: Record<string, string> = { TRUCK: "TR", FORKLIFT: "FL", EMPLOYEE_VEHICLE: "EV", EMERGENCY: "EM" };

export function IntersectionView({ state }: { state: ReceivedState }) {
  const now = serverNowMs(state, useNow());
  const clear = useAction((v: Vehicle) =>
    api.postEvent(vehicleEvent(state.junction_id, "VEHICLE_CLEARED", v.direction, v.vehicle_id, v.vehicle_type)));

  return (
    <Card title={`Intersection · ${state.name}`} right={<span className="text-xs text-slate-400">v{state.version}</span>}>
      <div className="grid grid-cols-3 grid-rows-3 gap-2">
        {configDirections(state.config).map((d) => (
          <Approach key={d} d={d} state={state} now={now} onClear={clear.run} busy={clear.pending} />
        ))}
        <div className="col-start-2 row-start-2 flex flex-col items-center justify-center gap-1 rounded-lg
                        border-2 border-dashed border-slate-300 p-2 text-center">
          <Centre state={state} now={now} />
        </div>
      </div>
      <p className="mt-3 text-[11px] text-slate-500">
        Filled lamp = <b>actual</b> (confirmed by the controller) · ring = <b>desired</b> (commanded).
        Click a vehicle to send its CLEARED event.
      </p>
    </Card>
  );
}

function Approach({ d, state, now, onClear, busy }:
  { d: Direction; state: ReceivedState; now: number; onClear: (v: Vehicle) => void; busy: boolean }) {
  const queue = state.queues[d] ?? [];
  return (
    <div className={`${AREA[d]} flex items-start gap-2 rounded-lg bg-slate-50 p-2`}>
      <SignalHead desired={state.desired_signals[d]} actual={state.actual_signals[d]} />
      <div className="min-w-0 flex-1">
        <div className="text-xs font-bold">{d}</div>
        <div className="text-[11px] text-slate-500">group {groupOf(state.config, d)} · q={queue.length}</div>
        <div className="mt-1 flex flex-wrap gap-1">
          {queue.map((v) => (
            <button key={v.vehicle_id} type="button" disabled={busy} onClick={() => onClear(v)}
                    title={`${v.vehicle_type} ${v.vehicle_id} — waiting ${Math.round((now - Date.parse(v.arrived_at)) / 1000)}s. Click to clear.`}
                    className="rounded bg-white px-1 text-[10px] ring-1 ring-slate-300 hover:bg-red-50 hover:ring-red-300">
              {TYPE_ABBR[v.vehicle_type]} {v.vehicle_id.slice(-4)} ✕
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

function Centre({ state, now }: { state: ReceivedState; now: number }) {
  const t = stageTiming(state, now);
  const p = state.pending;
  const em = state.emergencies[0];
  return (
    <>
      <div className="flex flex-wrap justify-center gap-1"><ModeBadge mode={state.mode} /><PlcBadge status={state.controller_status} /></div>
      <div className="text-sm font-bold">{t.label}</div>
      {t.remainingS !== null && <div className="text-2xl font-mono tabular-nums">{fmtS(t.remainingS)}</div>}
      {state.target_group && <div className="text-[11px]">next green → <b>{state.target_group}</b></div>}
      {p && (
        <div className="text-[11px] text-sky-800">
          sent {p.stage} {p.group ?? ""} ({p.command_id}) · timeout in {fmtS(secondsUntil(p.deadline, now))}
        </div>
      )}
      {state.manual && (
        <div className="text-[11px] text-blue-800">
          manual {state.manual.group} by {state.manual.operator_id} · {fmtS(secondsUntil(state.manual.expires_at, now))} left
        </div>
      )}
      {em && <div className="text-[11px] font-bold text-red-700">🚑 {em.vehicle_id} ({em.direction}){state.emergencies.length > 1 ? ` +${state.emergencies.length - 1} queued` : ""}</div>}
      {state.degraded_reason && <div className="text-[11px] text-amber-800">reason: {state.degraded_reason}</div>}
    </>
  );
}
