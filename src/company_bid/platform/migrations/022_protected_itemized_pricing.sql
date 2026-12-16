-- Migration 022: Encrypted itemized pricing vault & audited two-tier LLM access log.
-- Raw unit prices and itemized subtotals are extracted locally inside the intranet and
-- stored encrypted at rest (AES-256-GCM). Default LLM/vector/bid paths only receive
-- redacted text; dedicated tools perform either zero-leak local threshold checks (Tier 1)
-- or explicitly authorized, audited plaintext lookups (Tier 2).

CREATE TABLE IF NOT EXISTS contract_protected_pricing (
    entity_id text PRIMARY KEY CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    key_id text NOT NULL DEFAULT 'v1' CHECK (char_length(key_id) BETWEEN 1 AND 64),
    nonce_b64 text NOT NULL CHECK (char_length(nonce_b64) BETWEEN 12 AND 64),
    ciphertext_b64 text NOT NULL CHECK (char_length(ciphertext_b64) >= 16),
    payload_sha256 sha256_hex NOT NULL,
    item_count integer NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    source_pages integer[] NOT NULL DEFAULT '{}',
    has_unit_prices boolean NOT NULL DEFAULT false,
    has_invoice_lines boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS protected_pricing_access_audit (
    audit_id bigserial PRIMARY KEY,
    actor_id text NOT NULL CHECK (char_length(actor_id) BETWEEN 1 AND 128),
    channel text NOT NULL CHECK (channel IN ('archive_assistant', 'bid_harness', 'admin_api')),
    context_id text NOT NULL CHECK (char_length(context_id) BETWEEN 1 AND 128),
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    access_tier text NOT NULL CHECK (access_tier IN ('threshold_check', 'plaintext_detail')),
    authorized boolean NOT NULL DEFAULT false,
    reason text NOT NULL DEFAULT '' CHECK (char_length(reason) <= 500),
    query_params jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS protected_pricing_audit_created_idx
    ON protected_pricing_access_audit (created_at DESC);

CREATE INDEX IF NOT EXISTS protected_pricing_audit_entity_idx
    ON protected_pricing_access_audit (entity_id, created_at DESC);
