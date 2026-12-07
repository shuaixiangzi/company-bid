-- P1: Normalized company archive entities (SCD Type 2), comprehensive contract sub-items,
-- structured personnel certificates / continuous social security ranges, original documents
-- and lazy pages, once-verified OCR cache, incremental index outbox, and O(1) light snapshots.
-- Strictly additive; does not alter migrations 001..016 or drop existing tables.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        CREATE EXTENSION pg_trgm WITH SCHEMA company_bid_platform;
    END IF;
END $$;

-- 1. Normalized archive package master table (SCD Type 2 via catalog revision range).
CREATE TABLE archive_entities (
    version_id bigserial PRIMARY KEY,
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    group_key text CHECK (group_key IS NULL OR group_key ~ '^[a-z0-9][a-z0-9_-]{0,79}$'),
    category text NOT NULL CHECK (category IN (
        'business_license', 'qualification_certificate', 'personnel_social_security',
        'performance_contract', 'financial_audit', 'technical_reference', 'other'
    )),
    sub_type text CHECK (sub_type IS NULL OR char_length(sub_type) BETWEEN 1 AND 64),
    title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 240),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending_review', 'inactive')),
    verification_status text NOT NULL DEFAULT 'auto_indexed' CHECK (verification_status IN (
        'scanned_raw', 'auto_indexed', 'ai_extracted', 'human_verified', 'pending_review'
    )),
    summary_text text NOT NULL DEFAULT '',
    search_text text NOT NULL DEFAULT '',
    contract_code text,
    client_name text,
    sign_year integer CHECK (sign_year IS NULL OR sign_year BETWEEN 1950 AND 2100),
    amount_wan numeric(18, 6) CHECK (amount_wan IS NULL OR amount_wan >= 0),
    person_name text,
    employment_status text CHECK (employment_status IS NULL OR employment_status IN (
        'active', 'resigned', 'retired_rehire', 'external', 'unknown'
    )),
    dispatch_status text CHECK (dispatch_status IS NULL OR dispatch_status IN (
        'available', 'assigned', 'restricted', 'unknown'
    )),
    discipline_tags text[] NOT NULL DEFAULT '{}',
    structured_facts jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(structured_facts) = 'object'),
    evidence_flags_mask integer NOT NULL DEFAULT 0 CHECK (evidence_flags_mask >= 0),
    missing_flags text[] NOT NULL DEFAULT '{}',
    page_count integer NOT NULL DEFAULT 0 CHECK (page_count >= 0),
    valid_from date,
    valid_through date,
    from_rev bigint NOT NULL DEFAULT 0 CHECK (from_rev >= 0),
    to_rev bigint CHECK (to_rev IS NULL OR to_rev > from_rev),
    updated_by opaque_id REFERENCES users,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE UNIQUE INDEX archive_entities_current_uidx
    ON archive_entities (entity_id) WHERE to_rev IS NULL;
CREATE INDEX archive_entities_rev_idx
    ON archive_entities (entity_id, from_rev, to_rev);
CREATE INDEX archive_entities_snapshot_scan_idx
    ON archive_entities (from_rev, COALESCE(to_rev, 9223372036854775807), category, status);
CREATE INDEX archive_entities_current_filter_idx
    ON archive_entities (category, status, sign_year DESC NULLS LAST, amount_wan DESC NULLS LAST, entity_id)
    WHERE to_rev IS NULL;
CREATE INDEX archive_entities_current_updated_idx
    ON archive_entities (updated_at DESC, entity_id)
    WHERE to_rev IS NULL;
CREATE INDEX archive_entities_current_subtype_idx
    ON archive_entities (category, sub_type, status)
    WHERE to_rev IS NULL AND sub_type IS NOT NULL;
CREATE INDEX archive_entities_current_group_idx
    ON archive_entities (group_key, category)
    WHERE to_rev IS NULL AND group_key IS NOT NULL;
CREATE INDEX archive_entities_current_code_idx
    ON archive_entities (lower(contract_code))
    WHERE to_rev IS NULL AND contract_code IS NOT NULL;
CREATE INDEX archive_entities_current_person_idx
    ON archive_entities (person_name)
    WHERE to_rev IS NULL AND person_name IS NOT NULL;
CREATE INDEX archive_entities_current_validity_idx
    ON archive_entities (valid_through)
    WHERE to_rev IS NULL AND status = 'active' AND valid_through IS NOT NULL;
CREATE INDEX archive_entities_current_disciplines_gin
    ON archive_entities USING gin (discipline_tags)
    WHERE to_rev IS NULL;
CREATE INDEX archive_entities_current_missing_gin
    ON archive_entities USING gin (missing_flags)
    WHERE to_rev IS NULL;

-- 2. Comprehensive contract sub-items (1..N per performance_contract, SCD Type 2).
CREATE TABLE contract_sub_items (
    version_id bigserial PRIMARY KEY,
    sub_item_id text NOT NULL CHECK (char_length(sub_item_id) BETWEEN 1 AND 220),
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    position integer NOT NULL CHECK (position >= 1),
    discipline_tag text,
    title_or_summary text NOT NULL CHECK (char_length(title_or_summary) BETWEEN 1 AND 600),
    amount_wan numeric(18, 6) CHECK (amount_wan IS NULL OR amount_wan >= 0),
    key_params jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(key_params) = 'object'),
    source_pages integer[] NOT NULL DEFAULT '{}',
    source_quote text,
    from_rev bigint NOT NULL DEFAULT 0 CHECK (from_rev >= 0),
    to_rev bigint CHECK (to_rev IS NULL OR to_rev > from_rev),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE UNIQUE INDEX contract_sub_items_current_uidx
    ON contract_sub_items (sub_item_id) WHERE to_rev IS NULL;
CREATE INDEX contract_sub_items_entity_current_idx
    ON contract_sub_items (entity_id, position) WHERE to_rev IS NULL;
CREATE INDEX contract_sub_items_rev_idx
    ON contract_sub_items (entity_id, from_rev, to_rev);

-- 3. Personnel certificates (one row per certificate/evidence page).
CREATE TABLE personnel_certificates (
    cert_id text PRIMARY KEY CHECK (char_length(cert_id) BETWEEN 1 AND 200),
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    person_name text,
    cert_name text NOT NULL CHECK (char_length(cert_name) BETWEEN 1 AND 240),
    cert_level text,
    major text,
    cert_no text,
    issuer text,
    valid_from date,
    valid_through date,
    source_material_id opaque_id,
    source_pages integer[] NOT NULL DEFAULT '{}',
    verification_status text NOT NULL DEFAULT 'auto_indexed',
    is_active boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX personnel_certificates_entity_idx
    ON personnel_certificates (entity_id, is_active);
CREATE INDEX personnel_certificates_no_idx
    ON personnel_certificates (lower(cert_no))
    WHERE cert_no IS NOT NULL AND is_active;

-- 4. Personnel social security continuous coverage ranges (preserves history across new uploads).
CREATE TABLE personnel_social_security (
    record_id text PRIMARY KEY CHECK (char_length(record_id) BETWEEN 1 AND 200),
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    person_name text,
    employer_name text,
    coverage_range daterange NOT NULL CHECK (NOT isempty(coverage_range)),
    period_label text NOT NULL,
    source_material_id opaque_id,
    source_pages integer[] NOT NULL DEFAULT '{}',
    is_active boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX personnel_social_security_entity_idx
    ON personnel_social_security (entity_id, is_active);
CREATE INDEX personnel_social_security_range_gist
    ON personnel_social_security USING gist (coverage_range);

-- 5. Contract-to-personnel role linkage (PM / tech lead / safety officer + page citation).
CREATE TABLE contract_personnel_roles (
    role_id text PRIMARY KEY CHECK (char_length(role_id) BETWEEN 1 AND 220),
    contract_entity_id text NOT NULL CHECK (char_length(contract_entity_id) BETWEEN 1 AND 200),
    person_entity_id text,
    person_name text NOT NULL CHECK (char_length(person_name) BETWEEN 1 AND 80),
    role_name text NOT NULL CHECK (char_length(role_name) BETWEEN 1 AND 80),
    source_pages integer[] NOT NULL DEFAULT '{}',
    source_quote text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX contract_personnel_roles_contract_idx
    ON contract_personnel_roles (contract_entity_id);
CREATE INDEX contract_personnel_roles_person_idx
    ON contract_personnel_roles (person_name);

-- 6. Original archive documents & lazy page records (keeps original PDF/DOCX/images + native text).
CREATE TABLE archive_documents (
    document_id text PRIMARY KEY CHECK (char_length(document_id) BETWEEN 1 AND 200),
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    material_id opaque_id,
    material_version integer CHECK (material_version IS NULL OR material_version >= 1),
    artifact_id opaque_id REFERENCES artifacts,
    original_filename text NOT NULL,
    file_format text NOT NULL CHECK (file_format IN ('pdf', 'docx', 'xlsx', 'png', 'jpeg')),
    sha256 sha256_hex NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    storage_path text NOT NULL,
    page_count integer NOT NULL DEFAULT 1 CHECK (page_count >= 1),
    doc_purpose text NOT NULL DEFAULT 'archive_original' CHECK (doc_purpose IN (
        'archive_original', 'export_template', 'technical_reference'
    )),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending_review', 'inactive')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX archive_documents_entity_idx
    ON archive_documents (entity_id, status, document_id);
CREATE INDEX archive_documents_sha_idx
    ON archive_documents (sha256);
CREATE INDEX archive_documents_material_idx
    ON archive_documents (material_id, material_version DESC)
    WHERE material_id IS NOT NULL;

CREATE TABLE archive_pages (
    page_id text PRIMARY KEY CHECK (char_length(page_id) BETWEEN 1 AND 220),
    document_id text NOT NULL REFERENCES archive_documents ON DELETE CASCADE,
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    material_id opaque_id,
    material_version integer,
    page_no integer NOT NULL CHECK (page_no >= 1),
    page_role text NOT NULL DEFAULT '',
    native_text text NOT NULL DEFAULT '',
    image_sha256 sha256_hex,
    width integer CHECK (width IS NULL OR width > 0),
    height integer CHECK (height IS NULL OR height > 0),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending_review', 'inactive')),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (document_id, page_no)
);

CREATE INDEX archive_pages_entity_idx
    ON archive_pages (entity_id, status, page_no, page_id);
CREATE INDEX archive_pages_image_sha_idx
    ON archive_pages (image_sha256) WHERE image_sha256 IS NOT NULL;

-- 7. Once-verified OCR transcription cache (eliminates repeated PNG + SQLite ledger reads).
CREATE TABLE archive_page_ocr (
    image_sha256 sha256_hex PRIMARY KEY,
    mode text NOT NULL CHECK (mode IN ('deepseek', 'offline', 'tender_reuse')),
    engine_fingerprint text NOT NULL,
    call_id text NOT NULL,
    request_sha256 sha256_hex,
    response_sha256 sha256_hex,
    text_sha256 sha256_hex NOT NULL,
    cleaned_text text NOT NULL,
    char_count integer NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 8. Asynchronous dirty-entity incremental indexing outbox.
CREATE TABLE archive_index_outbox (
    outbox_id bigserial PRIMARY KEY,
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    reason text NOT NULL DEFAULT 'entity_updated',
    catalog_revision bigint NOT NULL DEFAULT 0,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    processed_at timestamptz
);

CREATE UNIQUE INDEX archive_index_outbox_pending_uidx
    ON archive_index_outbox (entity_id) WHERE status = 'pending';
CREATE INDEX archive_index_outbox_queue_idx
    ON archive_index_outbox (status, outbox_id) WHERE status IN ('pending', 'failed');

-- 9. O(1) lightweight per-run archive revision snapshots & cited-evidence locks.
CREATE TABLE run_archive_revisions (
    run_id opaque_id PRIMARY KEY REFERENCES generation_runs ON DELETE CASCADE,
    project_id opaque_id NOT NULL REFERENCES projects ON DELETE CASCADE,
    frozen_catalog_revision bigint NOT NULL CHECK (frozen_catalog_revision >= 0),
    profile_revision bigint NOT NULL CHECK (profile_revision >= 0),
    snapshot_mode text NOT NULL DEFAULT 'light' CHECK (snapshot_mode IN ('light', 'full')),
    entity_count integer NOT NULL DEFAULT 0 CHECK (entity_count >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX run_archive_revisions_project_idx
    ON run_archive_revisions (project_id, created_at DESC);

CREATE TABLE run_cited_evidences (
    run_id opaque_id NOT NULL REFERENCES generation_runs ON DELETE CASCADE,
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    material_id opaque_id,
    material_version integer,
    artifact_id opaque_id REFERENCES artifacts,
    sha256 sha256_hex NOT NULL,
    usage_role text NOT NULL DEFAULT 'cited' CHECK (usage_role IN (
        'cited', 'embedded_word', 'ocr_read', 'exported_zip', 'profile_fact'
    )),
    page_no integer CHECK (page_no IS NULL OR page_no >= 1),
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, entity_id, sha256, usage_role)
);

CREATE INDEX run_cited_evidences_entity_idx
    ON run_cited_evidences (entity_id);

-- 10. Trigram GIN indexes (schema-qualified dynamically so pre-existing pg_trgm in public works too).
DO $$
DECLARE
    trgm_schema text;
BEGIN
    SELECT n.nspname INTO trgm_schema
      FROM pg_extension e
      JOIN pg_namespace n ON n.oid = e.extnamespace
     WHERE e.extname = 'pg_trgm';
    IF trgm_schema IS NOT NULL THEN
        EXECUTE format(
            'CREATE INDEX archive_entities_search_trgm_gin ON archive_entities USING gin (search_text %I.gin_trgm_ops) WHERE to_rev IS NULL',
            trgm_schema
        );
        EXECUTE format(
            'CREATE INDEX contract_sub_items_summary_trgm_gin ON contract_sub_items USING gin (title_or_summary %I.gin_trgm_ops) WHERE to_rev IS NULL',
            trgm_schema
        );
    END IF;
END $$;
