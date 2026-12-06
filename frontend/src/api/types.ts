// Mirrors the backend's JSON exactly (backend/app/application/views.py + api/deps.py).
// The UI never invents state: everything shown comes from these server objects.

export type Direction = "NORTH" | "SOUTH" | "EAST" | "WEST";
export type VehicleType = "EMERGENCY" | "TRUCK" | "FORKLIFT" | "EMPLOYEE_VEHICLE";
export type Mode = "AUTOMATIC" | "MANUAL" | "EMERGENCY" | "DEGRADED" | "FAIL_SAFE";
export type Stage = "GREEN" | "YELLOW" | "ALL_RED";
export type Signal = "GREEN" | "YELLOW" | "RED";
export type ControllerStatus = "ONLINE" | "WAITING_ACK" | "NACKED" | "TIMED_OUT" | "OFFLINE";
export type SimMode = "AUTO_ACK" | "AUTO_ACK_DELAYED" | "MANUAL";

export const DIRECTIONS: Direction[] = ["NORTH", "SOUTH", "EAST", "WEST"];
export const VEHICLE_TYPES: VehicleType[] = ["TRUCK", "FORKLIFT", "EMPLOYEE_VEHICLE", "EMERGENCY"];
export const MODES: Mode[] = ["AUTOMATIC", "MANUAL", "EMERGENCY", "DEGRADED", "FAIL_SAFE"];
export const SAFE_MODES: Mode[] = ["DEGRADED", "FAIL_SAFE"];

export interface JunctionConfig {
  phase_groups: Record<string, Direction[]>;
  yellow_s: number;
  all_red_s: number;
  min_green_s: number;
  max_green_s: number;
  ack_timeout_s: number;
  starvation_s: number;
  manual_max_s: number;
  emergency_max_s: number;
  seq_memory_s: number;
}

export interface Vehicle {
  vehicle_id: string;
  vehicle_type: VehicleType;
  direction: Direction;
  arrived_at: string;
}

export interface PendingCommand {
  command_id: string;
  stage: Stage;
  group: string | null;
  sent_at: string;
  deadline: string;
}

export interface ManualOverride {
  group: string;
  direction: Direction;
  operator_id: string;
  expires_at: string;
  request_id: string | null;
}

export interface EmergencyRequest {
  vehicle_id: string;
  direction: Direction;
  group: string;
  requested_at: string;
  served_from: string | null;
}

export interface JunctionState {
  junction_id: string;
  name: string;
  mode: Mode;
  desired_stage: Stage;
  desired_group: string | null;
  actual_stage: Stage | null; // null = UNKNOWN: we do not trust the lamps until the controller confirms
  actual_group: string | null;
  target_group: string | null;
  stage_started_at: string | null;
  transition_id: number;
  controller_status: ControllerStatus;
  pending: PendingCommand | null;
  command_seq: number;
  queues: Partial<Record<Direction, Vehicle[]>>;
  manual: ManualOverride | null;
  emergencies: EmergencyRequest[];
  degraded_reason: string | null;
  config: JunctionConfig;
  version: number;
  desired_signals: Partial<Record<Direction, Signal | null>>;
  actual_signals: Partial<Record<Direction, Signal | null>>;
  queue_sizes: Partial<Record<Direction, number>>;
  controller_sim: { mode: SimMode; delay_ms: number };
  server_time: string;
}

/** A state as received by THIS browser: the receipt time lets countdowns correct for clock skew. */
export interface ReceivedState extends JunctionState {
  received_at_ms: number;
}

export type JunctionSummary = Pick<
  JunctionState,
  | "junction_id" | "name" | "mode" | "desired_stage" | "desired_group" | "actual_stage"
  | "actual_group" | "controller_status" | "degraded_reason" | "queue_sizes" | "version"
>;

export interface AuditEntry {
  id: number;
  junction_id: string;
  ts: string;
  event_type: string;
  direction: Direction | null;
  mode: Mode;
  actor: string;
  details: Record<string, unknown>;
}

export interface HistoryPage {
  items: AuditEntry[];
  next_cursor: number | null;
}

export interface HistoryFilters {
  event_type?: string;
  direction?: Direction;
  mode?: Mode;
}

export interface TelemetryEvent {
  event_id: string;
  junction_id: string;
  direction: Direction;
  event_type: "VEHICLE_ARRIVED" | "VEHICLE_CLEARED";
  vehicle_id: string;
  vehicle_type: VehicleType;
  sequence_no: number;
  timestamp: string;
}

export type Command =
  | { command: "MANUAL_GREEN_REQUEST"; direction: Direction; operator_id: string; duration_s?: number; request_id?: string }
  | { command: "RETURN_TO_AUTOMATIC"; operator_id: string }
  | { command: "RESET"; operator_id: string };

export interface CommandResult {
  status: string;
  message?: string;
  expires_at?: string;
  state: JunctionState;
}

export interface CreateJunction {
  id: string;
  name: string;
  config: Partial<JunctionConfig> & { phase_groups: Record<string, Direction[]> };
}
