ALTER TABLE projects
    ADD COLUMN deleted_at timestamptz,
    ADD COLUMN deleted_by opaque_id REFERENCES users,
    ADD CONSTRAINT projects_deleted_pair CHECK ((deleted_at IS NULL) = (deleted_by IS NULL));

CREATE INDEX projects_active_owner ON projects (owner_user_id, created_at, project_id)
    WHERE deleted_at IS NULL;
