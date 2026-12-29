-- 022: shell preferences and notification reads (Stand 2.0 P1)
--
-- Preferences are per USER, not per browser: the phone and the laptop must agree, and a
-- value that lives only in localStorage vanishes with the cache. Every column has a
-- schema default, so a user who has never opened Settings reads exactly today's
-- behaviour (dark, no privacy, expanded sidebar, comfortable density).
--
-- Idempotent by construction: CREATE ... IF NOT EXISTS, no ALTERs, no data rewrite.

CREATE TABLE IF NOT EXISTS user_prefs (
    user_id                   INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    theme                     TEXT    NOT NULL DEFAULT 'dark',   -- dark|light|system
    privacy                   INTEGER NOT NULL DEFAULT 0,        -- hide amounts (0/1)
    density                   TEXT    NOT NULL DEFAULT 'comfortable', -- comfortable|compact
    sidebar_collapsed         INTEGER NOT NULL DEFAULT 0,        -- icons-only nav (0/1)
    default_range             TEXT    NOT NULL DEFAULT 'this_month', -- this_month|last_30|this_year|all
    first_day_of_week         INTEGER NOT NULL DEFAULT 0,        -- 0 Sunday, 1 Monday
    mark_new_review           INTEGER NOT NULL DEFAULT 1,
    mark_uncategorized_review INTEGER NOT NULL DEFAULT 1,
    allow_pending_edits       INTEGER NOT NULL DEFAULT 1,
    show_investment_txns      INTEGER NOT NULL DEFAULT 1,
    page_size                 INTEGER NOT NULL DEFAULT 50,
    updated_at                TEXT
);

-- A bell item is read when the household says so. Alerts themselves are evaluated on
-- demand (app/alerts.py) and dismissed per day; this table only remembers what the bell
-- has already shown as read, keyed by the alert's stable key.
CREATE TABLE IF NOT EXISTS alert_reads (
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    alert_key TEXT    NOT NULL,
    read_at   TEXT    NOT NULL,
    PRIMARY KEY (user_id, alert_key)
);
CREATE INDEX IF NOT EXISTS idx_alert_reads_user ON alert_reads(user_id, read_at DESC);
