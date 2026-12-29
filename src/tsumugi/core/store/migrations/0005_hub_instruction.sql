-- 0005: 本文ログの紐付けに使う、直近の指示の ID と指示した人(本文は持たない)。
-- このファイルに BEGIN / COMMIT を書かないこと。

ALTER TABLE hub_sessions ADD COLUMN requester TEXT;
ALTER TABLE hub_sessions ADD COLUMN instruction_id TEXT;
