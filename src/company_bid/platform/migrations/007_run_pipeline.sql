ALTER TABLE generation_runs
    ADD COLUMN pipeline text NOT NULL DEFAULT 'automatic'
        CHECK (pipeline IN ('automatic', 'semi_finished_agent')),
    ADD COLUMN backend text CHECK (backend IN ('offline', 'deepseek')),
    ADD CONSTRAINT semi_finished_requires_backend CHECK (pipeline <> 'semi_finished_agent' OR backend IS NOT NULL);
