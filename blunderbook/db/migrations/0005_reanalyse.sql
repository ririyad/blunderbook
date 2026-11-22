-- 0005: re-analysing saved games (CLAUDE.md §5, ROADMAP 21.4).
-- games.rules_version: the analysis rules a game was judged by (core/engine.py
-- RULES_VERSION); NULL for games saved before this, which are out of date.
-- blunders.unflagged_at: when the last analysis stopped flagging the entry; NULL while it's
-- flagged. The entry stays, with your notes.
-- deleted_entries: the moves whose entries you deleted, so re-analysing doesn't bring them
-- back. Deletions before this weren't recorded.
-- No BEGIN or COMMIT: the runner adds them.

ALTER TABLE games ADD COLUMN rules_version INTEGER;
ALTER TABLE blunders ADD COLUMN unflagged_at TEXT;

CREATE TABLE deleted_entries (
  game_id     INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  ply         INTEGER NOT NULL,
  deleted_at  TEXT NOT NULL,
  PRIMARY KEY (game_id, ply)
);
