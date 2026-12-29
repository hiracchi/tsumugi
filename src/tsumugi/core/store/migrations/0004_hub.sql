-- 0004: Agent Hub のセッションと出来事の記録(docs/AGENT_HUB.md 3 節)。
-- このファイルに BEGIN / COMMIT を書かないこと。
--
-- 指示、返事、プロンプトの本文を保存する列は作らない。
-- 理由: tsumugi.db は長期に残り、本文の置き場は期限(既定 90 日)と閲覧の監査がある
-- bodylog.db だから(本文ログへの書き込みは後の PR)。

CREATE TABLE hub_sessions (
    id             TEXT    PRIMARY KEY,
    platform       TEXT    NOT NULL,
    thread_id      TEXT    NOT NULL,
    backend        TEXT    NOT NULL,
    external_id    TEXT,
    workspace_key  TEXT    NOT NULL,
    state          TEXT    NOT NULL CHECK (state IN ('starting', 'running', 'waiting_input',
                       'waiting_approval', 'idle', 'failed', 'stopped', 'unknown')),
    is_open        INTEGER NOT NULL CHECK (is_open IN (0, 1)),
    stop_requested INTEGER NOT NULL DEFAULT 0 CHECK (stop_requested IN (0, 1)),
    cursor         TEXT,
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL,
    UNIQUE (platform, thread_id)
);
CREATE INDEX hub_sessions_open ON hub_sessions (is_open);

CREATE TABLE hub_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT    NOT NULL REFERENCES hub_sessions (id) ON DELETE CASCADE,
    external_id TEXT,
    cursor      TEXT,
    state       TEXT    NOT NULL CHECK (state IN ('starting', 'running', 'waiting_input',
                    'waiting_approval', 'idle', 'failed', 'stopped', 'unknown')),
    prompt_id   TEXT,
    prompt_kind TEXT    CHECK (prompt_kind IS NULL OR prompt_kind IN ('question', 'approval')),
    created_at  TEXT    NOT NULL
);
CREATE UNIQUE INDEX hub_events_cursor
    ON hub_events (session_id, external_id, cursor)
    WHERE cursor IS NOT NULL;
