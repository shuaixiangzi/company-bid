-- Company Standard Letter / Commitment Templates (only used when tender specifies "格式自拟" or gives no template)

CREATE TABLE IF NOT EXISTS company_letter_templates (
    template_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '通用声明',
    bid_types TEXT[] NOT NULL DEFAULT ARRAY['通用']::TEXT[],
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    is_builtin BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    trigger_hint TEXT NOT NULL,
    when_to_skip TEXT NOT NULL DEFAULT '',
    salutation TEXT NOT NULL DEFAULT '致：{{采购人名称}}',
    body_text TEXT NOT NULL,
    signoff_lines TEXT[] NOT NULL DEFAULT ARRAY[
        '响应人（盖章）：{{响应人名称}}',
        '法定代表人或其委托代理人（签字）：',
        '____年__月__日'
    ]::TEXT[],
    adapt_notes TEXT NOT NULL DEFAULT '',
    updated_by TEXT REFERENCES users(user_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_company_letter_templates_sort
    ON company_letter_templates (sort_order ASC, template_id ASC);
