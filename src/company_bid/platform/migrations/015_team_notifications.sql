-- In-app team-wide notifications for sensitive shared company archive mutations.
-- Per-user read markers live in team_notification_reads so history stays compact
-- and newly added members can inspect recent changes.

CREATE TABLE team_notifications (
    notification_id opaque_id PRIMARY KEY,
    event_type text NOT NULL,
    severity text NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warning', 'high')),
    title text NOT NULL,
    summary text NOT NULL,
    changes_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    target_kind text NOT NULL DEFAULT 'company_archive',
    target_key text,
    actor_user_id opaque_id REFERENCES users,
    actor_username text NOT NULL,
    source_channel text NOT NULL DEFAULT 'web' CHECK (source_channel IN ('web', 'assistant', 'system')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX team_notifications_created_idx
    ON team_notifications (created_at DESC, notification_id);

CREATE TABLE team_notification_reads (
    user_id opaque_id NOT NULL REFERENCES users ON DELETE CASCADE,
    notification_id opaque_id NOT NULL REFERENCES team_notifications ON DELETE CASCADE,
    read_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (user_id, notification_id)
);

CREATE INDEX team_notification_reads_user_idx
    ON team_notification_reads (user_id, read_at DESC);

ALTER TABLE archive_assistant_exports
    DROP CONSTRAINT IF EXISTS archive_assistant_exports_mode_check,
    ADD CONSTRAINT archive_assistant_exports_mode_check CHECK (mode IN ('default', 'template', 'zip'));
