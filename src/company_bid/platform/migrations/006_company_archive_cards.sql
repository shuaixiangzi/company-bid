-- A review applies only to the exact ordered immutable pages the administrator saw.
CREATE TABLE company_archive_card_overrides (
    group_id text NOT NULL CHECK (group_id ~ '^library-group-[a-z0-9_-]{1,140}$'),
    revision integer NOT NULL CHECK (revision > 0),
    source_sha256 sha256_hex[] NOT NULL CHECK (cardinality(source_sha256) > 0),
    card jsonb NOT NULL CHECK (jsonb_typeof(card) = 'object'),
    reviewed_by opaque_id NOT NULL REFERENCES users,
    reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (group_id, revision)
);
