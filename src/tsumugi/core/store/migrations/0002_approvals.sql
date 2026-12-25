-- 0002: 承認の記録(docs/DESIGN.md 5.2 節)。引数は HMAC だけを持つ。
-- このファイルに BEGIN / COMMIT を書かないこと。

CREATE TABLE approvals (
    id           TEXT PRIMARY KEY,
    task_id      TEXT    NOT NULL,
    tool_name    TEXT    NOT NULL,
    level        INTEGER NOT NULL CHECK (level IN (2, 3)),
    args_hash    TEXT    NOT NULL,
    requester    TEXT    NOT NULL,
    approver     TEXT,
    decision     TEXT CHECK (decision IN ('approved', 'denied', 'timeout', 'unavailable', 'cancelled')),
    requested_at TEXT    NOT NULL,
    decided_at   TEXT
);
CREATE INDEX approvals_task ON approvals (task_id);
