-- P2: Multi-granularity compact archive vectors (entity_main + contract_sub_item)
-- and independent DashScope retrieval spend/latency/degradation ledger.
-- Strictly additive; does not touch migrations 001..017 or DeepSeek ledgers.

CREATE TABLE archive_vectors (
    entity_id text NOT NULL CHECK (char_length(entity_id) BETWEEN 1 AND 200),
    granularity text NOT NULL CHECK (granularity IN ('entity_main', 'contract_sub_item')),
    item_key text NOT NULL CHECK (char_length(item_key) BETWEEN 1 AND 220),
    model_id text NOT NULL CHECK (char_length(model_id) BETWEEN 1 AND 180),
    content_sha256 sha256_hex NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions BETWEEN 64 AND 4096),
    storage_dtype text NOT NULL DEFAULT 'f16' CHECK (storage_dtype IN ('f16', 'sq8', 'f32')),
    vector_bytes bytea NOT NULL,
    snippet text NOT NULL DEFAULT '',
    source_pages integer[] NOT NULL DEFAULT '{}',
    is_active boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (entity_id, granularity, item_key, model_id),
    CHECK (
        (storage_dtype = 'f16' AND octet_length(vector_bytes) = dimensions * 2)
        OR (storage_dtype = 'f32' AND octet_length(vector_bytes) = dimensions * 4)
        OR (storage_dtype = 'sq8' AND octet_length(vector_bytes) = dimensions + 8)
    )
);

CREATE INDEX archive_vectors_model_active_idx
    ON archive_vectors (model_id, is_active, entity_id);
CREATE INDEX archive_vectors_model_updated_idx
    ON archive_vectors (model_id, updated_at DESC);

-- Independent DashScope Embedding / Rerank observability & spend ledger (never mixed with DeepSeek).
CREATE TABLE dashscope_retrieval_ledger (
    call_id bigserial PRIMARY KEY,
    operation text NOT NULL CHECK (operation IN ('embedding_doc', 'embedding_query', 'rerank')),
    model_id text NOT NULL CHECK (char_length(model_id) BETWEEN 1 AND 120),
    provider text NOT NULL DEFAULT 'dashscope' CHECK (provider IN ('dashscope', 'local')),
    input_count integer NOT NULL DEFAULT 0 CHECK (input_count >= 0),
    total_tokens integer NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
    estimated_cny numeric(14, 6) NOT NULL DEFAULT 0 CHECK (estimated_cny >= 0),
    latency_ms integer NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    degraded boolean NOT NULL DEFAULT false,
    status text NOT NULL CHECK (status IN ('ok', 'timeout', 'error', 'degraded_local')),
    error_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX dashscope_retrieval_ledger_created_idx
    ON dashscope_retrieval_ledger (created_at DESC);
CREATE INDEX dashscope_retrieval_ledger_op_status_idx
    ON dashscope_retrieval_ledger (operation, status, created_at DESC);
