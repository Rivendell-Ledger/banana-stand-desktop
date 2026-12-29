-- 025_accounts_investments.sql — Stand 2.0.1 P4a (accounts page, investments page)
--
-- Two nullable-by-default columns. No money column is touched, no row is rewritten, no
-- balance moves: the whole file is `ALTER TABLE … ADD COLUMN`, which SQLite applies once
-- (a second run is caught as "duplicate column name" and the version is recorded).
--
-- `accounts.hidden` is Monarch's "hide this account" and is deliberately NOT the archive
-- flag: `archived_at` removes an account from net worth, hiding only takes it out of the
-- list. A household that hides a closed card keeps its balance in the totals until it
-- archives it, which is the behaviour the two words promise.
--
-- `accounts.display_order` already exists (002) and is what the drag-reorder writes; P4a
-- needed no new column for it.
--
-- `securities.sector` is the only honest way to offer an allocation "by sector": nothing
-- in the Plaid feed or the manual add form carries a sector, so the column starts empty
-- and the Investments page says "not classified" rather than inventing one from a ticker.
ALTER TABLE accounts ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
ALTER TABLE securities ADD COLUMN sector TEXT NOT NULL DEFAULT '';
