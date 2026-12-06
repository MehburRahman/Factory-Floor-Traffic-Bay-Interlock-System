import { useToasts } from "../hooks/useAction";

export function Toasts() {
  const { toasts, dismiss } = useToasts();
  return (
    <div className="fixed bottom-4 right-4 z-50 flex w-96 flex-col gap-2" role="status" aria-live="polite">
      {toasts.map((t) => (
        <button key={t.id} type="button" onClick={() => dismiss(t.id)}
                className={`rounded-md px-3 py-2 text-left text-sm shadow-lg ${t.kind === "error"
                  ? "bg-red-700 text-white" : "bg-slate-800 text-white"}`}>
          {t.text}
        </button>
      ))}
    </div>
  );
}
