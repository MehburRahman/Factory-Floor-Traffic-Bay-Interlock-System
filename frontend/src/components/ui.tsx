// Tiny shared building blocks: consistent look, no UI library needed ("clean, not fancy").
import { type ButtonHTMLAttributes, type ReactNode, useEffect, useState } from "react";
import type { ControllerStatus, Mode } from "../api/types";

type Variant = "primary" | "secondary" | "danger" | "warning";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-slate-800 text-white hover:bg-slate-700",
  secondary: "bg-white text-slate-800 border border-slate-300 hover:bg-slate-50",
  danger: "bg-red-600 text-white hover:bg-red-500",
  warning: "bg-amber-500 text-white hover:bg-amber-400",
};

export function Button({ variant = "secondary", className = "", ...props }:
  ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant }) {
  return (
    <button
      type="button"
      {...props}
      className={`rounded px-3 py-1.5 text-sm font-medium transition disabled:cursor-not-allowed
                  disabled:opacity-40 ${VARIANTS[variant]} ${className}`}
    />
  );
}

export function Card({ title, right, children, className = "" }:
  { title: string; right?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`rounded-lg border border-slate-200 bg-white p-4 shadow-sm ${className}`}>
      <header className="mb-3 flex items-center justify-between gap-2">
        <h2 className="text-xs font-semibold uppercase tracking-wide text-slate-500">{title}</h2>
        {right}
      </header>
      {children}
    </section>
  );
}

const MODE_STYLE: Record<Mode, string> = {
  AUTOMATIC: "bg-emerald-100 text-emerald-800",
  MANUAL: "bg-blue-100 text-blue-800",
  EMERGENCY: "bg-red-600 text-white",
  DEGRADED: "bg-amber-100 text-amber-900",
  FAIL_SAFE: "bg-red-900 text-white",
};

export function ModeBadge({ mode }: { mode: Mode }) {
  return <span className={`rounded px-2 py-0.5 text-xs font-bold ${MODE_STYLE[mode]}`}>{mode}</span>;
}

const PLC_STYLE: Record<ControllerStatus, string> = {
  ONLINE: "bg-emerald-100 text-emerald-800",
  WAITING_ACK: "bg-sky-100 text-sky-800",
  NACKED: "bg-amber-100 text-amber-900",
  TIMED_OUT: "bg-amber-100 text-amber-900",
  OFFLINE: "bg-red-900 text-white",
};

export function PlcBadge({ status }: { status: ControllerStatus }) {
  return <span className={`rounded px-2 py-0.5 text-xs font-bold ${PLC_STYLE[status]}`}>PLC {status}</span>;
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="flex flex-col gap-1 text-xs font-medium text-slate-600">
      {label}
      {children}
    </label>
  );
}

export const inputClass = "rounded border border-slate-300 bg-white px-2 py-1.5 text-sm text-slate-900";

/** Re-render every `ms` so countdowns move. */
export function useNow(ms = 250): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

export function fmtS(s: number | null): string {
  return s === null ? "" : `${s.toFixed(1)}s`;
}
