// One signal head. FILLED lamp = ACTUAL (confirmed by the controller). RING = DESIRED (commanded).
// When they differ the head says "unconfirmed"; when the controller never confirmed, "UNKNOWN".
import type { Signal } from "../api/types";
import { lampView } from "../lib/logic";

const LIT: Record<Signal, string> = { RED: "bg-red-500", YELLOW: "bg-amber-400", GREEN: "bg-emerald-500" };
const RING: Record<Signal, string> = { RED: "ring-red-500", YELLOW: "ring-amber-400", GREEN: "ring-emerald-500" };
const ORDER: Signal[] = ["RED", "YELLOW", "GREEN"];

export function SignalHead({ desired, actual }: { desired: Signal | null | undefined; actual: Signal | null | undefined }) {
  const v = lampView(desired, actual);
  return (
    <div className="flex flex-col items-center gap-1">
      <div className="flex flex-col gap-1.5 rounded-md bg-slate-800 p-1.5" aria-label={`desired ${desired}, actual ${actual ?? "unknown"}`}>
        {ORDER.map((c) => (
          <div
            key={c}
            title={`${c}${v.lit === c ? " · actual" : ""}${v.ring === c ? " · desired" : ""}`}
            className={`h-5 w-5 rounded-full ring-offset-2 ring-offset-slate-800
                        ${v.lit === c ? LIT[c] : "bg-slate-600"} ${v.ring === c ? `ring-2 ${RING[c]}` : ""}`}
          />
        ))}
      </div>
      {v.unknown ? (
        <span className="rounded bg-slate-200 px-1 text-[10px] font-bold text-slate-700">UNKNOWN</span>
      ) : v.unconfirmed ? (
        <span className="rounded bg-amber-100 px-1 text-[10px] font-bold text-amber-900">unconfirmed</span>
      ) : (
        <span className="h-[15px]" />
      )}
    </div>
  );
}
