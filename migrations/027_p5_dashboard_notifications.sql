-- 027_p5_dashboard_notifications.sql — Stand 2.0.1 P5
--
-- The Dashboard is a grid of cards the household arranges. The arrangement is a row
-- per user, never localStorage: the server has to render the order before the first
-- paint, and a second browser must open the same dashboard.
--
--   dashboard_layout.layout_json  [{"key": "networth", "size": "m", "hidden": 0}, …]
--                                 unknown keys are dropped on read, missing cards are
--                                 appended at their default size, so a new card ships
--                                 without rewriting anyone's row.
--
--   tray_state  one row per (user, needs-attention item). `signature` is the item's
--               count/amount when it was dismissed: the item comes back when the number
--               changes, because "5 to review" dismissed is not "9 to review" dismissed.
--               `snoozed` carries an until_date; `dismissed` lasts until the signature
--               changes.
--
--   notification_log  the dedupe ledger behind the bell's threshold alerts. One row per
--               event (household, dedupe_key); a sync re-evaluating the same deposit can
--               never produce a second bell item.
CREATE TABLE IF NOT EXISTS dashboard_layout (
    user_id     INTEGER PRIMARY KEY,
    layout_json TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS tray_state (
    user_id    INTEGER NOT NULL,
    item_key   TEXT    NOT NULL,
    state      TEXT    NOT NULL,          -- dismissed|snoozed
    signature  TEXT,
    until_date TEXT,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (user_id, item_key)
);

CREATE TABLE IF NOT EXISTS notification_log (
    household_id INTEGER NOT NULL,
    dedupe_key   TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    detail       TEXT,
    amount_cents INTEGER,
    href         TEXT,
    created_at   TEXT    NOT NULL,
    PRIMARY KEY (household_id, dedupe_key)
);
CREATE INDEX IF NOT EXISTS idx_notification_log_created
    ON notification_log(household_id, created_at);
