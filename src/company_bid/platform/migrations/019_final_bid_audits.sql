-- V1: Pre-submission final bid upload audit (deterministic checks + WPS refresh/PDF export + draft diff).
-- Strictly additive; stores immutable uploaded/refreshed files under controlled LocalStore paths.

CREATE TABLE project_final_audits (
    audit_id                opaque_id PRIMARY KEY,
    project_id              opaque_id NOT NULL REFERENCES projects ON DELETE CASCADE,
    owner_user_id           opaque_id NOT NULL REFERENCES users,
    source_run_id           opaque_id,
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
    diff_summary_json       jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(diff_summary_json) = 'object'),
    created_at              timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, version_no),
    FOREIGN KEY (project_id, source_run_id) REFERENCES generation_runs (project_id, run_id)
);

CREATE INDEX project_final_audits_project_created_idx
    ON project_final_audits (project_id, version_no DESC, created_at DESC);

CREATE INDEX project_final_audits_owner_created_idx
    ON project_final_audits (owner_user_id, created_at DESC);
