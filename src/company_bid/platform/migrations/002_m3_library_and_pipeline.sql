-- M3 company-library and project inputs. M2 history keeps its original references.
CREATE TABLE company_profile_revisions (
    revision bigint PRIMARY KEY CHECK (revision > 0),
    artifact_id opaque_id NOT NULL,
    artifact_kind text GENERATED ALWAYS AS ('company_profile') STORED,
    updated_by opaque_id NOT NULL REFERENCES users,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (revision, artifact_id),
    FOREIGN KEY (artifact_id, artifact_kind) REFERENCES artifacts (artifact_id, kind)
);

ALTER TABLE company_material_versions
    ADD COLUMN title text NOT NULL DEFAULT '待核资料' CHECK (char_length(title) BETWEEN 1 AND 200),
    ADD COLUMN category text NOT NULL DEFAULT 'other' CHECK (category IN
        ('business_license', 'qualification_certificate', 'personnel_social_security',
         'performance_contract', 'financial_audit', 'technical_reference', 'other')),
    ADD COLUMN tags text[] NOT NULL DEFAULT '{}',
    ADD COLUMN original_filename text,
    ADD COLUMN file_format text CHECK (file_format IN ('pdf', 'docx', 'xlsx', 'png', 'jpeg')),
    ADD COLUMN selection jsonb,
    ADD COLUMN source_metadata jsonb NOT NULL DEFAULT '{}',
    ADD UNIQUE (material_id, version, artifact_id);

ALTER TABLE projects ADD CONSTRAINT project_owner_identity UNIQUE (project_id, owner_user_id);
ALTER TABLE project_inputs
    ADD COLUMN owner_user_id opaque_id,
    ADD COLUMN original_filename text,
    ADD COLUMN file_format text CHECK (file_format IN ('pdf', 'docx', 'xlsx', 'png', 'jpeg')),
    ADD UNIQUE (project_id, input_id, version, artifact_id),
    ADD CONSTRAINT same_owner_project_input FOREIGN KEY (project_id, owner_user_id)
        REFERENCES projects (project_id, owner_user_id);
UPDATE project_inputs AS p SET owner_user_id = projects.owner_user_id
    FROM projects WHERE projects.project_id = p.project_id;
ALTER TABLE project_inputs ALTER COLUMN owner_user_id SET NOT NULL;

CREATE TABLE material_ingest_jobs (
    ingest_id opaque_id PRIMARY KEY,
    material_id opaque_id NOT NULL,
    material_version integer NOT NULL,
    requested_by opaque_id NOT NULL REFERENCES users,
    reader_version text NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN
        ('queued', 'running', 'succeeded', 'failed')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at timestamptz,
    finished_at timestamptz,
    worker_id text,
    lease_expires_at timestamptz,
    trace_id opaque_id NOT NULL,
    reused_from_ingest_id opaque_id REFERENCES material_ingest_jobs,
    result_artifact_id opaque_id,
    result_kind text GENERATED ALWAYS AS ('public_material') STORED,
    error_code text CHECK (error_code ~ '^[A-Z][A-Z0-9_]{0,79}$'),
    FOREIGN KEY (material_id, material_version) REFERENCES company_material_versions (material_id, version),
    FOREIGN KEY (result_artifact_id, result_kind) REFERENCES artifacts (artifact_id, kind),
    CHECK ((status = 'running') = (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
    CHECK ((status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK (status <> 'succeeded' OR result_artifact_id IS NOT NULL),
    UNIQUE (material_id, material_version, ingest_id, result_artifact_id)
);
CREATE UNIQUE INDEX material_ingest_in_flight ON material_ingest_jobs (material_id, material_version)
    WHERE status IN ('queued', 'running');
CREATE INDEX material_ingest_queue ON material_ingest_jobs (status, created_at, ingest_id);

CREATE TABLE run_company_snapshots (
    project_id opaque_id NOT NULL,
    run_id opaque_id PRIMARY KEY,
    profile_revision bigint NOT NULL CHECK (profile_revision >= 0),
    verified_profile_revision bigint GENERATED ALWAYS AS (NULLIF(profile_revision, 0)) STORED,
    profile_artifact_id opaque_id NOT NULL,
    profile_kind text GENERATED ALWAYS AS ('company_profile') STORED,
    FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (profile_artifact_id, profile_kind) REFERENCES artifacts (artifact_id, kind),
    FOREIGN KEY (verified_profile_revision, profile_artifact_id)
        REFERENCES company_profile_revisions (revision, artifact_id)
);

CREATE TABLE run_company_materials (
    run_id opaque_id NOT NULL REFERENCES run_company_snapshots,
    material_id opaque_id NOT NULL,
    material_version integer NOT NULL,
    artifact_id opaque_id NOT NULL,
    ingest_id opaque_id,
    ingest_artifact_id opaque_id,
    PRIMARY KEY (run_id, material_id),
    FOREIGN KEY (material_id, material_version, artifact_id)
        REFERENCES company_material_versions (material_id, version, artifact_id),
    FOREIGN KEY (material_id, material_version, ingest_id, ingest_artifact_id)
        REFERENCES material_ingest_jobs (material_id, material_version, ingest_id, result_artifact_id),
    CHECK ((ingest_id IS NULL) = (ingest_artifact_id IS NULL))
);

CREATE TABLE run_project_inputs (
    project_id opaque_id NOT NULL,
    run_id opaque_id NOT NULL,
    input_id opaque_id NOT NULL,
    input_version integer NOT NULL,
    artifact_id opaque_id NOT NULL,
    PRIMARY KEY (run_id, input_id),
    FOREIGN KEY (project_id, run_id) REFERENCES generation_runs (project_id, run_id),
    FOREIGN KEY (project_id, input_id, input_version, artifact_id)
        REFERENCES project_inputs (project_id, input_id, version, artifact_id)
);

CREATE TABLE company_snapshot_imports (
    origin_key sha256_hex PRIMARY KEY,
    source_sha256 sha256_hex NOT NULL,
    material_id opaque_id NOT NULL,
    material_version integer NOT NULL,
    FOREIGN KEY (material_id, material_version) REFERENCES company_material_versions (material_id, version)
);
