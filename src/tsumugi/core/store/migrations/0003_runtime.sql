-- 0003: タスクキュー、会話履歴、実行中に変えられる設定(docs/DESIGN.md 5.2 節)。
-- このファイルに BEGIN / COMMIT を書かないこと。

CREATE TABLE tasks (
    id             TEXT PRIMARY KEY,
    principal      TEXT    NOT NULL,
    platform       TEXT    NOT NULL,
    channel_id     TEXT    NOT NULL,
    thread_id      TEXT,
    preset         TEXT    NOT NULL,
    status         TEXT    NOT NULL CHECK (status IN ('queued', 'running', 'awaiting_approval',
                       'done', 'failed', 'cancelled', 'killed', 'interrupted')),
    created_at     TEXT    NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    position       INTEGER NOT NULL,
    -- 再起動後の復元に使う本文。タスクが終われば消す
    payload        TEXT,
    ack_message_id TEXT
);
CREATE INDEX tasks_status ON tasks (status);

CREATE TABLE conversations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    platform      TEXT NOT NULL,
    channel_id    TEXT NOT NULL,
    thread_id     TEXT,
    principal     TEXT NOT NULL,
    isolation_key TEXT NOT NULL UNIQUE
);
CREATE INDEX conversations_principal ON conversations (principal);

CREATE TABLE messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
    role            TEXT    NOT NULL CHECK (role IN ('user', 'assistant')),
    content         TEXT    NOT NULL,
    tool_name       TEXT,
    created_at      TEXT    NOT NULL
);
CREATE INDEX messages_conversation ON messages (conversation_id, id);

CREATE TABLE settings (
    scope      TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope, key)
);
