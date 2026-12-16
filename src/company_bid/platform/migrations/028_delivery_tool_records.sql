-- Persistent history & downloadable artifact index for Last-Mile Delivery Toolbox (/app/tools)

CREATE TABLE IF NOT EXISTS delivery_tool_records (
    record_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(user_id),
    tool_type TEXT NOT NULL CHECK (tool_type IN ('dual_compare', 'wps_deliver', 'compress')),
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed' CHECK (status IN ('completed', 'failed')),
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    result_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    outputs_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_delivery_tool_records_owner_created
    ON delivery_tool_records (owner_user_id, created_at DESC)
    WHERE NOT archived;
