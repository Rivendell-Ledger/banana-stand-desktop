-- 026_p4b_recurring_goals_forecast.sql — Stand 2.0.1 P4b
--
-- Recurring: a per-occurrence mark, because "skip this month" and "I paid it by hand"
-- are facts about ONE due date, not about the schedule. The schedule row keeps its
-- cadence and amount; the mark sits beside it.
--
--   recurring_marks  state='paid'    — the household settled it without a matching row
--                    state='skipped' — this occurrence does not count this month
--   recurring_trash  the whole deleted row as JSON, so "Undo" restores it exactly
--                    (including merchant_key/series, which a re-create from the form
--                    could not know).
--
-- Goals: `kind` splits Save up from Pay down (the second reads a liability account's
-- balance); `start_cents` is the balance a pay-down goal started from, so "paid off so
-- far" is a subtraction and never an invented number. `emoji` is the goal's image —
-- there is no upload path, by design. `monthly_cents` is the fixed monthly amount the
-- household plans to put in (0 = no plan; the page then uses the real contribution rate).
--
--   goal_allocations  an amount of an account's real balance assigned to a goal. The
--                     page refuses an allocation that would push an account's total
--                     earmarked money past its balance.
--
-- Forecasting: life events are rows (per household, toggleable) and are NEVER written
-- into `retirement_plan`. The projection applies them as additive cash-flow rows on a
-- copy of the plan, so the baseline stays byte-identical with zero events enabled.
ALTER TABLE goals ADD COLUMN kind TEXT NOT NULL DEFAULT 'save';
ALTER TABLE goals ADD COLUMN emoji TEXT NOT NULL DEFAULT '';
ALTER TABLE goals ADD COLUMN monthly_cents INTEGER NOT NULL DEFAULT 0;
ALTER TABLE goals ADD COLUMN start_cents INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS goal_allocations (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    goal_id      INTEGER NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    amount_cents INTEGER NOT NULL,
    note         TEXT,
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goal_alloc_account ON goal_allocations(household_id, account_id);
CREATE INDEX IF NOT EXISTS idx_goal_alloc_goal ON goal_allocations(goal_id);

CREATE TABLE IF NOT EXISTS recurring_marks (
    household_id INTEGER NOT NULL,
    recurring_id INTEGER NOT NULL REFERENCES recurring(id) ON DELETE CASCADE,
    due_on       TEXT    NOT NULL,
    state        TEXT    NOT NULL,          -- paid|skipped
    created_at   TEXT    NOT NULL,
    PRIMARY KEY (household_id, recurring_id, due_on, state)
);

CREATE TABLE IF NOT EXISTS recurring_trash (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    payload      TEXT    NOT NULL,
    created_at   TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS life_events (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    kind         TEXT    NOT NULL,           -- home|expense|expense_recurring|income|kid|retire
    name         TEXT    NOT NULL,
    amount_cents INTEGER NOT NULL DEFAULT 0, -- price / yearly cost / monthly change
    extra_cents  INTEGER NOT NULL DEFAULT 0, -- down payment (home)
    rate_pct     REAL    NOT NULL DEFAULT 0, -- mortgage rate
    term_months  INTEGER NOT NULL DEFAULT 360,
    start_year   INTEGER NOT NULL,
    end_year     INTEGER,                    -- NULL = open-ended
    age          INTEGER,                    -- retire: the age this person stops
    enabled      INTEGER NOT NULL DEFAULT 1,
    notes        TEXT,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_life_events_household ON life_events(household_id, start_year);
