import { useCallback, useState } from "react";
import { AuditLog } from "./components/AuditLog";
import { ControllerPanel } from "./components/ControllerPanel";
import { CreateJunctionForm } from "./components/CreateJunctionForm";
import { Header } from "./components/Header";
import { IntersectionView } from "./components/IntersectionView";
import { OperatorPanel } from "./components/OperatorPanel";
import { SimulationPanel } from "./components/SimulationPanel";
import { StressTest } from "./components/StressTest";
import { Toasts } from "./components/Toasts";
import { useJunction, useJunctions } from "./hooks/queries";
import { describeError } from "./hooks/useAction";
import { useJunctionStream } from "./hooks/useJunctionStream";

/** Selected junction lives in the URL (?junction=B), so a refresh or a shared link keeps it. */
function useJunctionParam(): [string | undefined, (id: string) => void] {
  const [id, setId] = useState(() => new URLSearchParams(location.search).get("junction") ?? undefined);
  const select = useCallback((next: string) => {
    const url = new URL(location.href);
    url.searchParams.set("junction", next);
    history.replaceState(null, "", url);
    setId(next);
  }, []);
  return [id, select];
}

export default function App() {
  const [param, select] = useJunctionParam();
  const [creating, setCreating] = useState(false);
  const junctions = useJunctions();
  const list = junctions.data ?? [];
  const selected = param && list.some((j) => j.junction_id === param) ? param : list[0]?.junction_id ?? param;
  const conn = useJunctionStream(selected);
  const junction = useJunction(selected, conn);
  const state = junction.data;
  const offline = conn === "offline" || junctions.isError;

  return (
    <div className="min-h-screen">
      <Header junctions={list} selected={selected} onSelect={select} onNew={() => setCreating(true)} state={state} conn={conn} />
      {offline && (
        <div className="bg-red-600 px-4 py-1.5 text-sm font-medium text-white" role="alert">
          Backend offline — retrying… (showing the last known state; controls may fail)
        </div>
      )}
      <main className="mx-auto max-w-7xl p-4">
        {creating && <CreateJunctionForm onCancel={() => setCreating(false)} onCreated={(id) => { setCreating(false); select(id); }} />}
        {junctions.isPending && <p className="text-sm text-slate-500">Loading junctions…</p>}
        {junctions.isSuccess && list.length === 0 && <p className="text-sm text-slate-500">No junctions yet — create one.</p>}
        {junction.isError && !state && <p className="text-sm text-red-600">Could not load junction: {describeError(junction.error)}</p>}
        {selected && !state && junction.isPending && <p className="text-sm text-slate-500">Loading junction {selected}…</p>}
        {state && (
          // key: switching junction remounts the panels, so local state (stress results, audit
          // filters, form fields) never leaks from one junction into another.
          <div key={state.junction_id} className="grid gap-4 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)]">
            <div className="flex flex-col gap-4">
              <IntersectionView state={state} />
              <AuditLog junctionId={state.junction_id} />
            </div>
            <div className="flex flex-col gap-4">
              <SimulationPanel state={state} />
              <OperatorPanel state={state} />
              <ControllerPanel state={state} />
              <StressTest state={state} />
            </div>
          </div>
        )}
      </main>
      <Toasts />
    </div>
  );
}
