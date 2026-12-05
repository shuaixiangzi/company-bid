CREATE TABLE company_archive_embeddings (
    group_id text NOT NULL CHECK (group_id ~ '^library-(group|image)-[a-z0-9_-]{1,160}$'),
    model_id text NOT NULL,
    content_sha256 sha256_hex NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions BETWEEN 64 AND 4096),
    vector_f32 bytea NOT NULL CHECK (octet_length(vector_f32) = dimensions * 4),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (group_id, model_id)
);

CREATE INDEX company_archive_embeddings_model_updated
    ON company_archive_embeddings (model_id, updated_at DESC);
CREATE INDEX company_archive_cards_revision
    ON company_archive_card_overrides (revision DESC);

ALTER TABLE company_archive_card_overrides
    DROP CONSTRAINT company_archive_card_overrides_group_id_check,
    ADD CHECK (group_id ~ '^library-(group|image)-[a-z0-9_-]{1,160}$');

-- Active materials and reviews can change through HTTP, the assistant or bulk intake.
CREATE TABLE company_archive_catalog_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0
);
INSERT INTO company_archive_catalog_version DEFAULT VALUES;

CREATE FUNCTION bump_company_archive_catalog_version() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    UPDATE company_archive_catalog_version SET revision = revision + 1 WHERE singleton;
    RETURN NULL;
END;
$$;

CREATE TRIGGER company_archive_material_changed
    AFTER INSERT OR UPDATE OR DELETE ON company_material_versions
    FOR EACH STATEMENT EXECUTE FUNCTION bump_company_archive_catalog_version();
CREATE TRIGGER company_archive_review_changed
    AFTER INSERT OR UPDATE OR DELETE ON company_archive_card_overrides
    FOR EACH STATEMENT EXECUTE FUNCTION bump_company_archive_catalog_version();
CREATE TRIGGER company_archive_embedding_changed
    AFTER INSERT OR UPDATE OR DELETE ON company_archive_embeddings
    FOR EACH STATEMENT EXECUTE FUNCTION bump_company_archive_catalog_version();
