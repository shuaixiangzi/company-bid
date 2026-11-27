CREATE TABLE standalone_ocr_dispatches (
    call_id text PRIMARY KEY CHECK (call_id ~ '^[0-9a-f]{32}$'),
    estimated_upper_usd numeric NOT NULL CHECK (estimated_upper_usd > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
