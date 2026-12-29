-- 018: indexes behind the ledger-integrity fixes
--
-- Transfer pairing looks for the opposite amount within a few days, and the CSV import
-- checks a connected account's feed rows for the same charge before inserting. Both are
-- full table scans without these, and both run on every sync and every import.
--
-- Index-only and idempotent: safe on an existing database, safe to re-apply. The data
-- repair for rows written before these fixes is a separate, reviewed command
-- (`banana repair --apply`), never a migration.

CREATE INDEX IF NOT EXISTS idx_txn_transfer_pair
    ON transactions(household_id, amount_cents, posted_on) WHERE is_transfer = 1;

CREATE INDEX IF NOT EXISTS idx_txn_account_date_amount
    ON transactions(account_id, posted_on, amount_cents);
