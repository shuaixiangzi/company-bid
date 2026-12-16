-- Migration 026: Tender Rapid Unpack & Division-of-Labor Workbench (`/app/tender-unpack`).
-- Strictly additive; integrates cleanly with Standalone Final Bid Audit via handoff.

CREATE TABLE IF NOT EXISTS tender_unpack_records (
    unpack_id           opaque_id PRIMARY KEY,
    owner_user_id       opaque_id NOT NULL REFERENCES users,
    title               text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 220),
    project_name        text NOT NULL DEFAULT '' CHECK (char_length(project_name) <= 240),
    tender_code         text CHECK (tender_code IS NULL OR char_length(tender_code) <= 100),
    ceiling_wan         numeric(14, 4),
    bid_deadline_date   date,
    announcement_date   date,
    primary_filename    text NOT NULL CHECK (char_length(primary_filename) BETWEEN 1 AND 260),
    tender_files_json   jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(tender_files_json) = 'array'),
    result_json         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(result_json) = 'object'),
    archived            boolean NOT NULL DEFAULT false,
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at          timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS tender_unpack_records_owner_updated_idx
    ON tender_unpack_records (owner_user_id, updated_at DESC, created_at DESC);
