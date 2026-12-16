-- Migration 023: Allow Alibaba Cloud Bailian (DashScope) OCR transcripts (`mode='dashscope'`)
-- in `archive_page_ocr` and independent OCR spend tracking (`operation='ocr'`) in
-- `dashscope_retrieval_ledger`. Strictly additive; preserves all existing intranet/deepseek rows.

DO $$
DECLARE
    con_name text;
BEGIN
    FOR con_name IN
        SELECT c.conname
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
         WHERE n.nspname = 'company_bid_platform'
           AND t.relname = 'archive_page_ocr'
           AND c.contype = 'c'
           AND pg_get_constraintdef(c.oid) ILIKE '%mode%'
    LOOP
        EXECUTE format('ALTER TABLE company_bid_platform.archive_page_ocr DROP CONSTRAINT %I', con_name);
    END LOOP;
END $$;

ALTER TABLE company_bid_platform.archive_page_ocr
    ADD CONSTRAINT archive_page_ocr_mode_check
    CHECK (mode IN ('deepseek', 'offline', 'tender_reuse', 'intranet_paddle', 'dashscope'));

DO $$
DECLARE
    con_name text;
BEGIN
    FOR con_name IN
        SELECT c.conname
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
         WHERE n.nspname = 'company_bid_platform'
           AND t.relname = 'dashscope_retrieval_ledger'
           AND c.contype = 'c'
           AND pg_get_constraintdef(c.oid) ILIKE '%operation%'
    LOOP
        EXECUTE format('ALTER TABLE company_bid_platform.dashscope_retrieval_ledger DROP CONSTRAINT %I', con_name);
    END LOOP;
END $$;

ALTER TABLE company_bid_platform.dashscope_retrieval_ledger
    ADD CONSTRAINT dashscope_retrieval_ledger_operation_check
    CHECK (operation IN ('embedding_doc', 'embedding_query', 'rerank', 'ocr'));
