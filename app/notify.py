"""Notification preferences, thresholds and the once-per-event bell ledger.

The bell itself is `alerts.evaluate()` — evaluated live from the data. This module adds
the two threshold streams the household can ask for (a deposit at or above X, an expense
at or above Y), a daily needs-review reminder, and gates the alert kinds the Settings
page owns. Every event is written once to `notification_log` under a stable dedupe key,
so a sync that re-reads the same deposit cannot ring the bell twice.

There is no email or push transport in this codebase; the page says "in-app only"
instead of offering a toggle that would do nothing.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta

from . import alerts, db

KEY = "notify_prefs"

# toggle -> default. Thresholds live beside them, in integer cents / whole days.
DEFAULTS: dict = {
    "account_disconnected": 1,
    "deposit": 0,
    "deposit_min_cents": 100000,      # $1,000
    "expense": 0,
    "expense_min_cents": 10000,       # $100
    "needs_review": 1,
    "bill_due": 1,
    "over_budget": 1,
    "large_txn": 1,
}
BOOLS = ("account_disconnected", "deposit", "expense", "needs_review", "bill_due",
         "over_budget", "large_txn")
CENTS = ("deposit_min_cents", "expense_min_cents")
BOUNDS = {"deposit_min_cents": (0, 10_000_000), "expense_min_cents": (0, 10_000_000)}


def get(hid: int) -> dict:
    """Saved preferences over the defaults; unknown keys never survive."""
    out = dict(DEFAULTS)
    raw = alerts.get_setting(hid, KEY)
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in BOOLS:
                out[key] = 1 if value else 0
            elif key in CENTS:
                try:
                    out[key] = max(0, int(value))
                except (TypeError, ValueError):
                    pass
    # The threshold numbers have one home: the alert settings. Reading them here means
    # the bell and this page can never quote two different "large charge" amounts.
    out["bill_days"] = int(alerts.get_setting(hid, "alert_low_days") or 3)
    out["large_txn_cents"] = int(alerts.get_setting(hid, "alert_large_txn_cents") or 50000)
    return out


def save(hid: int, values: dict) -> dict:
    current = get(hid)
    clean = {}
    for key in BOOLS:
        # Absent key = leave it alone. The Settings form always sends every checkbox
        # (an unticked box arrives as ""), so a full save still switches things off;
        # a partial caller (a test, a future CLI) cannot silently clear the rest.
        if key in values:
            clean[key] = 1 if str(values.get(key) or "").strip().lower() in {"1", "true", "on", "yes"} else 0
        else:
            clean[key] = 1 if current.get(key) else 0
    for key in CENTS:
        if key in values:
            try:
                cents = int(values[key])
            except (TypeError, ValueError):
                continue
            lo, hi = BOUNDS[key]
            clean[key] = max(lo, min(hi, cents))
    alerts.set_setting(hid, KEY, clean)
    if "bill_days" in values:
        try:
            days = int(values["bill_days"])
        except (TypeError, ValueError):
            days = None
        if days:
            alerts.set_setting(hid, "alert_low_days", max(1, min(30, days)))
    if "large_txn_cents" in values:
        try:
            cents = int(values["large_txn_cents"])
        except (TypeError, ValueError):
            cents = None
        if cents is not None:
            alerts.set_setting(hid, "alert_large_txn_cents", max(0, min(10_000_000, cents)))
    return get(hid)


def _key(kind: str, identity: str) -> str:
    raw = f"notify|{kind}|{identity}"
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:20]


def events(hid: int, today: date | None = None) -> list[dict]:
    """The threshold events that are true right now, with their dedupe keys."""
    today = today or db.local_today()
    prefs = get(hid)
    out: list[dict] = []
    since = (today - timedelta(days=3)).isoformat()

    if prefs["deposit"]:
        minimum = int(prefs["deposit_min_cents"])
        for row in db.query_all(
            """SELECT id, merchant, amount_cents, COALESCE(authorized_on, posted_on) AS effective_on
                 FROM transactions
                WHERE household_id = ? AND deleted_at IS NULL AND is_transfer = 0
                  AND excluded = 0 AND amount_cents >= ? AND COALESCE(authorized_on, posted_on) >= ?
                ORDER BY COALESCE(authorized_on, posted_on) DESC, id DESC LIMIT 20""",
            (hid, minimum, since),
        ):
            out.append({
                "kind": "notify_deposit", "severity": "info",
                "dedupe_key": _key("deposit", str(row["id"])),
                "title": f"Deposit: {row['merchant'] or 'Money in'}",
                "detail": row["effective_on"], "amount_cents": int(row["amount_cents"]),
                "href": f"/transactions/{row['id']}",
            })

    if prefs["expense"]:
        minimum = int(prefs["expense_min_cents"])
        for row in db.query_all(
            """SELECT id, merchant, amount_cents, COALESCE(authorized_on, posted_on) AS effective_on
                 FROM transactions
                WHERE household_id = ? AND deleted_at IS NULL AND is_transfer = 0
                  AND excluded = 0 AND amount_cents <= ? AND COALESCE(authorized_on, posted_on) >= ?
                ORDER BY COALESCE(authorized_on, posted_on) DESC, id DESC LIMIT 20""",
            (hid, -minimum, since),
        ):
            out.append({
                "kind": "notify_expense", "severity": "info",
                "dedupe_key": _key("expense", str(row["id"])),
                "title": f"Charge: {row['merchant'] or 'A card charge'}",
                "detail": row["effective_on"], "amount_cents": abs(int(row["amount_cents"])),
                "href": f"/transactions/{row['id']}",
            })

    if prefs["needs_review"]:
        row = db.query_one(
            """SELECT COUNT(*) AS n FROM transactions
                WHERE household_id = ? AND deleted_at IS NULL AND COALESCE(hidden, 0) = 0
                  AND (COALESCE(needs_review, 0) = 1 OR is_pending = 1)""", (hid,))
        count = int(row["n"]) if row else 0
        if count:
            out.append({
                "kind": "notify_review", "severity": "info",
                # One reminder a day, not one per count: the count is in the title and
                # the dashboard tray already tracks the exact number.
                "dedupe_key": _key("review", today.isoformat()),
                "title": f"{count} transaction{'' if count == 1 else 's'} to review",
                "detail": "Open the review queue", "amount_cents": None,
                "href": "/transactions?needs_review=1",
            })
    return out


def evaluate(hid: int, today: date | None = None) -> list[dict]:
    """Log every current event once. Returns the ones that were new this run."""
    today = today or db.local_today()
    fresh = []
    now = db.utcnow()
    with db.session_scope() as conn:
        for event in events(hid, today):
            cur = conn.execute(
                """INSERT INTO notification_log(household_id, dedupe_key, kind, title, detail,
                                                amount_cents, href, created_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(household_id, dedupe_key) DO NOTHING""",
                (hid, event["dedupe_key"], event["kind"], event["title"], event["detail"],
                 event["amount_cents"], event["href"], now),
            )
            if cur.rowcount:
                fresh.append(event)
    return fresh


def recent(hid: int, days: int = 7) -> list[dict]:
    """The logged events the bell still shows; read state comes from `alert_reads`."""
    since = (db.local_date_of(db.utcnow()) or db.local_today()) - timedelta(days=days)
    rows = db.query_all(
        """SELECT dedupe_key, kind, title, detail, amount_cents, href, created_at
             FROM notification_log WHERE household_id = ? AND created_at >= ?
            ORDER BY created_at DESC LIMIT 12""",
        (hid, since.isoformat()),
    )
    out = []
    for row in rows:
        out.append({
            "kind": row["kind"],
            "severity": "info",
            "title": row["title"],
            "detail": row["detail"] or "",
            "amount_cents": row["amount_cents"],
            "href": row["href"] or "/",
            "key": row["dedupe_key"],
        })
    return out


def session_gate(hid: int, kind: str) -> bool:
    """Whether one of the alert kinds is switched on (used by `alerts.evaluate`)."""
    prefs = get(hid)
    return bool(prefs.get(kind, 1))


def hook(hid: int) -> None:
    """Run after a bank sync. Never raises: a bell problem must not fail a sync."""
    try:
        evaluate(hid)
    except Exception:  # pragma: no cover - defensive, the sync path must survive
        pass


def prefs_json(hid: int) -> str:
    return json.dumps(get(hid))
