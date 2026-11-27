CREATE DOMAIN opaque_id AS text CHECK (VALUE ~ '^[0-9a-f]{32}$');
CREATE DOMAIN sha256_hex AS text CHECK (VALUE ~ '^[0-9a-f]{64}$');

CREATE TABLE users (
    user_id opaque_id PRIMARY KEY,
    username text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('member', 'superadmin')),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE projects (
    project_id opaque_id PRIMARY KEY,
    owner_user_id opaque_id NOT NULL REFERENCES users,
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX projects_owner ON projects (owner_user_id, created_at, project_id);

CREATE TABLE artifacts (
    artifact_id opaque_id PRIMARY KEY,
    project_id opaque_id REFERENCES projects,
    run_id opaque_id,
    kind text NOT NULL CHECK (kind IN ('company_profile', 'public_material', 'project_input',
                                      'initial_input', 'executor_state', 'checkpoint', 'unit_input',
                                      'capture', 'result')),
    path text NOT NULL UNIQUE,
    sha256 sha256_hex NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    media_type text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (artifact_id, kind),
    UNIQUE (project_id, artifact_id, kind),
    UNIQUE (project_id, run_id, artifact_id, kind),
    CHECK ((kind IN ('company_profile', 'public_material') AND project_id IS NULL AND run_id IS NULL)
           OR (kind = 'project_input' AND project_id IS NOT NULL AND run_id IS NULL)
           OR (kind IN ('initial_input', 'executor_state', 'checkpoint', 'unit_input', 'capture', 'result')
               AND project_id IS NOT NULL AND run_id IS NOT NULL))
);
CREATE INDEX artifacts_run_kind ON artifacts (project_id, run_id, kind);

CREATE TABLE company_profile (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    profile_artifact_id opaque_id,
    artifact_kind text GENERATED ALWAYS AS ('company_profile') STORED,
    FOREIGN KEY (profile_artifact_id, artifact_kind) REFERENCES artifacts (artifact_id, kind)
);
INSERT INTO company_profile DEFAULT VALUES;

CREATE TABLE company_material_versions (
    material_id opaque_id NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    company_singleton boolean NOT NULL DEFAULT true REFERENCES company_profile CHECK (company_singleton),
    artifact_id opaque_id NOT NULL,
    artifact_kind text GENERATED ALWAYS AS ('public_material') STORED,
    availability text NOT NULL CHECK (availability IN ('active', 'inactive', 'pending_review')),
    valid_from date,
    valid_through date,
    created_by opaque_id NOT NULL REFERENCES users,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (material_id, version),
    FOREIGN KEY (artifact_id, artifact_kind) REFERENCES artifacts (artifact_id, kind),
    CHECK (valid_from <= valid_through)
);

CREATE TABLE project_inputs (
    project_id opaque_id NOT NULL REFERENCES projects,
    input_id opaque_id NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    purpose text NOT NULL CHECK (purpose IN ('tender', 'supplement')),
    artifact_id opaque_id NOT NULL,
    artifact_kind text GENERATED ALWAYS AS ('project_input') STORED,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, input_id, version),
    FOREIGN KEY (project_id, artifact_id, artifact_kind) REFERENCES artifacts (project_id, artifact_id, kind)
);

CREATE TABLE generation_runs (
    run_id opaque_id PRIMARY KEY,
    project_id opaque_id NOT NULL REFERENCES projects,
    parent_run_id opaque_id,
    fork_from_node text,
    initial_input_artifact_id opaque_id NOT NULL,
    input_kind text GENERATED ALWAYS AS ('initial_input') STORED,
    initial_input_hash sha256_hex NOT NULL,
    config_hash sha256_hex NOT NULL,
    node_manifest jsonb NOT NULL CHECK (jsonb_typeof(node_manifest) = 'array' AND jsonb_array_length(node_manifest) > 0),
    trace_id opaque_id,
    span_id text CHECK (span_id ~ '^[0-9a-f]{16}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, run_id),
    FOREIGN KEY (project_id, parent_run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (project_id, run_id, initial_input_artifact_id, input_kind)
        REFERENCES artifacts (project_id, run_id, artifact_id, kind),
    CHECK ((parent_run_id IS NULL) = (fork_from_node IS NULL) AND parent_run_id IS DISTINCT FROM run_id),
    CHECK ((trace_id IS NULL) = (span_id IS NULL))
);
CREATE INDEX generation_runs_by_project ON generation_runs (project_id, created_at, run_id);
ALTER TABLE artifacts ADD FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id)
    DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE jobs (
    job_id opaque_id PRIMARY KEY,
    project_id opaque_id NOT NULL,
    run_id opaque_id NOT NULL UNIQUE,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'retry_wait', 'paused_debug',
                                           'succeeded', 'failed', 'cancelled')),
    cursor integer NOT NULL CHECK (cursor >= 0),
    state_revision bigint NOT NULL CHECK (state_revision >= 0),
    state_artifact_id opaque_id NOT NULL,
    state_kind text GENERATED ALWAYS AS ('executor_state') STORED,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    fencing_token bigint NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    auto_retry_count integer NOT NULL DEFAULT 0 CHECK (auto_retry_count >= 0),
    pause_after text,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    worker_id text,
    lease_expires_at timestamptz,
    cancel_requested_at timestamptz,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (project_id, run_id, state_artifact_id, state_kind)
        REFERENCES artifacts (project_id, run_id, artifact_id, kind),
    CHECK ((status = 'running' AND worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)
           OR (status <> 'running' AND worker_id IS NULL AND lease_expires_at IS NULL)),
    CHECK ((status = 'cancelled' AND cancel_requested_at IS NOT NULL) OR status = 'running' OR cancel_requested_at IS NULL)
);
CREATE INDEX jobs_pending ON jobs (available_at, created_at, job_id) WHERE status IN ('queued', 'retry_wait');
CREATE INDEX jobs_expired ON jobs (lease_expires_at, created_at, job_id) WHERE status = 'running';

CREATE TABLE job_attempts (
    run_id opaque_id NOT NULL REFERENCES jobs (run_id),
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    worker_id text NOT NULL,
    executor_attempt_id opaque_id,
    status text NOT NULL CHECK (status IN ('running', 'lease_expired', 'paused_debug',
                                          'succeeded', 'failed', 'retry_wait', 'cancelled')),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at timestamptz,
    trace_id opaque_id,
    span_id text CHECK (span_id ~ '^[0-9a-f]{16}$'),
    trace_status text CHECK (trace_status IN ('partial', 'captured', 'write_failed')),
    error_code text,
    PRIMARY KEY (run_id, fencing_token),
    UNIQUE (run_id, executor_attempt_id),
    CHECK ((status = 'running') = (ended_at IS NULL))
);

CREATE TABLE node_attempts (
    run_id opaque_id NOT NULL,
    attempt_id opaque_id NOT NULL,
    fencing_token bigint NOT NULL,
    node_key text NOT NULL,
    node_version text NOT NULL,
    parent_node_attempt_id opaque_id,
    unit_id text,
    status text NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'interrupted')),
    started_at timestamptz NOT NULL,
    ended_at timestamptz,
    duration_ms double precision CHECK (duration_ms >= 0),
    input_hash sha256_hex NOT NULL,
    output_hash sha256_hex,
    trace_id opaque_id,
    span_id text CHECK (span_id ~ '^[0-9a-f]{16}$'),
    error_code text,
    PRIMARY KEY (run_id, attempt_id),
    FOREIGN KEY (run_id, fencing_token) REFERENCES job_attempts (run_id, fencing_token),
    FOREIGN KEY (run_id, parent_node_attempt_id) REFERENCES node_attempts (run_id, attempt_id),
    CHECK ((unit_id IS NULL) = (parent_node_attempt_id IS NULL)),
    CHECK ((status = 'running') = (ended_at IS NULL))
);

CREATE TABLE node_checkpoints (
    project_id opaque_id NOT NULL,
    run_id opaque_id NOT NULL,
    node_key text NOT NULL,
    node_index integer NOT NULL CHECK (node_index >= 0),
    node_version text NOT NULL,
    input_hash sha256_hex NOT NULL,
    output_hash sha256_hex NOT NULL,
    artifact_run_id opaque_id NOT NULL,
    artifact_id opaque_id NOT NULL,
    artifact_kind text GENERATED ALWAYS AS ('checkpoint') STORED,
    reused_from_run_id opaque_id,
    trace_id opaque_id,
    span_id text CHECK (span_id ~ '^[0-9a-f]{16}$'),
    PRIMARY KEY (run_id, node_key),
    UNIQUE (run_id, node_index),
    FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (project_id, reused_from_run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (project_id, artifact_run_id, artifact_id, artifact_kind)
        REFERENCES artifacts (project_id, run_id, artifact_id, kind),
    CHECK ((artifact_run_id = run_id) = (reused_from_run_id IS NULL))
);

CREATE TABLE provider_call_attempts (
    run_id opaque_id NOT NULL,
    call_id text NOT NULL,
    call_attempt integer NOT NULL CHECK (call_attempt > 0),
    node_attempt_id opaque_id NOT NULL,
    unit_attempt_id opaque_id,
    reserved_at timestamptz NOT NULL,
    estimated_upper_usd numeric NOT NULL CHECK (estimated_upper_usd >= 0),
    settlement_status text NOT NULL CHECK (settlement_status IN ('reserved_unknown_actual_cost', 'known_usage_cost_estimate')),
    known_usage_cost_estimate_usd numeric CHECK (known_usage_cost_estimate_usd >= 0),
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    total_tokens bigint CHECK (total_tokens = input_tokens + output_tokens),
    response_sha256 sha256_hex,
    PRIMARY KEY (run_id, call_id, call_attempt),
    FOREIGN KEY (run_id, node_attempt_id) REFERENCES node_attempts (run_id, attempt_id),
    FOREIGN KEY (run_id, unit_attempt_id) REFERENCES node_attempts (run_id, attempt_id)
);

CREATE TABLE run_results (
    project_id opaque_id NOT NULL,
    run_id opaque_id NOT NULL,
    role text NOT NULL CHECK (role IN ('bid_docx', 'issues_docx', 'review_appendix_docx')),
    artifact_id opaque_id NOT NULL,
    artifact_kind text GENERATED ALWAYS AS ('result') STORED,
    PRIMARY KEY (run_id, role),
    FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (project_id, run_id, artifact_id, artifact_kind)
        REFERENCES artifacts (project_id, run_id, artifact_id, kind)
);

CREATE TABLE command_keys (
    actor_id opaque_id NOT NULL REFERENCES users,
    project_id opaque_id NOT NULL REFERENCES projects,
    key_hash sha256_hex NOT NULL,
    request_hash sha256_hex NOT NULL,
    result_run_id opaque_id NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (actor_id, project_id, key_hash),
    FOREIGN KEY (project_id, result_run_id) REFERENCES generation_runs (project_id, run_id)
);

CREATE TABLE audit_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id opaque_id REFERENCES users,
    project_id opaque_id,
    run_id opaque_id,
    action text NOT NULL,
    fencing_token bigint,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id),
    CHECK (run_id IS NULL OR project_id IS NOT NULL)
);
CREATE INDEX audit_events_run ON audit_events (run_id, event_id);
