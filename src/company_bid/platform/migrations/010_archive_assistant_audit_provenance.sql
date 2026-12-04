ALTER TABLE audit_events
    ADD COLUMN provenance jsonb CHECK (jsonb_typeof(provenance) = 'object');
