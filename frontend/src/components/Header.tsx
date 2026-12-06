import type { JunctionSummary, ReceivedState } from "../api/types";
import type { Connection } from "../hooks/useJunctionStream";
import { Button, inputClass, ModeBadge, PlcBadge } from "./ui";

const DOT: Record<Connection, string> = { live: "bg-emerald-500", connecting: "bg-amber-400", offline: "bg-red-500" };

export function Header({ junctions, selected, onSelect, onNew, state, conn }: {
  junctions: JunctionSummary[]; selected: string | undefined; onSelect: (id: string) => void; onNew: () => void;
  state: ReceivedState | undefined; conn: Connection;
}) {
  return (
    <header className="flex flex-wrap items-center gap-3 border-b border-slate-200 bg-white px-4 py-2">
      <h1 className="text-sm font-bold">Interlock Console</h1>
      <select className={inputClass} value={selected ?? ""} onChange={(e) => onSelect(e.target.value)} aria-label="junction">
        {junctions.map((j) => <option key={j.junction_id} value={j.junction_id}>{j.junction_id} · {j.name} · {j.mode}</option>)}
      </select>
      <Button onClick={onNew}>+ New junction</Button>
      <div className="ml-auto flex items-center gap-2">
        {state && <><ModeBadge mode={state.mode} /><PlcBadge status={state.controller_status} /></>}
        <span className="flex items-center gap-1 text-xs text-slate-500" title="Live connection (Server-Sent Events)">
          <span className={`h-2.5 w-2.5 rounded-full ${DOT[conn]}`} /> {conn}
        </span>
      </div>
    </header>
  );
}
