-- Migration 029: 6-decimal ceiling precision (0.01 yuan / cent) for standalone & final audits.
-- Strictly additive and idempotent on existing numeric(14,4) columns; no new columns or parameter placeholders.

ALTER TABLE standalone_audit_cases ALTER COLUMN ceiling_wan TYPE numeric(18, 6);
ALTER TABLE standalone_bid_audits ALTER COLUMN ceiling_wan TYPE numeric(18, 6);
ALTER TABLE project_final_audits ALTER COLUMN ceiling_wan TYPE numeric(18, 6);
