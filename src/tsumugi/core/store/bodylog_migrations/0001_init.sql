-- 本文ログ(bodylog.db、層 2)。監査ログとは別のファイル(docs/DESIGN.md 4.4 節)。
-- このファイルに BEGIN / COMMIT を書かないこと。

CREATE TABLE schema_meta (
    version INTEGER NOT NULL
);
INSERT INTO schema_meta (version) VALUES (0);

CREATE TABLE body_records (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    principal  TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('prompt', 'attachment', 'reply', 'tool_args', 'tool_result')),
    content    TEXT,
    filename   TEXT,
    blob_path  TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX body_records_task ON body_records (task_id);
CREATE INDEX body_records_expires ON body_records (expires_at);
