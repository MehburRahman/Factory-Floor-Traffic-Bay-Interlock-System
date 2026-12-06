-- Idempotent: safe to run on every start-up.

CREATE TABLE IF NOT EXISTS junctions (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    config      JSONB NOT NULL,
    state       JSONB NOT NULL,            -- full JunctionState (without config)
    mode        TEXT NOT NULL,             -- duplicated from state for easy querying
    version     INTEGER NOT NULL DEFAULT 0,  -- optimistic concurrency: UPDATE ... WHERE version = $n
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Telemetry de-duplication: the PRIMARY KEY is the idempotency key. The row is inserted in the
-- SAME transaction as the state change it caused, so "seen" and "applied" can never disagree.
CREATE TABLE IF NOT EXISTS telemetry_events (
    event_id     TEXT PRIMARY KEY,
    junction_id  TEXT NOT NULL REFERENCES junctions(id),
    payload      JSONB NOT NULL,           -- compared on a repeat: same -> duplicate, different -> 409
    outcome      TEXT NOT NULL,            -- accepted / stale_ignored
    received_at  TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id           BIGSERIAL PRIMARY KEY,
    junction_id  TEXT NOT NULL REFERENCES junctions(id),
    ts           TIMESTAMPTZ NOT NULL,
    event_type   TEXT NOT NULL,
    direction    TEXT,
    mode         TEXT NOT NULL,            -- mode AFTER the event
    actor        TEXT NOT NULL,            -- system / scheduler / sensor / controller / operator id
    details      JSONB NOT NULL DEFAULT '{}'
);
-- History is read newest-first per junction and paged by id (keyset pagination, C6).
CREATE INDEX IF NOT EXISTS audit_junction_id_idx   ON audit_log (junction_id, id DESC);
CREATE INDEX IF NOT EXISTS audit_junction_type_idx ON audit_log (junction_id, event_type, id DESC);

-- Append-only, enforced by the database itself (not just by our code).
CREATE OR REPLACE FUNCTION audit_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only (% blocked)', TG_OP;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_no_update ON audit_log;
CREATE TRIGGER audit_no_update BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_immutable();

-- Row triggers do not fire for TRUNCATE, so it needs its own statement-level trigger (C6).
DROP TRIGGER IF EXISTS audit_no_truncate ON audit_log;
CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_immutable();
