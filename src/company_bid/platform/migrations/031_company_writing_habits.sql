-- Company Writing Habits Playbook (configurable per-company bid layout & convention cards)

CREATE TABLE IF NOT EXISTS company_writing_habits (
    habit_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    chapter_scope TEXT NOT NULL DEFAULT '通用',
    bid_types TEXT[] NOT NULL DEFAULT ARRAY['通用']::TEXT[],
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    is_builtin BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    trigger_hint TEXT NOT NULL,
    when_to_skip TEXT NOT NULL DEFAULT '',
    guidance TEXT NOT NULL,
    block_types TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    example_json TEXT NOT NULL DEFAULT '',
    updated_by TEXT REFERENCES users(user_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_company_writing_habits_sort
    ON company_writing_habits (sort_order ASC, habit_id ASC);
