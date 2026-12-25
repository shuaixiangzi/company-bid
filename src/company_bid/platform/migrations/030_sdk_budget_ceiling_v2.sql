ALTER TABLE sdk_budget_reservations
    DROP CONSTRAINT IF EXISTS sdk_budget_reservations_reserved_usd_check,
    ADD CONSTRAINT sdk_budget_reservations_reserved_usd_check
        CHECK (reserved_usd > 0 AND reserved_usd <= 2.50);
