-- Migration 024:
-- 1. Add nullable `ai_review_json` on `project_final_audits` to persist on-demand
--    AI semantic deep-review results separately from immutable deterministic checks.
-- 2. Add operational metadata columns on `users` (`display_name`, `last_login_at`,
--    `last_login_ip`, `updated_at`, `password_changed_at`) for admin user management.
-- 3. Add read indexes on `audit_events` (without altering its column list, keeping
--    strict compatibility with historical schema tests).

ALTER TABLE project_final_audits
    ADD COLUMN IF NOT EXISTS ai_review_json jsonb
    CHECK (ai_review_json IS NULL OR jsonb_typeof(ai_review_json) = 'object');

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS display_name text NOT NULL DEFAULT ''
    CHECK (char_length(display_name) <= 80);

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS last_login_at timestamptz;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS last_login_ip text;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT clock_timestamp();

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS password_changed_at timestamptz;

CREATE INDEX IF NOT EXISTS audit_events_created_idx
    ON audit_events (created_at DESC, event_id DESC);

CREATE INDEX IF NOT EXISTS audit_events_action_created_idx
    ON audit_events (action, created_at DESC, event_id DESC);

CREATE INDEX IF NOT EXISTS audit_events_actor_created_idx
    ON audit_events (actor_id, created_at DESC, event_id DESC);
