import type { Direction, TelemetryEvent, VehicleType } from "./types";
import { uuid } from "../lib/logic";

/** A sensor event as the console sends it. sequence_no = current time in ms: always larger than
 *  any earlier event for the same vehicle (arrive, then clear), so the backend's per-vehicle
 *  ordering check never treats our "clear" as stale — and it stays exact in JavaScript (< 2^53). */
export function vehicleEvent(junction_id: string, event_type: TelemetryEvent["event_type"], direction: Direction,
                             vehicle_id: string, vehicle_type: VehicleType): TelemetryEvent {
  return { event_id: uuid(), junction_id, direction, event_type, vehicle_id, vehicle_type,
           sequence_no: Date.now(), timestamp: new Date().toISOString() };
}
