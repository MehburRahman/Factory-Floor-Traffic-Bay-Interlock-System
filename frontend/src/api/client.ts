// Thin typed wrapper around fetch. Every failure becomes an ApiError carrying the server's
// uniform error body {"error": {code, message, details}}, so the UI can always show WHY.
import type {
  AuditEntry, Command, CommandResult, CreateJunction, HistoryFilters, HistoryPage, JunctionState,
  JunctionSummary, ReceivedState, SimMode, TelemetryEvent,
} from "./types";

// Same origin by default (Vite proxy in dev, nginx in Docker). Override only if the API lives elsewhere.
const BASE = import.meta.env.VITE_API_URL ?? "";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(status: number, code: string, message: string, details: Record<string, unknown> = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/** Raw result of a request: used by the stress test, which wants every status code, not exceptions. */
export interface RawResult {
  status: number;
  body: unknown;
}

export async function rawRequest(method: string, path: string, body?: unknown): Promise<RawResult> {
  let res: Response;
  try {
    res = await fetch(BASE + path, {
      method,
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "NETWORK_ERROR", "Backend unreachable.");
  }
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = text;
  }
  return { status: res.status, body: parsed };
}

export function toApiError(status: number, body: unknown): ApiError {
  const err = (body as { error?: { code?: string; message?: string; details?: Record<string, unknown> } } | null)?.error;
  if (err?.code) return new ApiError(status, err.code, err.message ?? err.code, err.details ?? {});
  return new ApiError(status, `HTTP_${status}`, `Unexpected response (HTTP ${status}).`);
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const { status, body: parsed } = await rawRequest(method, path, body);
  if (status < 200 || status >= 300) throw toApiError(status, parsed);
  return parsed as T;
}

export function received(state: JunctionState): ReceivedState {
  return { ...state, received_at_ms: Date.now() };
}

const enc = encodeURIComponent;

export const api = {
  junctions: () => request<JunctionSummary[]>("GET", "/api/junctions"),
  junction: async (id: string) => received(await request<JunctionState>("GET", `/api/junctions/${enc(id)}`)),
  createJunction: async (body: CreateJunction) =>
    received(await request<JunctionState>("POST", "/api/junctions", body)),
  postEvent: (ev: TelemetryEvent) =>
    request<{ status: string; queue_sizes: Record<string, number> }>("POST", "/api/telemetry/events", ev),
  command: (id: string, cmd: Command) => request<CommandResult>("POST", `/api/junctions/${enc(id)}/commands`, cmd),
  controllerReply: (junction_id: string, result: "ACK" | "NACK" | "OFFLINE", command_id?: string, reason = "") =>
    request<{ status: string; state: JunctionState }>("POST", "/api/controller/ack", { junction_id, result, command_id, reason }),
  setSim: (id: string, mode: SimMode, delay_ms?: number) =>
    request<{ mode: SimMode; delay_ms: number }>("PUT", `/api/junctions/${enc(id)}/controller-sim`, { mode, delay_ms }),
  history: (id: string, filters: HistoryFilters, cursor?: number | null, limit = 50) => {
    const q = new URLSearchParams({ limit: String(limit) });
    for (const [k, v] of Object.entries(filters)) if (v) q.set(k, v);
    if (cursor) q.set("cursor", String(cursor));
    return request<HistoryPage>("GET", `/api/junctions/${enc(id)}/history?${q}`);
  },
  streamUrl: (id: string) => `${BASE}/api/junctions/${enc(id)}/stream`,
};

export type { AuditEntry };
