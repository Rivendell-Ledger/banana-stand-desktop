"""Recurring, seen as a month: what is paid, what is still due, and what is due when.

This module is the READ side of the Recurring page. `app/recurring.py` keeps the
detection, scheduling and matching maths — the one definition of "when is this due" and
"did the bank already settle it". Nothing here re-derives either:

    occurrences_between()  when a row falls in a month
    occurrence_paid()      whether a posted transaction already settled it

On top of those it adds the two facts the schedule cannot know — "skip this month" and
"I paid it by hand" — as per-occurrence marks, so the schedule row is never rewritten.

Money is integer cents. Income is positive, bills are positive magnitudes; the SIGN on a
rendered row comes from `kind`, and the totals add income as + and bills as − only where
the tile promises that.
"""
from __future__ import annotations

import calendar
import json
from datetime import date, timedelta

from . import budgets, categories, db, networth, recurring

GROUPS = (("overdue", "Overdue"), ("upcoming", "Upcoming"),
          ("later", "Later this month"), ("completed", "Completed"))
UPCOMING_DAYS = 7


# ---------------------------------------------------------------- marks
def marks(household_id: int, month: str | None = None) -> dict[tuple[int, str], set[str]]:
    """{(recurring_id, due_on): {'paid', 'skipped'}} — optionally inside one month."""
    sql = "SELECT recurring_id, due_on, state FROM recurring_marks WHERE household_id = ?"
    args: list = [household_id]
    if month:
        first, last = budgets.month_bounds(month)
        sql += " AND due_on BETWEEN ? AND ?"
        args += [first, last]
    out: dict[tuple[int, str], set[str]] = {}
    for row in db.query_all(sql, tuple(args)):
        out.setdefault((int(row["recurring_id"]), row["due_on"]), set()).add(row["state"])
    return out


def mark(household_id: int, recurring_id: int, due_on: str, state: str) -> None:
    if state not in ("paid", "skipped"):
        raise ValueError("Pick paid or skipped.")
    day = date.fromisoformat(due_on).isoformat()
    db.execute(
        "INSERT OR IGNORE INTO recurring_marks(household_id, recurring_id, due_on, state, created_at)"
        " VALUES (?,?,?,?,?)", (household_id, recurring_id, day, state, db.utcnow()))


def unmark(household_id: int, recurring_id: int, due_on: str, state: str) -> None:
    db.execute("DELETE FROM recurring_marks WHERE household_id = ? AND recurring_id = ?"
               " AND due_on = ? AND state = ?", (household_id, recurring_id, due_on, state))


def skip_next(household_id: int, recurring_id: int) -> str:
    """Skip the row's next real occurrence (the one the page shows)."""
    row = recurring.get(household_id, recurring_id)
    if row is None:
        raise ValueError("That recurring item is gone.")
    due = row["due_on"] or row["next_due_on"]
    mark(household_id, recurring_id, due, "skipped")
    return due


# ---------------------------------------------------------------- trash (undo)
def delete_with_undo(household_id: int, recurring_id: int) -> int:
    row = recurring.get(household_id, recurring_id)
    if row is None:
        raise ValueError("That recurring item is gone.")
    row.pop("due_on", None)
    payload = json.dumps(row, default=str)
    trash_id = db.execute(
        "INSERT INTO recurring_trash(household_id, payload, created_at) VALUES (?,?,?)",
        (household_id, payload, db.utcnow()))
    recurring.delete(household_id, recurring_id)
    return int(trash_id)


def restore(household_id: int, trash_id: int) -> int:
    row = db.query_one("SELECT * FROM recurring_trash WHERE household_id = ? AND id = ?",
                       (household_id, trash_id))
    if row is None:
        raise ValueError("Nothing left to restore.")
    data = json.loads(row["payload"])
    now = db.utcnow()
    new_id = db.execute(
        """INSERT INTO recurring(household_id, name, merchant_key, series, account_id, category_id,
               cadence, interval_days, anchor_day, amount_cents, amount_varies, kind,
               next_due_on, last_seen_on, confidence, status, notes, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (household_id, data.get("name") or "Recurring", data.get("merchant_key") or "",
         int(data.get("series") or 0), data.get("account_id"), data.get("category_id"),
         data.get("cadence") or "monthly", int(data.get("interval_days") or 30),
         data.get("anchor_day"), int(data.get("amount_cents") or 0),
         int(data.get("amount_varies") or 0), data.get("kind") or "bill",
         data.get("next_due_on") or db.local_today().isoformat(), data.get("last_seen_on"),
         int(data.get("confidence") or 100), data.get("status") or "confirmed",
         data.get("notes"), data.get("created_at") or now, now))
    db.execute("DELETE FROM recurring_trash WHERE id = ?", (trash_id,))
    return int(new_id)


def trash(household_id: int) -> list[dict]:
    rows = db.query_all("SELECT * FROM recurring_trash WHERE household_id = ? ORDER BY id DESC LIMIT 5",
                        (household_id,))
    out = []
    for row in rows:
        try:
            data = json.loads(row["payload"])
        except ValueError:
            data = {}
        out.append({"id": row["id"], "name": data.get("name") or "Recurring",
                    "kind": data.get("kind") or "bill",
                    "amount_cents": int(data.get("amount_cents") or 0)})
    return out


# ---------------------------------------------------------------- paid?
def settled(household_id: int, row: dict, due: date, marked: dict | None = None) -> dict:
    """Whether one occurrence is paid, skipped, or still owed — and why."""
    mark_states = (marked or {}).get((int(row["id"]), due.isoformat()), set())
    if "skipped" in mark_states:
        return {"paid": False, "skipped": True, "manual": False}
    if "paid" in mark_states:
        return {"paid": True, "skipped": False, "manual": True}
    # The bank's own row is the best evidence; only ask when it is unpaid.
    hit = recurring.occurrence_paid(household_id, row, due)
    return {"paid": hit, "skipped": False, "manual": False}


def _relative(due: date, today: date) -> str:
    delta = (due - today).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta == -1:
        return "yesterday"
    if delta > 0:
        return f"in {delta} days"
    return f"{abs(delta)} days ago"


def _chip(due: date, today: date, state: dict) -> str:
    if state["skipped"]:
        return "skipped"
    if state["paid"]:
        return "paid"
    if due < today:
        return "overdue"
    return "due"


_EMOJI_HINTS = (
    ("home", "🏠"), ("rent", "🏠"), ("mortgage", "🏠"), ("internet", "🌐"),
    ("phone", "📱"), ("mobile", "📱"), ("electric", "💡"), ("power", "💡"),
    ("gas", "🔥"), ("water", "💧"), ("insurance", "🛡️"), ("netflix", "🎬"),
    ("spotify", "🎵"), ("apple", "🍎"), ("gym", "🏋️"), ("salary", "💼"),
    ("payroll", "💼"), ("paycheck", "💼"), ("tax", "🧾"), ("car", "🚗"),
    ("auto", "🚗"), ("loan", "🏦"), ("bank", "🏦"), ("storage", "📦"),
    ("child", "🧸"), ("school", "🎓"), ("daycare", "🧸"),
)


def category_emoji(name: str) -> str:
    low = (name or "").lower()
    for word, glyph in _EMOJI_HINTS:
        if word in low:
            return glyph
    return ""


def _cadence(row: dict) -> str:
    return recurring.CADENCES.get(row.get("cadence") or "monthly", ("Monthly", 30))[0]


def _initial(name: str) -> str:
    text = (name or "").strip()
    return text[:1].upper() if text else "R"


def month_items(household_id: int, month: str, today: date | None = None) -> list[dict]:
    """Every occurrence of every live row inside `month`.

    Suggested rows are excluded on purpose: a suggestion is a question, not a bill, and
    counting it here is how the same rent gets subtracted twice.
    """
    today = today or db.local_today()
    start, end = (date.fromisoformat(x) for x in budgets.month_bounds(month))
    cats = {c["id"]: c for c in categories.list_categories(household_id)}
    accts = {a["id"]: a for a in networth.list_accounts(household_id)}
    marked = marks(household_id, month)
    out: list[dict] = []
    for row in recurring.list_recurring(household_id):
        if row["status"] != "confirmed":
            continue
        for due in recurring.occurrences_between(row, start, end):
            state = settled(household_id, row, due, marked)
            account = accts.get(row["account_id"]) or {}
            cat = cats.get(row["category_id"]) or {}
            cat_name = cat.get("name") or ""
            out.append({
                "id": row["id"],
                "name": row["name"],
                "initial": _initial(row["name"]),
                "kind": row["kind"],
                "cadence": _cadence(row),
                "due": due,
                "due_iso": due.isoformat(),
                "due_label": due.strftime("%b ") + str(due.day),
                "rel": _relative(due, today),
                "paid": state["paid"],
                "skipped": state["skipped"],
                "manual": state["manual"],
                "chip": _chip(due, today, state),
                "account": networth.account_label(account) if account else "No account",
                "account_type": (account.get("type") or ""),
                "category": cat_name,
                "emoji": category_emoji(cat_name),
                "amount_cents": int(row["amount_cents"]),
                "varies": bool(row["amount_varies"]),
            })
    out.sort(key=lambda r: (r["due_iso"], r["name"].lower()))
    return out


def month_panel(household_id: int, month: str, today: date | None = None) -> dict:
    """The Monthly tab: summary tiles, three groups, and the calendar grid."""
    today = today or db.local_today()
    items = month_items(household_id, month, today)
    # A skipped occurrence is not this month's money either way: it stays visible in the
    # Completed group (with its own chip) but never moves a tile.
    income = [i for i in items if i["kind"] == "income" and not i["skipped"]]
    bills = [i for i in items if i["kind"] == "bill" and not i["skipped"]]
    income_total = sum(i["amount_cents"] for i in income)
    income_received = sum(i["amount_cents"] for i in income if i["paid"])
    expense_total = sum(i["amount_cents"] for i in bills)
    expense_paid = sum(i["amount_cents"] for i in bills if i["paid"])
    card_bills = sum(i["amount_cents"] for i in bills if i["account_type"] == "credit_card")
    groups = {key: [] for key, _ in GROUPS}
    for item in items:
        if item["paid"] or item["skipped"]:
            groups["completed"].append(item)
        elif item["due"] < today:
            # Past, unpaid and not skipped: it is overdue, not "upcoming". Mixing the two
            # hid a month of missed bills inside a heading that promised the future.
            groups["overdue"].append(item)
        elif item["due"] <= today + timedelta(days=UPCOMING_DAYS):
            groups["upcoming"].append(item)
        else:
            groups["later"].append(item)
    by_day: dict[str, list[dict]] = {}
    for item in items:
        by_day.setdefault(item["due_iso"], []).append(item)
    today_iso = today.isoformat()
    weeks: list[list[dict | None]] = []
    for week in budgets.month_grid(month):
        cells: list[dict | None] = []
        for cell in week:
            if cell is None:
                cells.append(None)
                continue
            day_items = by_day.get(cell["iso"], [])
            cells.append({
                **cell,
                "items": day_items,
                "income_cents": sum(i["amount_cents"] for i in day_items if i["kind"] == "income"),
                "expense_cents": sum(i["amount_cents"] for i in day_items if i["kind"] == "bill"),
                "is_today": cell["iso"] == today_iso,
            })
        weeks.append(cells)
    return {
        "month": month,
        "label": budgets.month_label(month),
        "prev": budgets.shift_month(month, -1),
        "next": budgets.shift_month(month, 1),
        "is_current": month == budgets.month_key(),
        "items": items,
        "counts": {k: len(v) for k, v in groups.items()},
        "groups": [{"key": key, "label": label, "rows": groups[key]} for key, label in GROUPS],
        "tiles": {
            "income_total_cents": income_total,
            "income_received_cents": income_received,
            "income_remaining_cents": max(0, income_total - income_received),
            "expense_total_cents": expense_total,
            "expense_paid_cents": expense_paid,
            "expense_remaining_cents": max(0, expense_total - expense_paid),
            "card_bills_cents": card_bills,
            "card_bills_count": sum(1 for i in bills if i["account_type"] == "credit_card"),
            "net_cents": income_total - expense_total,
        },
        "weeks": weeks,
        "review_count": review_count(household_id),
        "mismatch": _budget_check(household_id, month, expense_total),
    }


def _budget_check(household_id: int, month: str, expense_total: int) -> dict | None:
    """Bills scheduled vs the month's expense budget: two different questions.

    Recurring says "what comes around"; Budget says "what you plan to spend". They are
    not supposed to match, but a household reading both wants the difference named
    rather than two silent numbers. Neither total is used for spend — spend.py owns
    that — so nothing is double counted by showing this.
    """
    try:
        grid = budgets.grid(household_id, month)
    except Exception:
        return None
    planned = sum(int(r["budget_cents"]) for r in grid.get("rows", []))
    if not planned:
        return None
    return {"planned_cents": planned, "recurring_cents": expense_total,
            "difference_cents": planned - expense_total}


def review_count(household_id: int) -> int:
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM recurring WHERE household_id = ? AND status = 'suggested'",
        (household_id,))
    return int(row["n"]) if row else 0


def review_queue(household_id: int) -> list[dict]:
    """Stored suggestions, ready to accept, ignore, or re-cadence."""
    cats = {c["id"]: c for c in categories.list_categories(household_id)}
    accts = {a["id"]: a for a in networth.list_accounts(household_id)}
    out = []
    for row in recurring.list_recurring(household_id, status="suggested"):
        account = accts.get(row["account_id"]) or {}
        cat = cats.get(row["category_id"]) or {}
        out.append({
            **row,
            "cadence_label": _cadence(row),
            "account": networth.account_label(account) if account else "No account",
            "category": cat.get("name") or "",
            "confidence": int(row.get("confidence") or 0),
        })
    return out


def manage_rows(household_id: int) -> list[dict]:
    """Every tracked row, for Manage recurring (active first, then paused, then ended)."""
    cats = {c["id"]: c for c in categories.list_categories(household_id)}
    accts = {a["id"]: a for a in networth.list_accounts(household_id)}
    order = {"confirmed": 0, "paused": 1, "suggested": 2, "ignored": 3, "ended": 4}
    rows = sorted(recurring.list_recurring(household_id),
                  key=lambda r: (order.get(r["status"], 9), r["kind"], r["next_due_on"], r["name"].lower()))
    out = []
    for row in rows:
        account = accts.get(row["account_id"]) or {}
        cat = cats.get(row["category_id"]) or {}
        out.append({
            **row,
            "kind_label": "Income" if row["kind"] == "income" else "Bill",
            "cadence_label": _cadence(row),
            "account": networth.account_label(account) if account else "",
            "category": cat.get("name") or "",
            "paused": row["status"] == "paused",
            "status_label": {"confirmed": "Active", "paused": "Paused", "suggested": "To review",
                             "ignored": "Ignored", "ended": "Ended"}.get(row["status"], row["status"]),
        })
    return out
