# Factory Floor Traffic & Bay Interlock System

A traffic interlock controller for shared factory corridors where forklifts, AGVs, trucks and emergency vehicles cross at junctions. It schedules traffic, prevents conflicting green signals, enforces clearance intervals and handles concurrent requests, controller faults and restart recovery.

**Stack:** FastAPI · PostgreSQL · asyncpg · React · TypeScript · TanStack Query · Tailwind CSS · MQTT (Mosquitto) · Docker

> Assessment prototype with a simulated PLC. The software safety rules are not a substitute for a certified physical interlock or an independent hardware conflict monitor.

**Contents**

1. [Architecture & Concurrency Strategy](#1-architecture--concurrency-strategy)
2. [Scheduling & State Machine](#2-scheduling--state-machine)
3. [Crash Recovery Protocol](#3-crash-recovery-protocol)
4. [Assumptions / Questions / Requirement Issues](#4-assumptions--questions--requirement-issues)
5. [Implementation Status & Next Steps](#5-implementation-status--next-steps)
6. [AI / Tool Usage](#6-ai--tool-usage)

## 1. Architecture & Concurrency Strategy

### Layered Architecture

```text
Operator Console (React)                 Sensors / Controller
         | HTTP / SSE                         | MQTT
         v                                    v
   REST API (FastAPI)                    MQTT Adapter
         +------------------+-----------------+
                            v
             Application Layer / Junction Actor
                            |
                            v
           Domain Engine / Scheduler / Safety Invariants
                            |
                            v
            Infrastructure / PostgreSQL / PLC Simulator
```

| Layer | Location | Responsibility |
|---|---|---|
| Transport | `backend/app/api/`, `backend/app/mqtt/` | REST routes, MQTT messages, validation and error mapping. |
| Application | `backend/app/application/` | Runtime, junction actors, message processing and transactional services. |
| Domain | `backend/app/domain/` | Pure state transitions, scheduling, validation and safety invariants. |
| Infrastructure | `backend/app/infrastructure/` | PostgreSQL repositories, controller simulator, timers and event bus. |
| Presentation | `frontend/src/` | React operator console, live junction state, controls and audit history. |

Dependencies point inward. The domain uses only the Python standard library and receives time as an input. Its decision function, `decide(state, message, now)`, returns a new state and effects without performing I/O. This allows the engine to be tested independently of HTTP, PostgreSQL and the browser.

The frontend uses same-origin `/api` requests through the Vite development proxy or nginx in Docker. The production frontend is served by nginx with buffering disabled for Server-Sent Events (SSE).

### Life of a Message

1. Validate the incoming REST/MQTT request, timer or controller reply and submit it to the junction mailbox.
2. Compute the next state and effects through `decide()`.
3. Run `assert_safe()`; invariant violations enter `FAIL_SAFE` rather than applying an unsafe transition.
4. Persist the state, audit entries and applicable telemetry event ID in one transaction, with an optimistic version check.
5. Only after commit, send controller commands and schedule timers.
6. Publish committed state and audit updates through SSE and, when enabled, MQTT.

No-op messages return the existing state and avoid unnecessary database writes.

### Concurrency Strategy

Each junction has one actor and one mailbox. HTTP commands, MQTT messages, telemetry, controller replies, timers and ticks are processed serially for that junction. Separate junctions can run concurrently.

Database locking alone would not serialize every in-memory timer or controller event. The actor provides a single processing path; optimistic locking provides an additional persistence safeguard.

| Mechanism | Purpose |
|---|---|
| Per-junction actor | Serializes all state-changing messages. |
| `UPDATE ... WHERE version = n` | Detects another writer; reload and retry up to three attempts, then return 503. |
| Transactional `event_id` deduplication | Prevents double application, including concurrent duplicate events and restarts. |
| Post-commit effects | Prevents sending a command for an uncommitted state. |
| `command_id` / `transition_id` | Stops stale controller replies or timers affecting newer transitions. |
| Non-blocking `call_later` timers and watchdog | Avoids blocked handlers and recovers lost timers. |
| State version guards | Prevents older updates from overwriting newer state in the console. |

| Concurrent scenario | Expected outcome |
|---|---|
| Two competing operator requests | Processed in order; a request during a transition receives `409 TRANSITION_IN_PROGRESS`. |
| Truck, emergency, manual override and duplicate events | Emergency takes priority; the conflicting manual request is rejected and duplicate telemetry has no additional effect. |
| ACK received after its timeout | Audited as `STALE_ACK`; confirms no newer command. |
| Old or early timer | Stale timers are ignored; early timers are re-armed. |
| Out-of-order SSE state update | The console retains the newer version. |

**Deployment constraint:** Run a single backend process (`--workers 1`) because actors, timers and the simulated controller link are in memory. Optimistic locking is a safety net, not multi-instance support.

### API Reference

Interactive schemas are available at [Swagger UI](http://localhost:8000/docs). The repository also includes `docs/openapi.json`, a Postman collection and ready-to-send examples in `requests.http`.

| Method | Endpoint | Purpose / main responses |
|---|---|---|
| POST | `/api/telemetry/events` | Vehicle arrival/clear; 202, 200 duplicate, 400, 409 conflict. |
| POST | `/api/junctions/{id}/commands` | Manual green, return to automatic, reset; 202, 200 no-op, 409. |
| POST | `/api/controller/ack` | ACK, NACK, OFFLINE; optional delayed reply; 202, 409. |
| GET | `/api/junctions/{id}/history` | Paginated audit history, filter by event type, direction or mode; 200. |
| POST | `/api/junctions` | Create a junction; 201, 400 invalid config, 409 exists. |
| GET | `/api/junctions` | List junctions; 200. |
| GET | `/api/junctions/{id}` | Read junction state; 200, 404. |
| GET | `/api/junctions/{id}/stream` | Live state and audit updates (SSE). |
| PUT | `/api/junctions/{id}/controller-sim` | Configure Auto ACK, Manual or Delayed simulation; 200. |
| GET | `/api/health` | Database, workers, quarantined junctions and MQTT status; 200, 503. |

All errors use the same envelope:

```json
{"error": {"code": "...", "message": "...", "details": {}}}
```

Validation errors use HTTP 400 rather than 422. Applied or scheduled requests generally return 202; duplicates and no-ops return 200. Storage or junction timeouts may return 503 with `Retry-After: 1`.

#### Delayed Controller Reply

`POST /api/controller/ack` accepts optional `delay_ms` (0–60000; default 0).

```json
{"junction_id": "A", "result": "ACK", "delay_ms": 5000}
```

A delayed reply returns 202 `scheduled` immediately and is bound to the command pending at request time. A late ACK is audited as `STALE_ACK` and cannot confirm a newer command. A supplied stale command ID or absence of a pending command returns 409.

### MQTT Transport

MQTT is an optional transport into the same application layer as REST. The adapter (`backend/app/mqtt/adapter.py`) uses the same schemas, junction actors, transactions and safety invariants; it never changes state directly.

| Setting | Value |
|---|---|
| Broker | Mosquitto, Compose service `mqtt`, port 1883 |
| `MQTT_URL` | Enables MQTT when set; Compose uses `mqtt://mqtt:1883` |
| `MQTT_TOPIC_PREFIX` | Default: `interlock` |
| Health | `mqtt`: `disabled`, `connecting` or `connected` |

#### Topics

| Direction | Topic | QoS | Payload |
|---|---|---:|---|
| In | `interlock/telemetry` | 1 | Same body as REST telemetry endpoint. |
| In | `interlock/controller/ack` | 1 | Same body as REST controller endpoint, including `delay_ms`. |
| Out | `interlock/telemetry/results` | 1 | Event ID, status and queue sizes, or status code and error. |
| Out | `interlock/controller/results` | 1 | Junction ID, result and status, or status code and error. |
| Out | `interlock/junctions/<id>/state` | 1 | Full junction view; retained. |
| Out | `interlock/junctions/<id>/audit` | 1 | Individual audit rows. |

QoS 1 permits repeated delivery, so transactional `event_id` deduplication ensures telemetry has an exactly-once effect for retained IDs. Messages enter each mailbox in arrival order; state topics are retained for late subscribers. The adapter reconnects with backoff (1–10 seconds), uses a persistent session and republishes states on connection. A broker outage does not make REST unavailable.

MQTT uses REST-style error codes and the same junction timeout (`503 JUNCTION_TIMEOUT`). Messages over 64 KB receive `PAYLOAD_TOO_LARGE`. An unexpected per-message error is logged without stopping the connection loop; connection-level failures trigger a reconnect.

#### Try MQTT

With the Compose stack running, subscribe in one terminal:

```bash
docker compose exec mqtt mosquitto_sub -v -t 'interlock/telemetry/results' -t 'interlock/junctions/A/state'
```

Publish a vehicle arrival from another terminal (use a fresh `event_id` for a new demonstration; repeat the same command to see deduplication):

```bash
docker compose exec mqtt mosquitto_pub -q 1 -t interlock/telemetry -m '{"event_id":"mqtt-1","junction_id":"A","direction":"WEST","event_type":"VEHICLE_ARRIVED","vehicle_id":"FL-9","vehicle_type":"FORKLIFT","sequence_no":1,"timestamp":"2026-12-07T10:00:00Z"}'
```

To send a controller reply, set the simulator to Manual and ensure a command is pending:

```bash
docker compose exec mqtt mosquitto_pub -q 1 -t interlock/controller/ack -m '{"junction_id":"A","result":"ACK"}'
```

The operator console updates for MQTT events just as it does for REST events. The bundled broker is unauthenticated and intended for local demonstration only.

## 2. Scheduling & State Machine

### Traffic Scoring

The scheduler ranks waiting phase groups using queue length, vehicle priority, waiting time and starvation protection.

```text
score(group) = 1.0 * vehicles_waiting
             + 2.0 * highest_priority_waiting
             + 0.2 * oldest_wait_seconds
             + 1000 if oldest_wait_seconds > starvation_s
```

| Vehicle type | Priority |
|---|---|
| Emergency | Preempts normal scheduling |
| Truck | 3 |
| Forklift | 2 |
| Employee vehicle | 1 |

Emergency vehicles are tracked separately in a FIFO queue and are not included in normal traffic scoring.

**Worked example:** NS has two forklifts waiting 10 seconds: `2 + 4 + 2 = 8`. EW has one truck waiting 30 seconds: `1 + 6 + 6 = 13`. Since `13 > 8 + 2`, EW wins once the minimum-green condition is satisfied.

| Parameter | Default |
|---|---:|
| Minimum green | 10 s |
| Maximum green | 40 s |
| Yellow | 5 s minimum |
| All-red | 2 s minimum |
| Starvation threshold | 90 s |
| Starvation bonus | 1000 |
| Switching hysteresis | 2 points |
| Controller ACK timeout | 3 s |
| Manual override | 60 s (maximum 300 s) |
| Emergency service cap | 120 s |
| Sequence-number memory | 300 s |

### Automatic Switching Rules

Evaluated every second while in `AUTOMATIC` mode on a stable green:

- If no other group is waiting, retain the current green.
- Before minimum green expires, retain the current green.
- At maximum green, switch to the highest-scoring waiting group, if one exists.
- Otherwise, switch only if another group's score exceeds the current score by more than 2.
- Break ties by score, longest wait, then group name. Record group scores in the audit log for traceability.

The starvation bonus favors long-waiting vehicles; it is not a hard wait-time guarantee under emergency preemption or controller faults.

### Signal Transition

```text
GREEN --> YELLOW (>= 5s) --> ALL_RED (>= 2s) --> GREEN (next group)
```

Normal operation never allows a direct `GREEN -> GREEN` transition. Clearance timers begin only after the controller confirms the corresponding command. Emergency and manual requests may bypass minimum green, but never shorten mandatory clearance intervals.

The system tracks **desired (commanded)** and **actual (confirmed)** signals separately. In the console, the ring represents the commanded color and the filled lamp represents the confirmed color; differences are marked as unconfirmed.

### Operating Modes

| Mode | Entry condition | Exit condition |
|---|---|---|
| `AUTOMATIC` | Normal operation or successful recovery | Manual request, emergency or fault |
| `MANUAL` | Accepted `MANUAL_GREEN_REQUEST` | Expiry, `RETURN_TO_AUTOMATIC`, emergency or fault |
| `EMERGENCY` | Emergency arrival or pending emergency after recovery | Emergency cleared or service cap reached; then serve next emergency or resume automatic mode |
| `DEGRADED` | NACK, ACK timeout, startup or restart recovery | Automatic completion of startup/reset recovery, or operator `RESET` after a controller fault |
| `FAIL_SAFE` | Controller OFFLINE or invariant violation | Operator `RESET` followed by successful recovery |

### Emergency and Manual Policies

- Emergency requests take precedence over manual overrides; superseded or cancelled overrides are audited.
- Conflicting emergencies are served first come, first served. The 120-second cap begins when an emergency is served, not when it arrives.
- An emergency arriving during clearance retargets the transition without shortening yellow or all-red. If a green command is already in flight, a new transition follows it.
- No emergency or manual request can grant green while the junction is in `DEGRADED` or `FAIL_SAFE`. Pending emergencies are retained for recovery.
- Outside a transition, the last accepted manual request wins. Requesting the same group again extends the override; conflicting requests during a transition receive 409.
- An invalid manual duration (non-positive or above the configured maximum) is rejected rather than silently capped.

### Safety Invariants

The domain checks the following after decisions:

- No two conflicting phase groups or crossing axes may be green at once.
- Green can be commanded only after confirmed all-red and the required clearance.
- Normal transitions enforce yellow of at least 5 seconds and all-red of at least 2 seconds.
- Actual signal changes require controller confirmation; unknown actual state is represented explicitly.
- Safe modes command only all-red and cannot be bypassed by emergency or manual requests.
- Operating mode and its associated override/emergency data must agree.
- A vehicle cannot appear in more than one queue, and queues remain consistent with the junction configuration.

Desired and actual signals are each represented as one `(stage, group)` pair. Custom phase groups may contain directions from only one axis. Both configuration validation and runtime invariants enforce the crossing-traffic restriction.

## 3. Crash Recovery Protocol

### Persistent State

| Table | Contents |
|---|---|
| `junctions` | Full state document: mode, queues, overrides, emergencies, pending command and version. |
| `telemetry_events` | Event IDs and payloads for persistent deduplication. |
| `audit_log` | Append-only events and decisions; modification and truncation are blocked by database triggers. |

State, telemetry deduplication and audit changes are committed atomically. Effects are executed only after the transaction commits. The audit history uses an indexed junction ID / descending ID and keyset pagination.

### Recovery Sequence

1. Load persisted junction state and validate its configuration. Invalid or unreadable junctions are quarantined individually.
2. Mark actual signals `UNKNOWN`; do not assume the physical lights match the stored state.
3. For normal restart recovery, enter `DEGRADED`, send a fresh `ALL_RED` command and wait for its ACK.
4. Hold confirmed all-red for the full `yellow_s + all_red_s` clearance (7 seconds by default), since a crash may have interrupted yellow.
5. Serve a pending emergency if present; otherwise select the highest-scoring group and resume automatic operation.

A persisted fault requiring operator intervention is not cleared simply by restarting. Controller-induced degradation and `FAIL_SAFE` require `RESET`; an ACK of the recovery command is required before green can be granted. A failed all-red command is not automatically retried indefinitely.

| Failure point | Recovery behavior |
|---|---|
| During GREEN | Resynchronize through all-red; preserve queues. |
| During YELLOW | Restart with the full clearance hold; the documented demo measured 8.70 s from yellow to the next green. |
| During ALL_RED | Reapply the full recovery hold. |
| After commit, before effects | Resynchronize with a fresh all-red command. |
| While waiting for ACK | Discard the old pending command and establish a new recovery command when recovery is allowed. |
| During MANUAL / EMERGENCY | Cancel manual override with an audit entry; retain emergencies for service after recovery. |

### Other Failure Scenarios

| Failure | Handling |
|---|---|
| NACK | Actual lamps remain known; enter degraded handling. |
| ACK timeout | Actual becomes `UNKNOWN`; late replies cannot confirm newer commands. |
| OFFLINE | Enter `FAIL_SAFE`; repeated OFFLINE reports are idempotent. |
| Lost timer | Watchdog processes overdue deadlines through the same safety-checked path after a one-second grace period (`WATCHDOG_FIRED`). |
| Database outage | Writes return 503, reads remain available from the cache, health returns 503 and signals hold their current state. Timer/controller messages are retried with backoff. |
| Corrupt or unsafe persisted junction | Quarantine that junction, report its reason in `/api/health`, and start other valid junctions. |
| MQTT broker unavailable | Reconnect with backoff; REST remains operational. |

In a documented database-outage test, yellow lasted approximately 7.7 seconds instead of 5 and the watchdog completed the cycle after storage recovered. A prolonged outage can hold the last green or yellow indefinitely. A real deployment therefore requires an independent PLC fallback and hardware conflict monitor.

## 4. Assumptions / Questions / Requirement Issues

### Requirement Interpretations

| Requirement or ambiguity | Adopted decision |
|---|---|
| Telemetry routing | Add `junction_id` and `direction` because the vehicle cannot otherwise be assigned to a queue. |
| Conflicting greens | North/south and east/west are conflicting axes. Opposite directions on the same axis may share a phase. |
| Clearance timings | Treat 5-second yellow and 2-second all-red as minimums, enforced on creation and startup. |
| Time measurement | Waiting time uses server receipt time; sensor timestamps must include a timezone. |
| Sequence ordering | `sequence_no` is monotonic per vehicle; older or equal sequences are ignored. |
| Delayed ACK | Supported through the simulator mode and per-reply `delay_ms` in the controller endpoint. |
| Operator identity | Require `operator_id` for every operator command; it is self-declared in the demo. |
| Optimistic UI updates | Do not display unconfirmed server state. Disable controls where necessary and show rejection reasons. |
| MQTT | Optional second transport using the same application and safety path as REST. |

### Telemetry, Validation and Idempotency

- A clear event for an unknown vehicle does not create a negative queue. A vehicle is cleared wherever it is queued, even if its exit direction differs.
- Repeated arrivals on the same approach retain the original waiting time; arrival on a different approach moves the vehicle and restarts its wait time.
- Telemetry is accepted in every operating mode. Clearing on confirmed red is recorded as `RED_LIGHT_VIOLATION` while still updating the queue to reflect reality.
- `event_id` is globally unique across junctions. Exact duplicates are harmless; reused IDs with different payloads return `409 EVENT_ID_CONFLICT`.
- `request_id` idempotency covers the active manual override. Reusing it for a different request returns `409 IDEMPOTENCY_KEY_REUSED`. Returning to automatic or resetting outside the applicable mode is a no-op.
- Domain validation rejects invalid directions, duplicates, negative sequence numbers, empty/non-printable IDs and oversized input. General IDs are limited to 128 printable characters; junction IDs to 1–64 characters matching `[A-Za-z0-9_-]`; reason text to 500 characters without NUL.
- Unknown JSON fields and timestamps without timezones are rejected. Rejected operator commands are audited; malformed telemetry is not stored to avoid flooding the immutable audit log.
- A 503 may indicate an unknown outcome. Retry telemetry using the same `event_id`, and manual commands using the same `request_id` subject to the active-override idempotency scope.

### Issues Identified and Resolved During Code Review

During the nine-step development process, I reviewed the implementation against the assessment requirements, investigated edge cases and took responsibility for resolving most of the issues identified. The following table summarizes the main corrections made during this review process.

| Area | Issue addressed / resolution |
|---|---|
| Domain configuration | Normalize direction enums, reject unknown/duplicate directions and mixed-axis phase groups. |
| Safety invariants | Enforce yellow duration, confirmed all-red, queue integrity, mode consistency and safe-mode recovery. Normal yellow may be skipped only to enter a safe mode. |
| Restart clearance | Use the full yellow-plus-all-red hold after recovery instead of just the normal all-red interval. |
| Scheduler and telemetry | Bound sequence-number memory to five minutes by default, reducing measured state size from about 78 KB to about 7 KB; validate telemetry in the domain and audit red-light crossings. |
| Emergency and manual controls | Retarget transitions immediately, audit reroutes and cancellations, reject conflicting reused request IDs and require an operator identity. |
| Transactions and recovery | Atomic deduplication, optimistic version checks, post-commit effects, retry failed internal messages and recover missing timers with a watchdog. |
| API reliability | Standardize validation errors as 400, distinguish invalid database values from storage outages, and preserve CORS headers for unexpected server errors. |
| Operator console | Bind ACK/NACK buttons to the displayed command ID, guard state versions, fix junction-ID form validation and isolate panel state when switching junctions. |
| RESET usability | Warn when the simulator's manual or delayed mode could prevent recovery; compare delay against the junction's actual ACK timeout. |
| Configuration recovery | Reject unsafe timing settings and quarantine corrupt/unsafe stored junctions independently. |
| MQTT reliability | Preserve arrival order, share REST timeout behavior, reconnect after failures and prevent one malformed or unexpected message from stopping the adapter. |

### Frontend and Deployment Decisions

- The selected junction is stored in the URL. Controls are disabled during pending requests or transitions where appropriate; 409 responses show the server's reason.
- SSE subscribes before taking a snapshot, skips older versions and uses bounded queues with resynchronization for slow clients. A new connection can accept the authoritative snapshot after a database reset.
- On SSE disconnection, show an offline banner, retain the last known state, poll every two seconds and refresh audit history after reconnection.
- Countdowns use `server_time` to account for clock skew. The browser simulator uses `Date.now()` for sequence numbers; real gateways should maintain their own counters.
- Simulator settings are in memory and reset to Auto ACK after a restart. Docker uses non-root service containers where configured, health checks and bounded shutdown handling.

### Trade-offs and Open Questions

| Current limitation | Production consideration |
|---|---|
| Single backend process owns all junctions | Partition junction ownership for horizontal scaling. |
| Fixed scoring weights | Decide whether each site needs configurable weights. |
| Unbounded telemetry event history | Establish a retention policy and its effect on duplicate detection. |
| Simulated PLC and assumed hardware conflict monitor | Confirm real PLC protocol, fail-safe behavior and independent hardware guarantees. |
| No authentication or authorization | Establish operator login, roles and authenticated audit identities. |
| Demo MQTT broker without security | Require TLS, authentication and per-topic ACLs. |
| Storage outages hold current lamps | Validate a real controller's fallback under prolonged connectivity/storage failures. |

Open requirements include site-specific clearance durations, expected junction counts and operator authentication. Emergency vehicles currently cannot receive green in safe modes; any proposed change requires a separate safety review.

## 5. Implementation Status & Next Steps

| Feature | Status |
|---|---|
| Safety invariants, clearance sequence, desired vs actual | Implemented |
| Telemetry validation, deduplication, ordering and priorities | Implemented |
| Dynamic scheduling and starvation protection | Implemented |
| Emergency preemption and manual override | Implemented |
| Per-junction actor and optimistic concurrency | Implemented |
| Controller ACK, NACK, OFFLINE and delayed replies | Implemented |
| PostgreSQL persistence, filterable append-only audit and junction creation | Implemented |
| Crash recovery, database outage handling, watchdog and quarantine | Implemented |
| React operator console, live signals, simulation, stress test and history filters | Implemented |
| MQTT transport (optional bonus) | Implemented and tested |
| Swagger / OpenAPI and Postman collection | Available |
| Production authentication and physical PLC integration | Not implemented |

### Next Steps

- Integrate the real PLC and independently validate the physical safety/fallback behavior.
- Add authentication, role-based authorization and token-derived operator identities.
- Secure MQTT using TLS, broker authentication and topic ACLs.
- Support multiple backend instances with explicit junction ownership.
- Introduce telemetry retention, configurable scheduler weights, metrics and operational alerts.

### Quick Start

**Prerequisites:** Docker and Docker Compose.

From the project root:

```bash
docker compose up -d --build
```

| Service | Address |
|---|---|
| Operator console | http://localhost:5173 |
| API documentation (Swagger) | http://localhost:8000/docs |
| Health check | http://localhost:8000/api/health |
| MQTT broker (demo) | `localhost:1883` |

Junction A (four-way, NS / EW) is created when the junctions table is empty. Additional junctions can be created from the console or API.

To stop the stack while preserving data:

```bash
docker compose down
```

To reset the demo completely (including persisted database data):

```bash
docker compose down -v
```

### Testing

#### Latest Recorded Verification

| Check | Result |
|---|---|
| Backend tests (pytest) | 803 passed |
| MQTT tests (included in backend total) | 11 passed, including 2 against a real broker |
| Frontend tests (Vitest) | 20/20 passed |
| TypeScript | Clean |
| Browser end-to-end (Playwright) | Full console flow passed in the recorded review |
| Docker / MQTT | Backend rebuilt, MQTT connected and a live message accepted |
| OpenAPI and Postman collection | Regeneration produced identical files |

#### Run the Tests

Backend (from project root):

```bash
docker compose up -d db
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

Frontend (from project root, in a separate terminal):

```bash
cd frontend
npm install
npx tsc -b
npm test
```

#### Verification Highlights

- Chaos fuzz tests check invariants across 600 randomized sequences, including timing, stale replies, queue integrity and audit coverage.
- Twenty concurrent manual requests against real PostgreSQL produce exactly one transition.
- Crash during yellow recovers through all-red; duplicate events remain detected after restart.
- Failure-injection and mutation tests verify that failed persistence does not send controller commands, stale ACKs cannot confirm newer commands, and unsafe configuration is rejected.
- The console stress-test panel demonstrates concurrent telemetry, manual commands, emergency preemption and duplicate handling.
- Live Docker checks cover database outage and recovery, controller timeouts and browser state synchronization. MQTT tests cover reconnect/error handling and arrival order with 30 consecutive events.

These are development and simulation results, not certification of a physical installation.

### Development & Project Structure

#### Run Locally Without Dockerized Application Services

After installing dependencies as above, use separate terminals from the project root:

```bash
# Terminal 1: database
docker compose up -d db

# Terminal 2: backend
cd backend && .venv/bin/uvicorn app.main:app --reload

# Terminal 3: frontend
cd frontend && npm run dev
```

MQTT is optional for local development; start the broker and configure `MQTT_URL` if needed.

```text
backend/
  app/
    api/                REST routes and schemas
    application/        Actors, runtime and services
    domain/             Engine, scheduler and invariants
    infrastructure/     Repositories, timers and controller simulator
    mqtt/               MQTT adapter
  tests/                Backend and integration tests
frontend/
  src/
    api/                API client
    hooks/              Data fetching and live updates
    lib/                Shared logic
    components/         Operator console components
docs/                   API documentation and collection
requests.http           API request examples
docker-compose.yml      Local service orchestration
README.md               Project documentation
```

## 6. AI / Tool Usage

I designed the system architecture, selected the technology stack, analyzed the assessment requirements and divided the implementation into nine development steps. Claude Code (Claude Opus) was used as the primary tool for writing the code and generating tests based on my plan.

After each step, I reviewed the generated code, investigated root causes and took responsibility for fixing most of the bugs identified during the review. Some of the key issues I worked on and resolved were:

- **Signal safety:** Enforced minimum yellow and all-red clearance times and prevented conflicting green signals in custom junctions.
- **Concurrency and recovery:** Addressed lost timers and stalled transitions by introducing watchdog recovery and retry handling.
- **Controller acknowledgments:** Prevented stale ACK/NACK responses from confirming a newer controller command.
- **Frontend consistency:** Prevented older SSE updates from overwriting newer state and added a RESET warning for incompatible simulator settings.
- **MQTT reliability:** Addressed message-handling failures and inconsistent timeout behavior between MQTT and REST.

The remaining technical corrections are summarized in Section 4. I followed an iterative, AI-assisted development workflow, verifying each stage before moving to the next. pytest, Vitest and Playwright were used for backend, frontend and end-to-end testing.
