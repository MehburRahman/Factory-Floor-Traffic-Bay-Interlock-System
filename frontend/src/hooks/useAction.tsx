// Every button that talks to the backend goes through useAction: it tracks "pending" (to disable
// the button), and on failure shows the SERVER's reason in a toast (e.g. "409 TRANSITION_IN_PROGRESS").
import { useMutation } from "@tanstack/react-query";
import { createContext, type ReactNode, useCallback, useContext, useMemo, useRef, useState } from "react";
import { ApiError } from "../api/client";

export interface Toast { id: number; kind: "error" | "info"; text: string }

interface ToastApi { toasts: Toast[]; push: (kind: Toast["kind"], text: string) => void; dismiss: (id: number) => void }

const ToastContext = createContext<ToastApi | null>(null);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const next = useRef(1);
  const dismiss = useCallback((id: number) => setToasts((t) => t.filter((x) => x.id !== id)), []);
  const push = useCallback((kind: Toast["kind"], text: string) => {
    const id = next.current++;
    setToasts((t) => [...t.slice(-4), { id, kind, text }]); // keep the screen readable: max 5
    setTimeout(() => dismiss(id), kind === "error" ? 7000 : 3500);
  }, [dismiss]);
  const value = useMemo(() => ({ toasts, push, dismiss }), [toasts, push, dismiss]);
  return <ToastContext.Provider value={value}>{children}</ToastContext.Provider>;
}

export function useToasts(): ToastApi {
  const ctx = useContext(ToastContext);
  if (!ctx) throw new Error("useToasts outside ToastProvider");
  return ctx;
}

export function describeError(e: unknown): string {
  if (e instanceof ApiError) return e.status ? `${e.status} ${e.code}: ${e.message}` : e.message;
  return e instanceof Error ? e.message : String(e);
}

export function useAction<A extends unknown[], R>(
  fn: (...args: A) => Promise<R>,
  opts: { success?: (r: R) => string | undefined } = {},
) {
  const { push } = useToasts();
  const m = useMutation<R, unknown, A>({
    mutationFn: (args) => fn(...args),
    onError: (e) => push("error", describeError(e)),
    onSuccess: (r) => {
      const text = opts.success?.(r);
      if (text) push("info", text);
    },
  });
  return { run: (...args: A) => m.mutate(args), pending: m.isPending };
}
