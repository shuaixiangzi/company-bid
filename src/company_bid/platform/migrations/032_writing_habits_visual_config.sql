-- Add visual_config JSONB to company_writing_habits for zero-code visual editor & real DOCX sample preview

ALTER TABLE company_writing_habits
    ADD COLUMN IF NOT EXISTS visual_config JSONB NOT NULL DEFAULT '{}'::jsonb;
