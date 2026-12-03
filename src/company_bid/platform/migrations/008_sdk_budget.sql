CREATE TABLE sdk_budget_reservations (
    run_id opaque_id PRIMARY KEY REFERENCES generation_runs,
    reserved_usd numeric NOT NULL CHECK (reserved_usd > 0 AND reserved_usd <= 0.20),
    settled_usd numeric CHECK (settled_usd >= 0 AND settled_usd <= reserved_usd)
);
