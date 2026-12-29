-- 023: the transactions rebuild (Stand 2.0 P2)
--
-- Everything here is additive and idempotent: new nullable columns, new tables with
-- IF NOT EXISTS, and one backfill that only ever writes a merchant link the row does not
-- already carry. No existing money column is touched, no row is re-filed and the
-- original statement (`raw_merchant`) is preserved next to the display name.

-- 1. Review, hiding and ownership on a transaction.
--    `reviewed_at`/`reviewed_by` are the reviewed workflow; `needs_review_by` is an
--    assignment (0 anyone, 1/2 a person). `hidden` is the eye in the drawer: a row kept
--    in the ledger but out of every report. It is mirrored into `excluded`, which every
--    existing spend query already reads, so there is exactly one money rule.
ALTER TABLE transactions ADD COLUMN reviewed_at TEXT;
ALTER TABLE transactions ADD COLUMN reviewed_by INTEGER;
ALTER TABLE transactions ADD COLUMN needs_review_by INTEGER NOT NULL DEFAULT 0;
-- In the review queue. The two Preferences switches write it at sync/import time, so a
-- household that wants a quiet ledger turns it off and one that wants to check every new
-- charge keeps it on. Existing rows stay 0: nothing retrospectively enters the queue.
ALTER TABLE transactions ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0;
ALTER TABLE transactions ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
ALTER TABLE transactions ADD COLUMN owner_person INTEGER NOT NULL DEFAULT 0;
ALTER TABLE transactions ADD COLUMN goal_id INTEGER REFERENCES goals(id) ON DELETE SET NULL;
ALTER TABLE transactions ADD COLUMN merchant_id INTEGER;

CREATE INDEX IF NOT EXISTS idx_txn_hidden ON transactions(household_id, hidden);
CREATE INDEX IF NOT EXISTS idx_txn_merchant_id ON transactions(household_id, merchant_id);
CREATE INDEX IF NOT EXISTS idx_txn_reviewed ON transactions(household_id, reviewed_at);
CREATE INDEX IF NOT EXISTS idx_txn_needs_review ON transactions(household_id, needs_review_by);

-- 2. Merchants: one normalised row per household, so a rename reaches every transaction
--    and a duplicate pair can be merged and undone.
CREATE TABLE IF NOT EXISTS merchants (
    id            INTEGER PRIMARY KEY,
    household_id  INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    name          TEXT    NOT NULL,
    normalized    TEXT    NOT NULL,
    logo_letter   TEXT,
    recurring     INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    UNIQUE (household_id, normalized)
);
CREATE INDEX IF NOT EXISTS idx_merchants_household ON merchants(household_id, name COLLATE NOCASE);

-- The merge log is what makes a merge undoable: the exact row -> previous merchant
-- mapping, kept until the household undoes it or the row ages out.
CREATE TABLE IF NOT EXISTS merchant_merges (
    id               INTEGER PRIMARY KEY,
    household_id     INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    from_merchant_id INTEGER NOT NULL,
    to_merchant_id   INTEGER NOT NULL,
    moved_json       TEXT    NOT NULL,   -- [{txn_id, merchant_id, merchant}]
    created_at       TEXT    NOT NULL,
    undone_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_merchant_merges ON merchant_merges(household_id, created_at DESC);

-- Backfill: one merchant per distinct statement name. Idempotent — the INSERT only runs
-- for a name that has no row, and the UPDATE only for a transaction with no link.
INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter, created_at, updated_at)
SELECT DISTINCT t.household_id, TRIM(t.merchant), LOWER(TRIM(t.merchant)),
       UPPER(SUBSTR(TRIM(t.merchant), 1, 1)), datetime('now'), datetime('now')
  FROM transactions t
 WHERE t.deleted_at IS NULL AND TRIM(COALESCE(t.merchant, '')) <> '';

UPDATE transactions
   SET merchant_id = (SELECT m.id FROM merchants m
                       WHERE m.household_id = transactions.household_id
                         AND m.normalized = LOWER(TRIM(transactions.merchant)))
 WHERE merchant_id IS NULL AND TRIM(COALESCE(merchant, '')) <> '';

-- 3. Attachments: a local file per household, metadata here, bytes on disk under the
--    data directory. Never served inline; the route sets Content-Disposition.
CREATE TABLE IF NOT EXISTS attachments (
    id             INTEGER PRIMARY KEY,
    household_id   INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
    filename       TEXT    NOT NULL,
    stored_name    TEXT    NOT NULL,
    content_type   TEXT    NOT NULL,
    byte_size      INTEGER NOT NULL,
    uploaded_by    INTEGER,
    created_at     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachments_txn ON attachments(transaction_id);

-- 4. The activity log the drawer prints: who changed what, when.
CREATE TABLE IF NOT EXISTS txn_activity (
    id             INTEGER PRIMARY KEY,
    household_id   INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    transaction_id INTEGER NOT NULL,
    user_id        INTEGER,
    action         TEXT    NOT NULL,
    detail         TEXT,
    created_at     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_txn_activity ON txn_activity(household_id, transaction_id, id DESC);

-- 5. Saved views: a name plus the query string it stands for (filters, sort, columns).
CREATE TABLE IF NOT EXISTS saved_views (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    user_id      INTEGER,
    name         TEXT    NOT NULL,
    query        TEXT    NOT NULL DEFAULT '',
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saved_views ON saved_views(household_id, name COLLATE NOCASE);

-- 6. Tags gain a colour, so a chip can be recognised at a glance.
ALTER TABLE tags ADD COLUMN color TEXT;

-- 7. The range preset the ledger opens on. 022 declared 'this_month' before the preset
--    menu existed; the ledger shipped (and every URL and report assumes) all-time, so the
--    one value nobody could have chosen deliberately is the one this moves. Any other
--    value — including a later explicit 'this_month' — is left alone.
UPDATE user_prefs SET default_range = 'all' WHERE default_range = 'this_month';

-- 8. Rules gain a list of actions. The legacy single action stays exactly as it was, so
--    every existing rule keeps behaving; a rule built in the new builder writes both.
ALTER TABLE category_rules ADD COLUMN actions_json TEXT;
