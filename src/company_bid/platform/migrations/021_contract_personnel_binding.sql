-- Migration 021: Extend contract_personnel_roles with standard role categories,
-- disambiguation binding status, evidence source (document_attested vs manual_claimed),
-- and candidate person entity IDs for duplicate-name resolution.

ALTER TABLE contract_personnel_roles
    ADD COLUMN IF NOT EXISTS role_category text NOT NULL DEFAULT 'project_manager'
        CHECK (role_category IN ('project_manager', 'technical_lead', 'specialist', 'participant')),
    ADD COLUMN IF NOT EXISTS binding_status text NOT NULL DEFAULT 'unlinked'
        CHECK (binding_status IN ('confirmed', 'ambiguous', 'unlinked', 'external_ignored')),
    ADD COLUMN IF NOT EXISTS evidence_source text NOT NULL DEFAULT 'document_attested'
        CHECK (evidence_source IN ('document_attested', 'manual_claimed')),
    ADD COLUMN IF NOT EXISTS candidate_person_ids text[] NOT NULL DEFAULT '{}';

UPDATE contract_personnel_roles
   SET binding_status = CASE
           WHEN person_entity_id IS NOT NULL AND person_entity_id <> '' THEN 'confirmed'
           ELSE 'unlinked'
       END
 WHERE binding_status = 'unlinked'
   AND person_entity_id IS NOT NULL
   AND person_entity_id <> '';

CREATE INDEX IF NOT EXISTS contract_personnel_roles_person_entity_idx
    ON contract_personnel_roles (person_entity_id)
    WHERE person_entity_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS contract_personnel_roles_pending_idx
    ON contract_personnel_roles (binding_status)
    WHERE binding_status IN ('ambiguous', 'unlinked');
