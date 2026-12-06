// Pure UI logic — no React, no fetch — so it is unit-tested (logic.test.ts).
import type {
  AuditEntry, Direction, HistoryFilters, HistoryPage, JunctionConfig, JunctionState, ReceivedState, Signal,
} from "../api/types";
import { DIRECTIONS, SAFE_MODES } from "../api/types";

/** Junction id rule, same as the backend schema (^[A-Za-z0-9_-]{1,64}$). Used as an HTML `pattern`,
 *  which browsers compile with the `v` flag: there a bare "-" in a class is a syntax error and the
 *  browser silently ignores the whole pattern, so the hyphen must be escaped. */
export const JUNCTION_ID_PATTERN = "[A-Za-z0-9_\\-]{1,64}";

/** crypto.randomUUID only exists on https/localhost; getRandomValues works everywhere (e.g. LAN IP). */
export function uuid(): string {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6]! & 0x0f) | 0x40;
  b[8] = (b[8]! & 0x3f) | 0x80;
  const h = [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

export function shortId(prefix: string): string {
  return `${prefix}-${uuid().slice(0, 4).toUpperCase()}`;
}

/** "Now" on the SERVER's clock: browser clock + the offset measured when the state arrived. */
export function serverNowMs(state: ReceivedState, browserNowMs: number): number {
  return browserNowMs + (Date.parse(state.server_time) - state.received_at_ms);
}

export interface StageTiming {
  label: string;
  remainingS: number | null; // null = no countdown for this stage
}

/** What the lamps are doing and how long until the engine may move on (display only — the
 *  backend decides; this just mirrors its rules, including the 7s recovery all-red, C27). */
export function stageTiming(state: JunctionState, serverNow: number): StageTiming {
  const c = state.config;
  if (state.actual_stage === null) return { label: "lamps UNKNOWN — waiting for controller", remainingS: null };
  const elapsed = state.stage_started_at ? (serverNow - Date.parse(state.stage_started_at)) / 1000 : 0;
  const left = (total: number) => Math.max(0, total - elapsed);
  switch (state.actual_stage) {
    case "YELLOW":
      return { label: `YELLOW ${state.actual_group}`, remainingS: left(c.yellow_s) };
    case "ALL_RED": {
      if (state.pending) return { label: "ALL RED", remainingS: null };
      const recovering = SAFE_MODES.includes(state.mode);
      if (state.mode === "FAIL_SAFE" || (recovering && !isAutoResume(state)))
        return { label: "ALL RED — waiting for operator RESET", remainingS: null };
      return { label: recovering ? "ALL RED (full recovery clearance)" : "ALL RED",
               remainingS: left(c.all_red_s + (recovering ? c.yellow_s : 0)) };
    }
    case "GREEN":
      if (state.mode === "AUTOMATIC" && elapsed < c.min_green_s)
        return { label: `GREEN ${state.actual_group} (min green)`, remainingS: left(c.min_green_s) };
      return { label: `GREEN ${state.actual_group}`, remainingS: null };
  }
}

const AUTO_RESUME = ["STARTUP_SYNC", "RECOVERY_AFTER_CRASH", "OPERATOR_RESET"];

export function isAutoResume(state: JunctionState): boolean {
  return state.mode === "DEGRADED" && AUTO_RESUME.includes(state.degraded_reason ?? "");
}

/** True when the junction is stuck in a safe mode and only an operator RESET gets it out. */
export function needsReset(state: JunctionState): boolean {
  return SAFE_MODES.includes(state.mode) && !isAutoResume(state);
}

/** Warning shown next to RESET when the SIMULATED controller would make the recovery fail too:
 *  RESET sends an ALL_RED command, and it must be ACKed within ack_timeout_s, otherwise the
 *  junction falls straight back into DEGRADED. null = no warning needed. */
export function resetSimWarning(state: JunctionState): string | null {
  if (!needsReset(state)) return null;
  const { mode, delay_ms } = state.controller_sim;
  if (mode === "MANUAL")
    return "Simulator is 'Manual': nobody answers the recovery command — click ACK yourself within "
      + `${state.config.ack_timeout_s}s after RESET, or switch to Auto ACK first.`;
  if (mode === "AUTO_ACK_DELAYED" && delay_ms > state.config.ack_timeout_s * 1000)
    return `Simulator is 'Delayed ${delay_ms / 1000}s': the recovery command will time out too `
      + `(ACK timeout ${state.config.ack_timeout_s}s). Switch to Auto ACK first.`;
  return null;
}

/** Why manual green buttons are disabled right now (null = allowed). The server enforces the same
 *  rules (409); disabling just saves the operator a pointless click. */
export function manualBlockReason(state: JunctionState): string | null {
  if (SAFE_MODES.includes(state.mode)) return `Junction is ${state.mode} — RESET first.`;
  if (state.mode === "EMERGENCY") return "Emergency vehicle has priority.";
  if (state.pending || state.desired_stage !== "GREEN" || state.actual_stage !== "GREEN")
    return "Lights are changing — wait for a stable green.";
  return null;
}

export type LampView = { lit: Signal | null; ring: Signal | null; unknown: boolean; unconfirmed: boolean };

/** Filled lamp = ACTUAL (confirmed by the controller); ring = DESIRED (what we commanded). */
export function lampView(desired: Signal | null | undefined, actual: Signal | null | undefined): LampView {
  const unknown = actual == null;
  return { lit: actual ?? null, ring: desired ?? null, unknown, unconfirmed: unknown || desired !== actual };
}

/** Configured approaches in a stable N, S, E, W order (never hard-code a 4-way junction). */
export function configDirections(config: JunctionConfig): Direction[] {
  const used = new Set(Object.values(config.phase_groups).flat());
  return DIRECTIONS.filter((d) => used.has(d));
}

export function groupOf(config: JunctionConfig, d: Direction): string | undefined {
  return Object.entries(config.phase_groups).find(([, dirs]) => dirs.includes(d))?.[0];
}

export function matchesFilters(entry: AuditEntry, f: HistoryFilters): boolean {
  return (!f.event_type || entry.event_type === f.event_type)
    && (!f.direction || entry.direction === f.direction)
    && (!f.mode || entry.mode === f.mode);
}

/** Live audit entry from SSE -> top of the first history page, if it matches the active filters.
 *  Ignores ids we already have (the page may have been refetched in the meantime). */
export function prependAudit(pages: HistoryPage[], entry: AuditEntry, f: HistoryFilters, max = 500): HistoryPage[] {
  if (!matchesFilters(entry, f) || pages.length === 0) return pages;
  if (pages.some((p) => p.items.some((i) => i.id === entry.id))) return pages;
  const [first, ...rest] = pages as [HistoryPage, ...HistoryPage[]];
  if (first.items.length > 0 && first.items[0]!.id > entry.id) return pages; // older than the top: not "new"
  return [{ ...first, items: [entry, ...first.items].slice(0, max) }, ...rest];
}

const HIDDEN = new Set(["event_id", "pending_command", "scores"]);

/** Compact one-line description of an audit entry's details for the log table. */
export function summarizeDetails(details: Record<string, unknown>): string {
  return Object.entries(details)
    .filter(([k, v]) => v !== null && v !== undefined && v !== "" && !HIDDEN.has(k))
    .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : String(v)}`)
    .join("  ");
}

/** "NS: NORTH, SOUTH; EW: EAST, WEST" <-> {NS: [NORTH, SOUTH], EW: [EAST, WEST]} for the create form. */
export function parsePhaseGroups(text: string): Record<string, Direction[]> | string {
  const out: Record<string, Direction[]> = {};
  for (const part of text.split(";").map((s) => s.trim()).filter(Boolean)) {
    const m = /^([A-Za-z0-9_-]+)\s*:\s*(.+)$/.exec(part);
    if (!m) return `Cannot read "${part}". Use NAME: DIR, DIR; NAME: DIR`;
    const dirs = m[2]!.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
    const bad = dirs.find((d) => !DIRECTIONS.includes(d as Direction));
    if (bad) return `Unknown direction "${bad}" (use NORTH, SOUTH, EAST, WEST).`;
    out[m[1]!] = dirs as Direction[];
  }
  return Object.keys(out).length ? out : "Enter at least one phase group.";
}

export function formatPhaseGroups(groups: Record<string, Direction[]>): string {
  return Object.entries(groups).map(([g, d]) => `${g}: ${d.join(", ")}`).join("; ");
}

export function secondsUntil(iso: string, serverNow: number): number {
  return Math.max(0, (Date.parse(iso) - serverNow) / 1000);
}

/** "16:15:38.206" in local time. Works whether or not the server's ISO string has a fraction
 *  (Python's isoformat() omits it when microseconds are exactly 0). */
export function fmtTime(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number, w = 2) => String(n).padStart(w, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`;
}

/** Toast text for a successful operator command (2xx); `undefined` = the UI change speaks for itself. */
export function describeCommandResult(r: { status: string; message?: string }): string | undefined {
  if (r.message) return r.message;
  switch (r.status) {
    case "accepted": return undefined;
    case "extended": return "Manual green extended — its timer restarted";
    case "duplicate": return "Already applied (same command sent twice) — nothing changed";
    case "noop": return "Nothing to change — already in that state";
    default: return r.status;
  }
}
