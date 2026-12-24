-- 0001: スキーマのバージョン管理と、監査ログ(層 1)。
-- マイグレーターが全体を 1 つのトランザクションで実行し、schema_meta.version を更新する。
-- このファイルに BEGIN / COMMIT を書かないこと。

CREATE TABLE schema_meta (
    version INTEGER NOT NULL
);
INSERT INTO schema_meta (version) VALUES (0);

-- 監査ログ(追記専用、ハッシュチェーン)。本文は残さない(docs/DESIGN.md 4.4 節)。
CREATE TABLE audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,
    event       TEXT    NOT NULL,
    principal   TEXT,
    platform    TEXT,
    channel_id  TEXT,
    task_id     TEXT,
    tool_name   TEXT,
    level       INTEGER CHECK (level IS NULL OR level BETWEEN 0 AND 4),
    approver    TEXT,
    detail_json TEXT    NOT NULL,
    status      TEXT,
    prev_hash   TEXT    NOT NULL,
    hash        TEXT    NOT NULL UNIQUE
);
CREATE INDEX audit_events_ts ON audit_events (ts);

-- アプリケーションからは INSERT だけを行う。UPDATE は常に拒否する。
-- DELETE は保存期間の整理ジョブ(AuditLog.purge_expired)だけが行う。
CREATE TRIGGER audit_events_no_update
BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events is append-only');
END;

-- 保存期間の整理後に、チェーンを検証できるようにするための記録。
CREATE TABLE audit_checkpoints (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    purged_until INTEGER NOT NULL,
    last_hash    TEXT    NOT NULL,
    created_at   TEXT    NOT NULL
);
