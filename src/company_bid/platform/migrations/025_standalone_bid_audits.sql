-- Migration 025: Standalone Final Bid Audit Center (zero-library direct upload + intranet OCR proof & performance audit).
-- Strictly additive; preserves all existing project_final_audits invariants.

ALTER TABLE project_final_audits
    ADD COLUMN IF NOT EXISTS proof_audit_json jsonb
    CHECK (proof_audit_json IS NULL OR jsonb_typeof(proof_audit_json) = 'object');

CREATE TABLE IF NOT EXISTS standalone_audit_cases (
    case_id                 opaque_id PRIMARY KEY,
    owner_user_id           opaque_id NOT NULL REFERENCES users,
    title                   text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 220),
    tender_filename         text CHECK (tender_filename IS NULL OR char_length(tender_filename) BETWEEN 1 AND 260),
    tender_storage_key      text,
    tender_sha256           sha256_hex,
    tender_size_bytes       bigint CHECK (tender_size_bytes IS NULL OR tender_size_bytes > 0),
    tender_criteria_json    jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(tender_criteria_json) = 'object'),
    company_name_hint       text NOT NULL DEFAULT '' CHECK (char_length(company_name_hint) <= 160),
    ceiling_wan             numeric(14, 4),
    bid_deadline_date       date,
    archived                boolean NOT NULL DEFAULT false,
    created_at              timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at              timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS standalone_audit_cases_owner_updated_idx
    ON standalone_audit_cases (owner_user_id, updated_at DESC, created_at DESC);

CREATE TABLE IF NOT EXISTS standalone_bid_audits (
    audit_id                opaque_id PRIMARY KEY,
    case_id                 opaque_id NOT NULL REFERENCES standalone_audit_cases ON DELETE CASCADE,
    owner_user_id           opaque_id NOT NULL REFERENCES users,
    version_no              integer NOT NULL CHECK (version_no >= 1),
    uploaded_by             opaque_id NOT NULL REFERENCES users,
    original_filename       text NOT NULL CHECK (char_length(original_filename) BETWEEN 1 AND 260),
    source_storage_key      text NOT NULL,
    source_sha256           sha256_hex NOT NULL,
    source_size_bytes       bigint NOT NULL CHECK (source_size_bytes > 0),
    refreshed_docx_key      text,
    refreshed_docx_sha256   sha256_hex,
    refreshed_docx_bytes    bigint CHECK (refreshed_docx_bytes IS NULL OR refreshed_docx_bytes > 0),
    refreshed_pdf_key       text,
    refreshed_pdf_sha256    sha256_hex,
    refreshed_pdf_bytes     bigint CHECK (refreshed_pdf_bytes IS NULL OR refreshed_pdf_bytes > 0),
    wps_status              text NOT NULL DEFAULT 'skipped'
                            CHECK (wps_status IN ('refreshed', 'unavailable', 'failed', 'skipped')),
    wps_error_reason        text,
    page_count              integer CHECK (page_count IS NULL OR page_count >= 0),
    toc_entry_count         integer CHECK (toc_entry_count IS NULL OR toc_entry_count >= 0),
    overall_status          text NOT NULL CHECK (overall_status IN ('pass', 'warning', 'fail')),
    blocker_count           integer NOT NULL DEFAULT 0 CHECK (blocker_count >= 0),
    warning_count           integer NOT NULL DEFAULT 0 CHECK (warning_count >= 0),
    info_count              integer NOT NULL DEFAULT 0 CHECK (info_count >= 0),
    ceiling_wan             numeric(14, 4),
    bid_deadline_date       date,
    notes                   text NOT NULL DEFAULT '',
    report_json             jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(report_json) = 'object'),
    proof_audit_json        jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(proof_audit_json) = 'object'),
    ai_review_json          jsonb CHECK (ai_review_json IS NULL OR jsonb_typeof(ai_review_json) = 'object'),
    created_at              timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (case_id, version_no)
);

CREATE INDEX IF NOT EXISTS standalone_bid_audits_case_ver_idx
    ON standalone_bid_audits (case_id, version_no DESC, created_at DESC);

CREATE INDEX IF NOT EXISTS standalone_bid_audits_owner_created_idx
    ON standalone_bid_audits (owner_user_id, created_at DESC);
