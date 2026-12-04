CREATE TABLE archive_assistant_threads (
    thread_id opaque_id PRIMARY KEY,
    owner_user_id opaque_id NOT NULL REFERENCES users,
    title text NOT NULL DEFAULT '新对话' CHECK (length(title) BETWEEN 1 AND 120),
    status text NOT NULL DEFAULT 'idle' CHECK (status IN ('idle','running','waiting_question','error')),
    state_json jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(state_json) = 'object'),
    active_message_id opaque_id,
    event_cursor bigint NOT NULL DEFAULT 0 CHECK (event_cursor >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (thread_id, owner_user_id)
);
CREATE INDEX archive_assistant_threads_owner_updated ON archive_assistant_threads (owner_user_id, updated_at DESC);

CREATE TABLE archive_assistant_messages (
    message_id opaque_id PRIMARY KEY,
    thread_id opaque_id NOT NULL REFERENCES archive_assistant_threads(thread_id) ON DELETE CASCADE,
    seq integer NOT NULL CHECK (seq > 0),
    role text NOT NULL CHECK (role IN ('user','assistant')),
    content text NOT NULL DEFAULT '',
    attachments_json jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(attachments_json) = 'array'),
    tool_steps_json jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(tool_steps_json) = 'array'),
    cards_json jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(cards_json) = 'array'),
    events_json jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(events_json) = 'array'),
    last_event_id bigint NOT NULL DEFAULT 0 CHECK (last_event_id >= 0),
    turn_status text NOT NULL DEFAULT 'completed' CHECK (turn_status IN ('running','waiting_question','completed','stopped','error')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (thread_id, seq)
);
CREATE INDEX archive_assistant_messages_events ON archive_assistant_messages (thread_id, last_event_id);

CREATE TABLE archive_assistant_exports (
    export_id opaque_id PRIMARY KEY,
    thread_id opaque_id NOT NULL,
    owner_user_id opaque_id NOT NULL,
    filename text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('default','template')),
    group_count integer NOT NULL CHECK (group_count > 0),
    storage_key text NOT NULL,
    sha256 sha256_hex NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (thread_id, owner_user_id) REFERENCES archive_assistant_threads(thread_id, owner_user_id) ON DELETE CASCADE
);
