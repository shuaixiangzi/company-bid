-- Migration 027: Async background execution status & live progress persistence for Tender Rapid Unpack.
-- Strictly additive; existing completed records automatically default to status = 'completed'.

ALTER TABLE tender_unpack_records
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'completed'
        CHECK (status IN ('running', 'completed', 'failed')),
    ADD COLUMN IF NOT EXISTS progress_id text,
    ADD COLUMN IF NOT EXISTS error_message text;
