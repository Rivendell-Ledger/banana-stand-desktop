-- 028: Import from Monarch
--
-- The wizard maps Monarch's CSV exports onto the Stand's own ledger. Three things
-- need storage that the CSV importer never had:
--
--   * `monarch_import_rows` remembers every CSV row the import *saw*: the row hash is
--     what makes a second run import nothing twice, and `before_json` is what an undo
--     replays when a matched Stand row was enriched (notes/tags/owner/review).
--   * `import_batches` grows a `kind` ('csv' | 'monarch'), the file it came from and,
--     on undo, `undone_at` — the history list in Settings > Data reads those.
--   * `accounts.history_only` marks an account that exists only to hold imported
--     history: no balance, no net worth, no safe-to-spend.
--
-- Idempotent: guarded ALTERs, CREATE IF NOT EXISTS, index-only.

ALTER TABLE accounts ADD COLUMN history_only INTEGER NOT NULL DEFAULT 0;
ALTER TABLE import_batches ADD COLUMN kind TEXT NOT NULL DEFAULT 'csv';
ALTER TABLE import_batches ADD COLUMN source TEXT;
ALTER TABLE import_batches ADD COLUMN undone_at TEXT;
ALTER TABLE import_batches ADD COLUMN payload_json TEXT;

CREATE TABLE IF NOT EXISTS monarch_import_rows (
    id             INTEGER PRIMARY KEY,
    household_id   INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    batch_id       INTEGER NOT NULL REFERENCES import_batches(id) ON DELETE CASCADE,
    monarch_id     TEXT,
    row_hash       TEXT    NOT NULL,
    transaction_id INTEGER,
    account_id     INTEGER,
    action         TEXT    NOT NULL DEFAULT 'created',   -- created | enriched | duplicate
    before_json    TEXT,
    created_at     TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_monarch_row_hash ON monarch_import_rows(household_id, row_hash);
CREATE INDEX IF NOT EXISTS idx_monarch_batch ON monarch_import_rows(batch_id);

CREATE INDEX IF NOT EXISTS idx_txn_import_batch ON transactions(import_batch_id);
