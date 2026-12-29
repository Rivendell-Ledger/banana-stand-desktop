-- 024_p3_budget_reports.sql — Stand 2.0.1 P3 (budget, cash flow, reports)
--
-- Three small tables, no data rewrite, no money column touched. Every statement is
-- idempotent so a database that already has them records the migration and moves on.
--
-- `ui_state` is the per-user place for view state the server must know: a collapsed
-- budget group, the "hide zero rows" switch, a report's last view. The 2.0 rule is that
-- nothing server-backed lives in localStorage, and the collapse state has to survive a
-- reload on another device.
--
-- `saved_reports` stores a name plus the report's own query string — the URL stays the
-- source of truth, exactly like the ledger's saved views.
--
-- `budget_applies` records one plan edit (and, when asked, the same plan pushed into
-- every future month) together with the exact previous state, so the undo toast can put
-- it back instead of pretending to.
CREATE TABLE IF NOT EXISTS ui_state (
  user_id INTEGER NOT NULL,
  key TEXT NOT NULL,
  value TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS saved_reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  household_id INTEGER NOT NULL,
  user_id INTEGER,
  name TEXT NOT NULL,
  query TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_saved_reports_household ON saved_reports(household_id);

CREATE TABLE IF NOT EXISTS budget_applies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  household_id INTEGER NOT NULL,
  category_id INTEGER NOT NULL,
  month TEXT NOT NULL,
  future INTEGER NOT NULL DEFAULT 0,
  previous_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_budget_applies_household ON budget_applies(household_id, id);
