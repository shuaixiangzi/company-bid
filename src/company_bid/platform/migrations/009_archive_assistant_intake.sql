CREATE TABLE company_assistant_intake_commits (
    session_id opaque_id PRIMARY KEY,
    actor_id opaque_id NOT NULL REFERENCES users,
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt) = 'object')
);
