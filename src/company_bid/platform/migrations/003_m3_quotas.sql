CREATE TABLE platform_quota_limits (
    kind text PRIMARY KEY CHECK (kind IN ('active_run', 'model', 'ocr', 'render')),
    capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 256)
);
INSERT INTO platform_quota_limits VALUES ('active_run', 3), ('model', 2), ('ocr', 1), ('render', 1);

CREATE TABLE work_slot_waiters (
    ticket bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL REFERENCES platform_quota_limits CHECK (kind <> 'active_run'),
    run_id opaque_id,
    fencing_token bigint,
    pid integer NOT NULL,
    backend_start timestamptz NOT NULL,
    FOREIGN KEY (run_id, fencing_token) REFERENCES job_attempts,
    CHECK ((run_id IS NULL) = (fencing_token IS NULL))
);
CREATE INDEX work_slot_waiters_queue ON work_slot_waiters (kind, ticket);
CREATE INDEX work_slot_waiters_run ON work_slot_waiters (run_id, fencing_token, ticket);

ALTER TABLE generation_runs
    ADD COLUMN platform_budget jsonb CHECK (platform_budget IS NULL OR jsonb_typeof(platform_budget) = 'object'),
    ADD COLUMN platform_pre_writing boolean NOT NULL DEFAULT false;

ALTER TABLE provider_call_attempts
    ADD COLUMN call_kind text NOT NULL DEFAULT 'model' CHECK (call_kind IN ('model', 'ocr')),
    ADD COLUMN simulated boolean,
    ADD COLUMN transport_started_at timestamptz,
    ADD COLUMN transport_finished_at timestamptz,
    ADD COLUMN transport_status text CHECK (transport_status IN ('response_received', 'transport_failed')),
    ADD CHECK ((transport_started_at IS NULL) = (simulated IS NULL)),
    ADD CHECK ((transport_finished_at IS NULL) = (transport_status IS NULL)),
    ADD CHECK (transport_finished_at >= transport_started_at);
