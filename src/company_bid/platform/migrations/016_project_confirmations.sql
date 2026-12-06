-- Per-project confirmation checklist for pre-run setup and post-run $0 republish.
-- Strictly scoped to the project owner (superadmin read-only via project access rules).

CREATE TABLE project_confirmations (
    project_id opaque_id PRIMARY KEY REFERENCES projects ON DELETE CASCADE,
    owner_user_id opaque_id NOT NULL REFERENCES users,
    revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
    payload_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_by opaque_id REFERENCES users,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX project_confirmations_owner_idx
    ON project_confirmations (owner_user_id, updated_at DESC);
