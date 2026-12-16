-- Allow isolated intranet PaddleOCR transcripts for company archive maintenance (Scheme A).
-- Official DeepSeek OCR rows remain distinct (`mode IN ('deepseek', 'tender_reuse')`) and
-- are never overwritten by intranet_paddle writes.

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
    CHECK (mode IN ('deepseek', 'offline', 'tender_reuse', 'intranet_paddle'));
