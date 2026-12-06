import { describe, expect, it } from "vitest";
import type { AuditEntry, HistoryPage, JunctionState, ReceivedState } from "../api/types";
import { toApiError } from "../api/client";
import { QueryClient } from "@tanstack/react-query";
import { applyState, keys } from "../hooks/queries";
import {
  configDirections, describeCommandResult, resetSimWarning, fmtTime, JUNCTION_ID_PATTERN, lampView, manualBlockReason, matchesFilters, parsePhaseGroups, prependAudit,
  serverNowMs, stageTiming, summarizeDetails, uuid,
} from "./logic";

const T0 = Date.parse("2026-12-06T10:00:00Z");
const iso = (s: number) => new Date(T0 + s * 1000).toISOString();

function state(over: Partial<JunctionState> = {}): JunctionState {
  return {
    junction_id: "A", name: "A", mode: "AUTOMATIC", desired_stage: "GREEN", desired_group: "EW",
    actual_stage: "GREEN", actual_group: "EW", target_group: null, stage_started_at: iso(0), transition_id: 1,
    controller_status: "ONLINE", pending: null, command_seq: 1, queues: {}, manual: null, emergencies: [],
    degraded_reason: null, version: 1, desired_signals: {}, actual_signals: {}, queue_sizes: {},
    controller_sim: { mode: "AUTO_ACK", delay_ms: 200 }, server_time: iso(0),
    config: { phase_groups: { NS: ["NORTH", "SOUTH"], EW: ["EAST", "WEST"] }, yellow_s: 5, all_red_s: 2,
              min_green_s: 10, max_green_s: 40, ack_timeout_s: 3, starvation_s: 90, manual_max_s: 300,
              emergency_max_s: 120, seq_memory_s: 300 },
    ...over,
  };
}

const entry = (id: number, over: Partial<AuditEntry> = {}): AuditEntry => ({
  id, junction_id: "A", ts: iso(id), event_type: "VEHICLE_ARRIVED", direction: "NORTH", mode: "AUTOMATIC",
  actor: "sensor", details: {}, ...over,
});

describe("clock skew", () => {
  it("uses the offset measured at receipt, not the browser clock", () => {
    const s: ReceivedState = { ...state(), server_time: iso(100), received_at_ms: T0 }; // browser 100s behind
    expect(serverNowMs(s, T0 + 5000)).toBe(T0 + 105_000);
  });
});

describe("stageTiming", () => {
  it("counts down yellow and the normal all-red", () => {
    expect(stageTiming(state({ actual_stage: "YELLOW", actual_group: "NS" }), T0 + 2000).remainingS).toBe(3);
    expect(stageTiming(state({ actual_stage: "ALL_RED", actual_group: null }), T0 + 500).remainingS).toBe(1.5);
  });
  it("shows the FULL clearance when recovering (C27) and no countdown when waiting for RESET", () => {
    const rec = state({ actual_stage: "ALL_RED", actual_group: null, mode: "DEGRADED", degraded_reason: "RECOVERY_AFTER_CRASH" });
    expect(stageTiming(rec, T0 + 1000).remainingS).toBe(6);
    const nack = state({ actual_stage: "ALL_RED", actual_group: null, mode: "DEGRADED", degraded_reason: "CONTROLLER_NACK" });
    expect(stageTiming(nack, T0).remainingS).toBeNull();
    expect(stageTiming(nack, T0).label).toMatch(/RESET/);
  });
  it("never trusts unknown lamps", () => {
    expect(stageTiming(state({ actual_stage: null }), T0).label).toMatch(/UNKNOWN/);
  });
});

describe("manualBlockReason", () => {
  it("allows only a stable green outside safe/emergency modes", () => {
    expect(manualBlockReason(state())).toBeNull();
    expect(manualBlockReason(state({ desired_stage: "YELLOW" }))).toMatch(/changing/);
    expect(manualBlockReason(state({ pending: { command_id: "c", stage: "GREEN", group: "EW", sent_at: iso(0), deadline: iso(3) } }))).toMatch(/changing/);
    expect(manualBlockReason(state({ mode: "FAIL_SAFE" }))).toMatch(/RESET/);
    expect(manualBlockReason(state({ mode: "EMERGENCY" }))).toMatch(/Emergency/);
  });
});

describe("lampView", () => {
  it("shows actual as lit, desired as ring, and flags mismatch/unknown", () => {
    expect(lampView("GREEN", "GREEN")).toEqual({ lit: "GREEN", ring: "GREEN", unknown: false, unconfirmed: false });
    expect(lampView("YELLOW", "GREEN").unconfirmed).toBe(true);
    expect(lampView("RED", null)).toMatchObject({ lit: null, unknown: true, unconfirmed: true });
  });
});

describe("configDirections", () => {
  it("reads approaches from the config (T-junction has no WEST)", () => {
    expect(configDirections({ ...state().config, phase_groups: { MAIN: ["SOUTH", "NORTH"], SIDE: ["EAST"] } }))
      .toEqual(["NORTH", "SOUTH", "EAST"]);
  });
});

describe("live audit prepend", () => {
  const pages: HistoryPage[] = [{ items: [entry(5), entry(4)], next_cursor: 4 }, { items: [entry(3)], next_cursor: null }];
  it("puts a new matching entry on top", () => {
    expect(prependAudit(pages, entry(6), {})[0]!.items.map((i) => i.id)).toEqual([6, 5, 4]);
  });
  it("skips duplicates, non-matching and older entries", () => {
    expect(prependAudit(pages, entry(5), {})).toBe(pages);
    expect(prependAudit(pages, entry(6, { direction: "EAST" }), { direction: "NORTH" })).toBe(pages);
    expect(prependAudit(pages, entry(2), {})).toBe(pages);
  });
  it("matches all filters together", () => {
    expect(matchesFilters(entry(1), { event_type: "VEHICLE_ARRIVED", mode: "AUTOMATIC" })).toBe(true);
    expect(matchesFilters(entry(1), { mode: "MANUAL" })).toBe(false);
  });
});

describe("phase group text", () => {
  it("parses and rejects bad input with a readable message", () => {
    expect(parsePhaseGroups("NS: north, SOUTH; EW: EAST,WEST")).toEqual({ NS: ["NORTH", "SOUTH"], EW: ["EAST", "WEST"] });
    expect(parsePhaseGroups("NS: NORTH, UP")).toMatch(/Unknown direction "UP"/);
    expect(parsePhaseGroups("just words")).toMatch(/Cannot read/);
    expect(parsePhaseGroups(" ; ")).toMatch(/at least one/);
  });
});

describe("misc", () => {
  it("summarizes details without noise", () => {
    expect(summarizeDetails({ stage: "YELLOW", event_id: "x", group: null, scores: {} })).toBe("stage=YELLOW");
  });
  it("makes RFC-4122 v4 uuids", () => {
    expect(uuid()).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  });
  it("turns the server's uniform error body into an ApiError", () => {
    const e = toApiError(409, { error: { code: "TRANSITION_IN_PROGRESS", message: "busy", details: { stage: "YELLOW" } } });
    expect([e.status, e.code, e.message, e.details]).toEqual([409, "TRANSITION_IN_PROGRESS", "busy", { stage: "YELLOW" }]);
    expect(toApiError(502, "<html>").code).toBe("HTTP_502");
  });
});

describe("fmtTime", () => {
  it("handles ISO strings with and without a fraction", () => {
    const local = (iso: string) => fmtTime(iso).slice(-4);
    expect(local("2026-12-06T16:15:38.206000+00:00")).toBe(".206");
    expect(local("2026-12-06T16:15:38+00:00")).toBe(".000");
  });
});

describe("JUNCTION_ID_PATTERN", () => {
  it("compiles the way browsers compile `pattern` (v flag) and matches like the backend", () => {
    const re = new RegExp(`^(?:${JUNCTION_ID_PATTERN})$`, "v"); // throws if the browser would ignore it
    for (const ok of ["A", "bay-2", "T_1", "x".repeat(64)]) expect(re.test(ok)).toBe(true);
    for (const bad of ["", "a b", "a/b", "x".repeat(65), "é"]) expect(re.test(bad)).toBe(false);
  });
});

describe("describeCommandResult", () => {
  it("is silent on plain success and explains everything else", () => {
    expect(describeCommandResult({ status: "accepted" })).toBeUndefined();
    expect(describeCommandResult({ status: "extended" })).toMatch(/extended/);
    expect(describeCommandResult({ status: "duplicate" })).toMatch(/nothing changed/);
    expect(describeCommandResult({ status: "noop", message: "server says" })).toBe("server says");
  });
});

describe("applyState (version guard)", () => {
  it("never lets an older state overwrite a newer one, unless forced (connect snapshot)", () => {
    const qc = new QueryClient();
    const v = () => qc.getQueryData<JunctionState>(keys.junction("A"))?.version;
    applyState(qc, state({ version: 10 }));   // e.g. a command's HTTP response
    applyState(qc, state({ version: 9 }));    // the SSE event for v9 arriving late
    expect(v()).toBe(10);
    applyState(qc, state({ version: 11 }));
    expect(v()).toBe(11);
    applyState(qc, state({ version: 2 }), true); // snapshot after a DB reset: versions restarted
    expect(v()).toBe(2);
  });
});

describe("resetSimWarning", () => {
  const faulted = (sim: JunctionState["controller_sim"], over: Partial<JunctionState> = {}) =>
    state({ mode: "DEGRADED", degraded_reason: "ACK_TIMEOUT", controller_sim: sim, ...over });

  it("warns when the simulator would make the RESET's recovery command time out", () => {
    expect(resetSimWarning(faulted({ mode: "AUTO_ACK_DELAYED", delay_ms: 5000 }))).toMatch(/Delayed 5s.*time out.*Auto ACK/);
    expect(resetSimWarning(faulted({ mode: "MANUAL", delay_ms: 200 }))).toMatch(/Manual.*ACK yourself within 3s/);
    expect(resetSimWarning(faulted({ mode: "AUTO_ACK_DELAYED", delay_ms: 5000 }, { mode: "FAIL_SAFE" }))).not.toBeNull();
  });

  it("stays quiet when RESET would work or is not needed", () => {
    expect(resetSimWarning(faulted({ mode: "AUTO_ACK", delay_ms: 200 }))).toBeNull();
    expect(resetSimWarning(faulted({ mode: "AUTO_ACK_DELAYED", delay_ms: 2000 }))).toBeNull(); // 2s < 3s timeout
    expect(resetSimWarning(state({ controller_sim: { mode: "MANUAL", delay_ms: 200 } }))).toBeNull(); // AUTOMATIC
    // auto-resuming recovery (no RESET needed) -> no warning
    expect(resetSimWarning(faulted({ mode: "MANUAL", delay_ms: 200 }, { degraded_reason: "OPERATOR_RESET" }))).toBeNull();
  });
});
