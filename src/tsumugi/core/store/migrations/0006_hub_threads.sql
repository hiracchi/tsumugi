-- 0006: Hub が作ったスレッド。開始に失敗してセッションの行が消えても、そのスレッドへの投稿を
-- ローカルの LLM に渡さないために残す(docs/AGENT_HUB.md 3.1 節)。
-- このファイルに BEGIN / COMMIT を書かないこと。

CREATE TABLE hub_threads (
    platform   TEXT NOT NULL,
    thread_id  TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (platform, thread_id)
);
