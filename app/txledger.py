"""The transactions workspace: day groups, the summary panel, saved views, merchants,
attachments and the activity log.

`app/spend.py` remains the one definition of spend and income. Everything here that
prints money calls it, so the right-hand panel and the day totals can never disagree
with the list, Reports or Home.

Nothing in this module writes a money column except through `txns`, which owns the
effective date, the transfer flag and the split rules.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import secrets
import sqlite3
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

from . import config, db, spend, txns

# ------------------------------------------------------------------ list shape
TABS = (
    ("all", "All"),
    ("review", "Needs review"),
    ("pending", "Pending"),
    ("splits", "Splits"),
    ("transfers", "Transfers"),
    ("hidden", "Hidden"),
)

SORTS = (
    ("date", "Date"),
    ("amount", "Amount"),
    ("merchant", "Merchant"),
    ("category", "Category"),
)

# The columns toggle. `date` and `amount` are always drawn: a ledger row without its
# date or its money is not a ledger row.
COLUMNS = (
    ("date", "Date", True),
    ("merchant", "Merchant", True),
    ("category", "Category", True),
    ("account", "Account", True),
    ("tags", "Tags", False),
    ("notes", "Notes", False),
)

DEFAULT_COLUMNS = tuple(key for key, _, on in COLUMNS if on)

RANGE_PRESETS = (
    ("this_month", "This month"),
    ("last_month", "Last month"),
    ("last_30", "Last 30 days"),
    ("last_90", "Last 90 days"),
    ("ytd", "Year to date"),
    ("last_year", "Last year"),
    ("all", "All time"),
    ("custom", "Custom"),
)


def columns_from(raw: str | None) -> list[str]:
    """The visible columns, always in the declared order, always with date + amount."""
    chosen = {part.strip() for part in (raw or "").split(",") if part.strip()}
    if not chosen:
        return list(DEFAULT_COLUMNS)
    out = [key for key, _, _ in COLUMNS if key in chosen]
    return out or list(DEFAULT_COLUMNS)


def sort_from(raw: str | None, direction: str | None = None) -> tuple[str, str]:
    key = (raw or "date").strip()
    if key not in {k for k, _ in SORTS}:
        key = "date"
    way = "asc" if (direction or "").strip().lower() == "asc" else "desc"
    return key, way


def tab_from(raw: str | None, filters: dict[str, Any]) -> str:
    tab = (raw or "").strip()
    if tab not in {k for k, _ in TABS}:
        # Old URLs that mean a tab still land on it: ?kind=transfer, ?pending=1.
        if filters.get("kind") == "transfer":
            tab = "transfers"
        elif filters.get("pending") == "1":
            tab = "pending"
        elif filters.get("hidden") == "1":
            tab = "hidden"
        elif filters.get("split") == "1":
            tab = "splits"
        else:
            tab = "all"
    return tab


# ------------------------------------------------------------------ dates
def _month_bounds(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    end = date(start.year + (start.month == 12), 1 if start.month == 12 else start.month + 1, 1) - timedelta(days=1)
    return start, end


def range_for(preset: str, today: date | None = None) -> tuple[str | None, str | None]:
    """``(from, to)`` for a preset. ``("", "")`` means no restriction."""
    today = today or db.local_today()
    preset = (preset or "all").strip()
    if preset == "this_month":
        start, end = _month_bounds(today)
        return start.isoformat(), end.isoformat()
    if preset == "last_month":
        start, _ = _month_bounds(today)
        prev = start - timedelta(days=1)
        start2, end2 = _month_bounds(prev)
        return start2.isoformat(), end2.isoformat()
    if preset in ("last_30", "last_90"):
        days = 30 if preset == "last_30" else 90
        return (today - timedelta(days=days - 1)).isoformat(), today.isoformat()
    if preset == "ytd":
        return date(today.year, 1, 1).isoformat(), today.isoformat()
    if preset == "last_year":
        return date(today.year - 1, 1, 1).isoformat(), date(today.year - 1, 12, 31).isoformat()
    return None, None


def range_label(preset: str) -> str:
    return dict(RANGE_PRESETS).get(preset, "All time")


# ------------------------------------------------------------------ grouping
def day_label(iso: str, today: date | None = None) -> str:
    today = today or db.local_today()
    try:
        day = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    if day.year == today.year:
        return f"{day.strftime('%A, %B')} {day.day}"
    return f"{day.strftime('%B')} {day.day}, {day.year}"


def group_by_day(rows: Iterable[dict], today: date | None = None) -> list[dict]:
    """Rows (already ordered) into day sections, each with its signed day total.

    The day total is every row's signed amount, transfers and hidden included — it is
    what moved on that day, not a spend figure. The summary panel is the spend figure.
    """
    groups: list[dict] = []
    index: dict[str, dict] = {}
    for row in rows:
        day = row.get("effective_on") or ""
        group = index.get(day)
        if group is None:
            group = {"day": day, "label": day_label(day, today), "total_cents": 0, "rows": []}
            index[day] = group
            groups.append(group)
        group["rows"].append(row)
        group["total_cents"] += int(row.get("amount_cents") or 0)
    return groups


def neighbour_ids(household_id: int, filters: dict[str, Any], row: dict,
                  sort: str = "date", direction: str = "desc") -> tuple[int | None, int | None]:
    """The ids either side of `row` in the *current* filter's order, for prev/next.

    A deep-linked transaction is usually not on the first page, so this asks the database
    rather than the rendered page. Two window queries, both on the same predicate.
    """
    where, params = txns._where(household_id, filters)
    order = txns.SORT_SQL.get(sort, spend.EFFECTIVE)
    way = "ASC" if str(direction).lower() == "asc" else "DESC"
    key = row.get(sort if sort in ("amount", "merchant") else "effective_on")
    if sort == "amount":
        key = int(row["amount_cents"])
    elif sort == "merchant":
        key = row.get("merchant") or ""
    elif sort == "category":
        key = row.get("category_name") or ""
    else:
        key = row.get("effective_on")
    # In a newest-first list "next" walks towards the older end and "previous" towards
    # the newer one; an ascending list is the mirror image.
    older = "<" if way == "DESC" else ">"
    newer = ">" if way == "DESC" else "<"
    back = "ASC" if way == "DESC" else "DESC"
    prev = db.query_one(
        f"SELECT t.id FROM transactions t WHERE {where} AND ({order}, t.id) {newer} (?, ?)"
        f" ORDER BY {order} {back}, t.id {back} LIMIT 1",
        tuple(params + [key, row["id"]]))
    nxt = db.query_one(
        f"SELECT t.id FROM transactions t WHERE {where} AND ({order}, t.id) {older} (?, ?)"
        f" ORDER BY {order} {way}, t.id {way} LIMIT 1", tuple(params + [key, row["id"]]))
    return (prev["id"] if prev else None, nxt["id"] if nxt else None)


# ------------------------------------------------------------------ summary panel
def panel(household_id: int, filters: dict[str, Any], today: date | None = None) -> dict:
    """The numbers in the right-hand Summary panel, on `spend.py`'s own row rule.

    Counts come from the list's predicate; the money comes from `spend.rows`, which
    drops pending, excluded/hidden and transfer rows exactly as Reports, Budget and
    Home do. That is why the panel and the list can differ by pending rows — and the
    footnote in the panel says so.
    """
    where, params = txns._where(household_id, filters)
    flow = spend.rows(household_id, where=where, params=tuple(params))
    totals = spend.totals_from_rows(flow)
    listed = db.query_one(
        "SELECT COUNT(*) AS n, MIN(t.posted_on) AS first_on, MAX(t.posted_on) AS last_on,"
        f"       MIN({spend.EFFECTIVE}) AS first_eff, MAX({spend.EFFECTIVE}) AS last_eff"
        f"  FROM transactions t WHERE {where}",
        tuple(params),
    ) or {"n": 0}

    biggest = None
    biggest_expense = None
    for row in flow:
        cents = int(row["amount_cents"])
        if biggest is None or abs(cents) > abs(int(biggest["amount_cents"])):
            biggest = row
        if cents < 0 and (biggest_expense is None or cents < int(biggest_expense["amount_cents"])):
            biggest_expense = row

    average = (totals["expense_cents"] // totals["expense_count"]) if totals["expense_count"] else 0
    return {
        "count": int(listed["n"] or 0),
        "money_count": totals["count"],
        "income_cents": totals["income_cents"],
        "spend_cents": totals["expense_cents"],
        "net_cents": totals["net_cents"],
        "average_cents": average,
        "first_on": listed["first_eff"] or listed["first_on"],
        "last_on": listed["last_eff"] or listed["last_on"],
        "largest": biggest,
        "largest_expense": biggest_expense,
    }


def list_sums(rows: Iterable[dict]) -> dict:
    """The same rule over the rendered page, for the reconciliation test."""
    income = spend_cents = 0
    for row in rows:
        if row.get("is_transfer") or row.get("excluded") or row.get("hidden") or row.get("is_pending"):
            continue
        cents = int(row.get("amount_cents") or 0)
        if row.get("category_kind") == "income" or (row.get("category_kind") is None and cents > 0):
            income += cents
        else:
            spend_cents -= cents
    return {"income_cents": income, "spend_cents": spend_cents, "net_cents": income - spend_cents}


# ------------------------------------------------------------------ facets
def facets(household_id: int, filters: dict[str, Any] | None = None) -> dict:
    """Everything the two-pane filter popover lists, with counts and group order."""
    cats = [dict(r) for r in db.query_all(
        """SELECT c.id, c.name, c.kind, c.group_name, c.is_system,
                  (SELECT COUNT(*) FROM transactions t WHERE t.category_id = c.id
                     AND t.deleted_at IS NULL) AS used
             FROM categories c WHERE c.household_id = ?
            ORDER BY c.kind, c.name COLLATE NOCASE""", (household_id,))]
    groups: dict[str, list] = {}
    for cat in cats:
        if cat["name"] == "Uncategorized":
            continue
        group = cat.get("group_name") or ("Income" if cat["kind"] == "income"
                                          else "Transfers" if cat["kind"] == "transfer" else "Other")
        groups.setdefault(group, []).append(cat)
    merchants = [dict(r) for r in db.query_all(
        """SELECT COALESCE(m.id, 0) AS id, COALESCE(m.name, t.merchant) AS name,
                  COUNT(*) AS n
             FROM transactions t LEFT JOIN merchants m ON m.id = t.merchant_id
            WHERE t.household_id = ? AND t.deleted_at IS NULL
            GROUP BY COALESCE(m.id, 0), COALESCE(m.name, t.merchant)
            ORDER BY n DESC, name COLLATE NOCASE LIMIT 400""", (household_id,))]
    accounts = [dict(r) for r in db.query_all(
        """SELECT a.id, COALESCE(a.display_name, a.name) AS name, COUNT(t.id) AS n
             FROM accounts a LEFT JOIN transactions t ON t.account_id = a.id AND t.deleted_at IS NULL
            WHERE a.household_id = ? AND a.archived_at IS NULL
            GROUP BY a.id ORDER BY name COLLATE NOCASE""", (household_id,))]
    tags = [dict(r) for r in db.query_all(
        """SELECT g.id, g.name, g.color, COUNT(tt.transaction_id) AS n
             FROM tags g LEFT JOIN transaction_tags tt ON tt.tag_id = g.id
            WHERE g.household_id = ? GROUP BY g.id ORDER BY n DESC, g.name COLLATE NOCASE""",
        (household_id,))]
    return {"groups": groups, "category_count": sum(len(v) for v in groups.values()),
            "merchants": merchants, "accounts": accounts, "tags": tags}


# ------------------------------------------------------------------ saved views
def list_views(household_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        "SELECT * FROM saved_views WHERE household_id = ? ORDER BY name COLLATE NOCASE",
        (household_id,))]


def get_view(household_id: int, view_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM saved_views WHERE id = ? AND household_id = ?",
                       (view_id, household_id))
    return dict(row) if row else None


def save_view(household_id: int, user_id: int | None, name: str, query: str) -> int:
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("Give the view a name.")
    now = db.utcnow()
    existing = db.query_one(
        "SELECT id FROM saved_views WHERE household_id = ? AND name = ? COLLATE NOCASE",
        (household_id, name))
    if existing:
        db.execute("UPDATE saved_views SET query = ?, updated_at = ? WHERE id = ?",
                   (query, now, existing["id"]))
        return int(existing["id"])
    with db.session_scope() as conn:
        cur = conn.execute(
            "INSERT INTO saved_views(household_id, user_id, name, query, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)", (household_id, user_id, name, query, now, now))
        return int(cur.lastrowid)


def rename_view(household_id: int, view_id: int, name: str) -> None:
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("Give the view a name.")
    db.execute("UPDATE saved_views SET name = ?, updated_at = ? WHERE id = ? AND household_id = ?",
               (name, db.utcnow(), view_id, household_id))


def delete_view(household_id: int, view_id: int) -> None:
    db.execute("DELETE FROM saved_views WHERE id = ? AND household_id = ?", (view_id, household_id))


# ------------------------------------------------------------------ activity log
VERBS = {
    "category": "Category changed",
    "merchant": "Merchant renamed",
    "notes": "Notes edited",
    "review": "Marked reviewed",
    "unreview": "Review cleared",
    "hide": "Hidden from reports",
    "unhide": "Shown in reports",
    "split": "Split edited",
    "unsplit": "Split removed",
    "delete": "Deleted",
    "restore": "Restored",
    "tags": "Tags changed",
    "owner": "Owner changed",
    "created": "Created",
    "attachment": "Attachment added",
    "duplicate": "Duplicated",
    "merge": "Merchant merged",
}


def log(household_id: int, txn_id: int, user_id: int | None, action: str, detail: str | None = None) -> None:
    db.execute(
        "INSERT INTO txn_activity(household_id, transaction_id, user_id, action, detail, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (household_id, txn_id, user_id, action[:40], (detail or "")[:200] or None, db.utcnow()))


def activity(household_id: int, txn_id: int, limit: int = 20) -> list[dict]:
    return [dict(r) for r in db.query_all(
        """SELECT a.*, COALESCE(u.display_name, u.email, 'Someone') AS who
             FROM txn_activity a LEFT JOIN users u ON u.id = a.user_id
            WHERE a.household_id = ? AND a.transaction_id = ?
            ORDER BY a.id DESC LIMIT ?""", (household_id, txn_id, limit))]


# ------------------------------------------------------------------ merchants
def normalize(name: str) -> str:
    text = (name or "").lower().strip()
    text = re.sub(r"^(sq|tst|pos|ach|ppd|web|tel|debit|credit|purchase|payment|pmt|ref)\b[\s*]*", "", text)
    text = re.sub(r"[^a-z0-9&'\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:80]


def shorten(name: str, head: int = 12, tail: int = 34) -> str:
    """A long statement name keeps its head and its tail — the mask lives at the end, and
    a pair of names that only differ there must still look different in a list."""
    text = (name or "").strip()
    if len(text) <= head + tail + 1:
        return text
    return f"{text[:head].rstrip()}…{text[-tail:].lstrip()}"


def letter_for(name: str) -> str:
    text = re.sub(r"[^A-Za-z0-9]", "", name or "")
    return (text[:1] or "?").upper()


def ensure_merchant(household_id: int, name: str) -> int | None:
    """One merchant row per normalised name; idempotent, so sync and import can call it."""
    clean = (name or "").strip()[:120]
    if not clean:
        return None
    norm = normalize(clean)
    if not norm:
        return None
    row = db.query_one("SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
                       (household_id, norm))
    if row:
        return int(row["id"])
    now = db.utcnow()
    with db.session_scope() as conn:
        cur = conn.execute(
            "INSERT INTO merchants(household_id, name, normalized, logo_letter, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(household_id, normalized) DO NOTHING",
            (household_id, clean, norm, letter_for(clean), now, now))
        if cur.lastrowid:
            return int(cur.lastrowid)
    row = db.query_one("SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
                       (household_id, norm))
    return int(row["id"]) if row else None


def link_transaction(household_id: int, txn_id: int, name: str | None = None) -> int | None:
    row = db.query_one("SELECT merchant FROM transactions WHERE id = ? AND household_id = ?",
                       (txn_id, household_id))
    if row is None:
        return None
    merchant_id = ensure_merchant(household_id, name or row["merchant"])
    if merchant_id:
        db.execute("UPDATE transactions SET merchant_id = ? WHERE id = ? AND household_id = ?",
                   (merchant_id, txn_id, household_id))
    return merchant_id


def merchant_rows(household_id: int, limit: int = 500) -> list[dict]:
    rows = [dict(r) for r in db.query_all(
        """SELECT m.id, m.name, m.logo_letter, m.recurring,
                  COUNT(t.id) AS n,
                  COALESCE(SUM(t.amount_cents), 0) AS total_cents,
                  MAX(COALESCE(t.authorized_on, t.posted_on)) AS last_on
             FROM merchants m
             LEFT JOIN transactions t ON t.merchant_id = m.id AND t.deleted_at IS NULL
            WHERE m.household_id = ?
            GROUP BY m.id ORDER BY n DESC, m.name COLLATE NOCASE LIMIT ?""",
        (household_id, limit))]
    for row in rows:
        row["letter"] = row["logo_letter"] or letter_for(row["name"])
    return rows


def merchant_count(household_id: int) -> int:
    row = db.query_one("SELECT COUNT(*) AS n FROM merchants WHERE household_id = ?", (household_id,))
    return int(row["n"]) if row else 0


def rename_merchant(household_id: int, merchant_id: int, name: str, *, user_id: int | None = None) -> int:
    """Rename a merchant and every transaction that points at it.

    The original statement (`raw_merchant`) is never touched: the bank's line stays
    recoverable, which is what the drawer's "Original statement" prints.
    """
    clean = (name or "").strip()[:120]
    if not clean:
        raise ValueError("The merchant needs a name.")
    row = db.query_one("SELECT * FROM merchants WHERE id = ? AND household_id = ?", (merchant_id, household_id))
    if row is None:
        raise ValueError("No such merchant.")
    norm = normalize(clean)
    clash = db.query_one("SELECT id FROM merchants WHERE household_id = ? AND normalized = ? AND id <> ?",
                         (household_id, norm, merchant_id))
    if clash:
        raise ValueError("Another merchant already has that name — merge the two instead.")
    now = db.utcnow()
    with db.session_scope() as conn:
        conn.execute("UPDATE merchants SET name = ?, normalized = ?, logo_letter = ?, updated_at = ?"
                     " WHERE id = ? AND household_id = ?",
                     (clean, norm, letter_for(clean), now, merchant_id, household_id))
        txn_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM transactions WHERE household_id = ? AND merchant_id = ?",
            (household_id, merchant_id))]
        for txn_id in txn_ids:
            conn.execute(
                "UPDATE transactions SET merchant = ?, raw_merchant = COALESCE(raw_merchant, merchant),"
                " updated_at = ? WHERE id = ? AND household_id = ?",
                (clean, now, txn_id, household_id))
    for txn_id in txn_ids:
        log(household_id, txn_id, user_id, "merge", f"{row['name']} → {clean}")
    return len(txn_ids)


def merge_merchants(household_id: int, from_id: int, to_id: int, *, user_id: int | None = None) -> int:
    """Move every transaction of one merchant onto another; undoable from the merge log."""
    if from_id == to_id:
        raise ValueError("Pick two different merchants.")
    source = db.query_one("SELECT * FROM merchants WHERE id = ? AND household_id = ?", (from_id, household_id))
    target = db.query_one("SELECT * FROM merchants WHERE id = ? AND household_id = ?", (to_id, household_id))
    if source is None or target is None:
        raise ValueError("No such merchant.")
    rows = [dict(r) for r in db.query_all(
        "SELECT id, merchant_id, merchant FROM transactions WHERE household_id = ? AND merchant_id = ?",
        (household_id, from_id))]
    if not rows:
        raise ValueError("That merchant has no transactions to move.")
    now = db.utcnow()
    with db.session_scope() as conn:
        conn.execute(
            "UPDATE transactions SET merchant_id = ?, merchant = ?,"
            " raw_merchant = COALESCE(raw_merchant, merchant), updated_at = ?"
            " WHERE household_id = ? AND merchant_id = ?",
            (to_id, target["name"], now, household_id, from_id))
        conn.execute(
            "INSERT INTO merchant_merges(household_id, from_merchant_id, to_merchant_id, moved_json, created_at)"
            " VALUES (?,?,?,?,?)",
            (household_id, from_id, to_id, json.dumps(rows), now))
    for row in rows:
        log(household_id, row["id"], user_id, "merge", f"{source['name']} → {target['name']}")
    return len(rows)


def merge_log(household_id: int, limit: int = 10) -> list[dict]:
    return [dict(r) for r in db.query_all(
        """SELECT g.*, f.name AS from_name, t.name AS to_name
             FROM merchant_merges g
             LEFT JOIN merchants f ON f.id = g.from_merchant_id
             LEFT JOIN merchants t ON t.id = g.to_merchant_id
            WHERE g.household_id = ? AND g.undone_at IS NULL
            ORDER BY g.id DESC LIMIT ?""", (household_id, limit))]


def undo_merge(household_id: int, merge_id: int, *, user_id: int | None = None) -> int:
    row = db.query_one("SELECT * FROM merchant_merges WHERE id = ? AND household_id = ?",
                       (merge_id, household_id))
    if row is None or row["undone_at"]:
        raise ValueError("That merge is not available to undo.")
    moved = json.loads(row["moved_json"] or "[]")
    now = db.utcnow()
    with db.session_scope() as conn:
        for item in moved:
            conn.execute(
                "UPDATE transactions SET merchant_id = ?, merchant = ?, updated_at = ?"
                " WHERE id = ? AND household_id = ?",
                (item["merchant_id"], item["merchant"], now,
                 item.get("txn_id") or item.get("id"), household_id))
        conn.execute("UPDATE merchant_merges SET undone_at = ? WHERE id = ?", (now, merge_id))
    return len(moved)


_DUP_CACHE: dict = {}
_DUP_TTL = 300.0

# Statement lines that name a *reference*, not a shop. Every cheque is a different payment,
# so "Check #1402" and "Check #1403" are not two spellings of one vendor — on the live
# ledger they were the entire 40-pair list. Same for a bare number and for the words a bank
# prints instead of a payee ("Payment", "Deposit"), which contain-match half the ledger.
_REFERENCE_NAME = re.compile(
    r"(?i)^(check|cheque|chk)\b"      # Check #1402, CHECK 2210, CHK 88
    r"|\bdraft\b"                      # DRAFT 1042
    r"|^withdrawal\b"                  # Withdrawal Trans To Loan ############1328
    r"|^teller cashed check\b"
)
_NUMERIC_NAME = re.compile(r"^[\d\s#*./-]+$")
_GENERIC_NAMES = frozenset({
    "payment", "payments", "deposit", "deposits", "withdrawal", "withdrawals",
    "transfer", "transfers", "purchase", "purchases", "check", "checks", "cheque",
    "debit", "credit", "atm", "pos", "ach", "fee", "fees", "interest", "refund",
    "adjustment", "misc", "unknown", "card", "online", "internet", "recurring",
})


def is_reference_name(name: str) -> bool:
    """True when a merchant name is a reference number or statement noise, not a vendor.

    Used to keep cheque numbers and bare ids out of the "might be the same vendor" list.
    It only filters *suggestions* — no merchant row is renamed, merged or deleted.
    """
    text = (name or "").strip()
    if not text:
        return True
    norm = normalize(text)
    if not norm:
        return True
    if _REFERENCE_NAME.search(text) or _REFERENCE_NAME.search(norm):
        return True
    if _NUMERIC_NAME.match(norm):
        return True
    return norm in _GENERIC_NAMES


def _digit_runs(text: str) -> list[str]:
    return re.findall(r"\d+", text or "")


def differs_only_by_digits(a: str, b: str) -> bool:
    """True when two names are identical once their numbers are removed *and* the numbers
    are what differs — "Zelle 123" vs "Zelle 456", "POS 4412" vs "POS 4413".

    A pair whose digit runs are the same ("7-eleven" vs "7 eleven") is a real duplicate of
    one shop, so it stays a suggestion.
    """
    runs_a, runs_b = _digit_runs(a), _digit_runs(b)
    if not runs_a or not runs_b or runs_a == runs_b:
        return False
    return (re.sub(r"\s+", " ", re.sub(r"\d+", "", a)).strip()
            == re.sub(r"\s+", " ", re.sub(r"\d+", "", b)).strip())


def possible_duplicates(household_id: int, threshold: float = 0.86) -> list[dict]:
    """Merchant pairs whose normalised names are similar enough to be one shop.

    Uses the normalised name (statement noise removed) and a similarity ratio, and
    also pairs a name with another that contains it as a whole word — "coffee shop"
    and "coffee shop 1234" are the same shop. Sorted by score, strongest first.
    Reference names (cheque numbers, bare ids, generic bank words) never take part.
    """
    rows = [dict(r) for r in db.query_all(
        """SELECT m.id, m.name, m.normalized, COUNT(t.id) AS n
             FROM merchants m LEFT JOIN transactions t ON t.merchant_id = m.id AND t.deleted_at IS NULL
            WHERE m.household_id = ? GROUP BY m.id ORDER BY n DESC LIMIT 600""", (household_id,))]
    # The pair loop is O(n²) over the merchant list (~950 on the live household) and the
    # Dashboard's tray and the ledger banner both ask on every page. Memoise on the names
    # themselves — a rename, merge or new merchant changes the digest and the next call
    # recomputes — and *not* on the database's mtime: the app writes a session heartbeat
    # on every request, so an mtime key never survives one page load.
    digest = hashlib.sha1("|".join(f"{r['id']}:{r['normalized']}" for r in rows)
                          .encode(), usedforsecurity=False).hexdigest()
    cache_key = (household_id, threshold, digest)
    hit = _DUP_CACHE.get(cache_key)
    if hit and time.time() - hit[0] < _DUP_TTL:
        return hit[1]
    # Cheque numbers and statement noise are not vendors: drop them before pairing, so they
    # cannot crowd the (capped) list with pairs nobody should merge.
    pair_rows = [row for row in rows if not is_reference_name(row["name"])]
    by_letter: dict[str, list[dict]] = {}
    for row in pair_rows:
        name = row["normalized"] or ""
        if name:
            by_letter.setdefault(name[0], []).append(row)
    candidates: list[tuple[dict, dict]] = []
    for group in by_letter.values():
        for i, left in enumerate(group):
            for right in group[i + 1:]:
                candidates.append((left, right))
    # A name that *contains* another can start with a different letter ("the coffee shop"
    # vs "coffee shop"), which the bucket would miss. Those are whole-word matches worth
    # 0.9 anyway, so pair them explicitly with a substring test (no ratio needed).
    contained: list[tuple[dict, dict]] = []
    lowered = [(row, row["normalized"]) for row in pair_rows if row["normalized"]]
    for row, name in lowered:
        if len(name) < 5:
            continue
        for other, other_name in lowered:
            if other["id"] != row["id"] and name in other_name and other_name[0] != name[0]:
                contained.append((row, other))
    # Character bigrams, computed once per merchant. Two names whose ratio clears 0.86
    # always share most of their bigrams (the weakest such pair on the live ledger scores
    # 0.71), so 0.55 is a safe prefilter that keeps SequenceMatcher off ~70% of the pairs.
    def _grams(text: str) -> set[str]:
        return {text[i:i + 2] for i in range(len(text) - 1)}

    grams = {row["id"]: _grams(row["normalized"] or "") for row in rows}
    pairs: list[dict] = []
    for left, right in candidates:
        a, b = left["normalized"], right["normalized"]
        if not a or not b or a == b:
            continue
        # Two names that differ only in their numbers are a reference, not a vendor.
        if differs_only_by_digits(a, b):
            continue
        longest = max(len(a), len(b))
        # Cheap band first: two names more than 40% apart in length are never one shop.
        if abs(len(a) - len(b)) > max(4, longest * 0.4):
            continue
        ga, gb = grams.get(left["id"]) or set(), grams.get(right["id"]) or set()
        if ga and gb:
            dice = 2 * len(ga & gb) / (len(ga) + len(gb))
            if dice < 0.55:
                continue
        score = SequenceMatcher(None, a, b).ratio()
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        if len(shorter) >= 5 and re.search(rf"\b{re.escape(shorter)}\b", longer):
            score = max(score, 0.9)
        if score >= threshold:
            pairs.append({"left": left, "right": right, "score": round(score, 3)})
    for left, right in contained:
        if left["id"] == right["id"]:
            continue
        if differs_only_by_digits(left["normalized"], right["normalized"]):
            continue
        pairs.append({"left": left, "right": right, "score": 0.9})
    # The containment pass can pair the same two merchants twice (once from each side).
    seen: set[tuple[int, int]] = set()
    unique: list[dict] = []
    for pair in pairs:
        key = (min(pair["left"]["id"], pair["right"]["id"]),
               max(pair["left"]["id"], pair["right"]["id"]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(pair)
    pairs = unique
    pairs.sort(key=lambda p: p["score"], reverse=True)
    result = pairs[:40]
    _DUP_CACHE[cache_key] = (time.time(), result)
    if len(_DUP_CACHE) > 8:
        _DUP_CACHE.clear()
        _DUP_CACHE[cache_key] = (time.time(), result)
    return result


# ------------------------------------------------------------------ attachments
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
ALLOWED_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}
MAX_ATTACHMENTS_PER_TXN = 10


class AttachmentError(ValueError):
    pass


def attachment_dir(household_id: int) -> Path:
    path = Path(config.DATA_DIR) / "attachments" / str(int(household_id))
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_attachment(household_id: int, txn_id: int, filename: str, content_type: str,
                    data: bytes, user_id: int | None = None) -> int:
    """Write one file under the data directory. Never trusts the client's type or name."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype not in ALLOWED_TYPES:
        raise AttachmentError("Only PNG, JPEG, WebP or PDF files can be attached.")
    if not data:
        raise AttachmentError("That file is empty.")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise AttachmentError("Attachments are limited to 5 MB.")
    count = db.query_one("SELECT COUNT(*) AS n FROM attachments WHERE transaction_id = ?", (txn_id,))
    if count and int(count["n"]) >= MAX_ATTACHMENTS_PER_TXN:
        raise AttachmentError("That transaction already has ten attachments.")
    clean_name = re.sub(r"[\r\n\t]", " ", (filename or "attachment")).strip()[:120] or "attachment"
    stored = f"{secrets.token_hex(16)}{ALLOWED_TYPES[ctype]}"
    path = attachment_dir(household_id) / stored
    path.write_bytes(data)
    with db.session_scope() as conn:
        cur = conn.execute(
            "INSERT INTO attachments(household_id, transaction_id, filename, stored_name, content_type,"
            " byte_size, uploaded_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (household_id, txn_id, clean_name, stored, ctype, len(data), user_id, db.utcnow()))
        attachment_id = int(cur.lastrowid)
    log(household_id, txn_id, user_id, "attachment", clean_name)
    return attachment_id


def attachments_for(txn_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        "SELECT * FROM attachments WHERE transaction_id = ? ORDER BY id", (txn_id,))]


def attachment(household_id: int, attachment_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM attachments WHERE id = ? AND household_id = ?",
                       (attachment_id, household_id))
    return dict(row) if row else None


def attachment_file(household_id: int, row: dict) -> Path:
    return attachment_dir(household_id) / row["stored_name"]


def delete_attachment(household_id: int, attachment_id: int) -> None:
    row = attachment(household_id, attachment_id)
    if not row:
        return
    try:
        attachment_file(household_id, row).unlink()
    except OSError:
        pass
    db.execute("DELETE FROM attachments WHERE id = ? AND household_id = ?", (attachment_id, household_id))


# ------------------------------------------------------------------ tags
DEFAULT_TAG_COLOR = "#e0b23c"


def tag_rows(household_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        """SELECT g.id, g.name, g.color, COUNT(tt.transaction_id) AS n
             FROM tags g LEFT JOIN transaction_tags tt ON tt.tag_id = g.id
            WHERE g.household_id = ? GROUP BY g.id ORDER BY n DESC, g.name COLLATE NOCASE""",
        (household_id,))]


def create_tag(household_id: int, name: str, color: str | None = None) -> int:
    clean = re.sub(r"\s+", " ", (name or "").strip())[:40]
    if not clean:
        raise ValueError("Give the tag a name.")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color or ""):
        color = DEFAULT_TAG_COLOR
    row = db.query_one("SELECT id FROM tags WHERE household_id = ? AND name = ? COLLATE NOCASE",
                       (household_id, clean))
    if row:
        return int(row["id"])
    with db.session_scope() as conn:
        cur = conn.execute("INSERT INTO tags(household_id, name, color) VALUES (?,?,?)",
                           (household_id, clean, color))
        return int(cur.lastrowid)


def rename_tag(household_id: int, tag_id: int, name: str, color: str | None = None) -> None:
    clean = re.sub(r"\s+", " ", (name or "").strip())[:40]
    if not clean:
        raise ValueError("Give the tag a name.")
    clash = db.query_one("SELECT id FROM tags WHERE household_id = ? AND name = ? COLLATE NOCASE AND id <> ?",
                         (household_id, clean, tag_id))
    if clash:
        raise ValueError("Another tag already has that name.")
    if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("Pick a colour like #e0b23c.")
    db.execute("UPDATE tags SET name = ?, color = COALESCE(?, color) WHERE id = ? AND household_id = ?",
               (clean, color, tag_id, household_id))


def delete_tag(household_id: int, tag_id: int) -> int:
    with db.session_scope() as conn:
        used = conn.execute("SELECT COUNT(*) FROM transaction_tags WHERE tag_id = ?", (tag_id,)).fetchone()[0]
        conn.execute("DELETE FROM tags WHERE id = ? AND household_id = ?", (tag_id, household_id))
        return int(used)


def add_tag(household_id: int, txn_id: int, name: str, user_id: int | None = None) -> int:
    tag_id = create_tag(household_id, name)
    db.execute("INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)",
               (txn_id, tag_id))
    log(household_id, txn_id, user_id, "tags", f"+{name.strip()}")
    return tag_id


def remove_tag(household_id: int, txn_id: int, tag_id: int, user_id: int | None = None) -> None:
    row = db.query_one("SELECT name FROM tags WHERE id = ? AND household_id = ?", (tag_id, household_id))
    db.execute("DELETE FROM transaction_tags WHERE transaction_id = ? AND tag_id = ?", (txn_id, tag_id))
    if row:
        log(household_id, txn_id, user_id, "tags", f"−{row['name']}")


# ------------------------------------------------------------------ misc
CATEGORY_EMOJI = {
    "income": "💵", "paycheck": "💼", "interest": "📈", "dividends": "📈", "refund": "↩️",
    "groceries": "🛒", "food": "🍽️", "dining": "🍽️", "coffee": "☕", "restaurant": "🍽️",
    "gas": "⛽", "transport": "🚗", "auto": "🚗", "parking": "🅿️", "housing": "🏠",
    "rent": "🏠", "mortgage": "🏠", "utilities": "💡", "internet": "🌐", "phone": "📱",
    "subscriptions": "🔁", "travel": "✈️", "shopping": "🛍️", "household": "🧺",
    "clothing": "👕", "electronics": "💻", "kids": "🧸", "childcare": "🧒", "school": "🎒",
    "education": "🎓", "health": "🩺", "medical": "🏥", "pharmacy": "💊", "fitness": "🏋️",
    "insurance": "🛡️", "taxes": "🧾", "fees": "🧾", "charity": "❤️", "gift": "🎁",
    "pets": "🐾", "transfer": "🔀", "uncategorized": "❓", "entertainment": "🎬",
    "golf": "⛳", "home": "🏠", "loan": "🏦",
}


def emoji_for(name: str | None, kind: str | None = None) -> str:
    """A category's glyph, matched on the first word it knows, else by kind."""
    text = (name or "").lower()
    for key, glyph in CATEGORY_EMOJI.items():
        if key in text:
            return glyph
    if kind == "income":
        return "💵"
    if kind == "transfer":
        return "🔀"
    return "🏷️"


def group_slug(name: str | None) -> str:
    """A stable class suffix for a category group, so its chip can carry a colour."""
    text = re.sub(r"[^a-z]+", "-", (name or "other").lower()).strip("-")
    return text or "other"


def category_groups(household_id: int) -> list[dict]:
    """Grouped category list for the picker: groups in their declared order."""
    groups = [dict(r) for r in db.query_all(
        "SELECT name, sort_order FROM category_groups WHERE household_id = ? ORDER BY sort_order, name",
        (household_id,))]
    cats = [dict(r) for r in db.query_all(
        """SELECT c.id, c.name, c.kind, c.group_name FROM categories c
            WHERE c.household_id = ? ORDER BY c.name COLLATE NOCASE""", (household_id,))]
    out = []
    for group in groups:
        members = [c for c in cats if c["group_name"] == group["name"]]
        if members:
            out.append({"name": group["name"], "categories": members})
    placed = {c["id"] for g in out for c in g["categories"]}
    rest = [c for c in cats if c["id"] not in placed]
    if rest:
        out.append({"name": "Other", "categories": rest})
    return out


def owner_label(household_id: int, person: int | None) -> str:
    if not person:
        return "Shared"
    row = db.query_one(
        "SELECT display_name FROM users WHERE household_id = ? AND id = ?", (household_id, person))
    if row and row["display_name"]:
        return row["display_name"]
    users = db.query_all("SELECT display_name FROM users WHERE household_id = ? ORDER BY id",
                         (household_id,))
    index = int(person) - 1
    if 0 <= index < len(users):
        return users[index]["display_name"] or f"Person {person}"
    return "Shared"


def member_rows(household_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        "SELECT id, display_name FROM users WHERE household_id = ? ORDER BY id", (household_id,))]


def count_needing_review(household_id: int) -> int:
    row = db.query_one(
        """SELECT COUNT(*) AS n FROM transactions t
            WHERE t.household_id = ? AND t.deleted_at IS NULL AND t.hidden = 0
              AND (t.is_pending = 1
                   OR (t.reviewed_at IS NULL
                       AND (t.category_id IS NULL
                            OR t.category_id IN (SELECT id FROM categories
                                                  WHERE household_id = ? AND name = 'Uncategorized'))))""",
        (household_id, household_id))
    return int(row["n"]) if row else 0


def first_of_month() -> str:
    return db.local_today().replace(day=1).isoformat()
