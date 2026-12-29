-- 029: the rule builder's own action types, allowed by the table it writes to.
--
-- 005 pinned action_type to the four values the first engine knew. The P2 builder writes
-- the action the user picked, and ACTION_LABELS also offers rename-merchant, mark-reviewed
-- and set-owner — so saving one of those raised "CHECK constraint failed" and the rule was
-- lost. This rebuilds the table (copy-and-swap: create, copy every row by id, drop, rename,
-- recreate the index) with the six types the app can actually write. Ids, priorities and
-- order are copied verbatim, so first-match-wins is untouched.
--
-- Idempotent: a second run creates the staging table, copies the rows that are already
-- there, and swaps it back into place with the same contents.

CREATE TABLE IF NOT EXISTS category_rules_029 (
    id              INTEGER PRIMARY KEY,
    household_id    INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    name            TEXT    NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    priority        INTEGER NOT NULL DEFAULT 100,
    conditions_json TEXT    NOT NULL,
    action_type     TEXT    NOT NULL CHECK (action_type IN
                        ('category', 'tag', 'transfer', 'exclude', 'merchant', 'reviewed', 'owner')),
    action_value    TEXT,
    apply_to        TEXT    NOT NULL DEFAULT 'uncategorized',  -- uncategorized | all
    match_count     INTEGER NOT NULL DEFAULT 0,
    last_run_at     TEXT,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    actions_json    TEXT
);

INSERT OR IGNORE INTO category_rules_029
    (id, household_id, name, enabled, priority, conditions_json, action_type, action_value,
     apply_to, match_count, last_run_at, created_at, updated_at, actions_json)
SELECT id, household_id, name, enabled, priority, conditions_json, action_type, action_value,
       apply_to, match_count, last_run_at, created_at, updated_at, actions_json
  FROM category_rules;

DROP TABLE category_rules;

ALTER TABLE category_rules_029 RENAME TO category_rules;

CREATE INDEX IF NOT EXISTS idx_rules_household ON category_rules(household_id, priority, id);
