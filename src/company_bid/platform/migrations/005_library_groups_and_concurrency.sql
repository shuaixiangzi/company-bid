-- M4.5 company library grouping/structured metadata and production concurrency defaults.
ALTER TABLE company_material_versions
    ADD COLUMN group_key text CHECK (group_key IS NULL OR group_key ~ '^[a-z0-9][a-z0-9_-]{0,79}$'),
    ADD COLUMN group_title text CHECK (group_title IS NULL OR char_length(group_title) BETWEEN 1 AND 200),
    ADD COLUMN structured_facts jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(structured_facts) = 'object');

CREATE INDEX company_material_group_idx
    ON company_material_versions (group_key, category, availability)
    WHERE group_key IS NOT NULL;

UPDATE platform_quota_limits SET capacity = GREATEST(capacity, 12) WHERE kind = 'model';
UPDATE platform_quota_limits SET capacity = GREATEST(capacity, 4) WHERE kind = 'ocr';
