"""Savings goals: targets, progress, and the monthly pace needed to arrive on time."""
from __future__ import annotations

import math
from datetime import date, timedelta

from . import db

STATUSES = [("active", "Active"), ("achieved", "Achieved"), ("paused", "Paused")]


def list_goals(household_id: int, include_finished: bool = True) -> list[dict]:
    sql = "SELECT * FROM goals WHERE household_id = ?"
    if not include_finished:
        sql += " AND status = 'active'"
    sql += " ORDER BY status = 'achieved', COALESCE(target_date, '9999-12-31'), name"
    return [progress(dict(r)) for r in db.query_all(sql, (household_id,))]


def get(household_id: int, goal_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM goals WHERE household_id = ? AND id = ?", (household_id, goal_id))
    return progress(dict(row)) if row else None


def progress(goal: dict, today: date | None = None) -> dict:
    today = today or db.local_today()
    target = max(0, int(goal["target_cents"]))
    saved = max(0, int(goal["saved_cents"]))
    remaining = max(0, target - saved)
    pct = (saved / target * 100) if target else 0.0
    months_left = None
    monthly_needed = None
    if goal.get("target_date"):
        try:
            due = date.fromisoformat(goal["target_date"])
        except ValueError:
            due = None
        if due:
            days = (due - today).days
            months_left = max(0.0, days / 30.44)
            monthly_needed = int(math.ceil(remaining / months_left)) if months_left > 0.1 else remaining
    goal = dict(goal)
    goal.update({
        "saved_cents": saved,
        "target_cents": target,
        "remaining_cents": remaining,
        "pct": min(100.0, pct),
        "months_left": months_left,
        "monthly_needed_cents": monthly_needed,
        "is_done": saved >= target and target > 0,
        "on_track": _on_track(goal, saved, target, today),
    })
    return goal


def _on_track(goal: dict, saved: int, target: int, today: date) -> bool | None:
    if not goal.get("target_date") or target <= 0:
        return None
    try:
        due = date.fromisoformat(goal["target_date"])
        started = date.fromisoformat((goal.get("created_at") or "")[:10])
    except ValueError:
        return None
    span = (due - started).days
    if span <= 0:
        return saved >= target
    elapsed = max(0, (today - started).days)
    expected = target * min(1.0, elapsed / span)
    return saved >= expected * 0.95


def create(household_id: int, name: str, target_cents: int, target_date: str | None = None,
           account_id: int | None = None, notes: str | None = None,
           kind: str = "save", emoji: str = "", monthly_cents: int = 0,
           start_cents: int = 0) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the goal a name.")
    if target_cents <= 0:
        raise ValueError("Set a target above zero.")
    if target_date:
        try:
            date.fromisoformat(target_date)
        except ValueError as exc:
            raise ValueError("Pick a valid target date.") from exc
    if kind not in ("save", "debt"):
        kind = "save"
    now = db.utcnow()
    return db.execute(
        """INSERT INTO goals(household_id, name, target_cents, saved_cents, target_date, account_id,
               notes, status, kind, emoji, monthly_cents, start_cents, created_at, updated_at)
           VALUES (?,?,?,0,?,?,?,'active',?,?,?,?,?,?)""",
        (household_id, name[:60], int(target_cents), target_date, account_id, notes,
         kind, (emoji or "")[:8], max(0, int(monthly_cents)), max(0, int(start_cents)), now, now),
    )


def update(household_id: int, goal_id: int, **fields) -> None:
    allowed = {"name", "target_cents", "saved_cents", "target_date", "account_id", "notes",
               "status", "kind", "emoji", "monthly_cents", "start_cents"}
    sets, args = [], []
    for key, value in fields.items():
        if key in allowed:
            sets.append(f"{key} = ?")
            args.append(value)
    if not sets:
        return
    sets.append("updated_at = ?")
    args.append(db.utcnow())
    args.extend([household_id, goal_id])
    db.execute(f"UPDATE goals SET {', '.join(sets)} WHERE household_id = ? AND id = ?", tuple(args))
    row = db.query_one("SELECT * FROM goals WHERE id = ?", (goal_id,))
    if row and row["saved_cents"] >= row["target_cents"] and row["status"] == "active":
        db.execute("UPDATE goals SET status = 'achieved', achieved_at = ? WHERE id = ?", (db.utcnow(), goal_id))


def contribute(household_id: int, goal_id: int, cents: int, occurred_on: str | None = None,
               note: str | None = None) -> dict:
    goal = db.query_one("SELECT * FROM goals WHERE household_id = ? AND id = ?", (household_id, goal_id))
    if goal is None:
        raise ValueError("Goal not found.")
    amount = int(cents)
    if amount <= 0:
        raise ValueError("Enter an amount above zero.")
    today = db.local_now().date()
    day = occurred_on or today.isoformat()
    try:
        when = date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError("Pick a valid date.") from exc
    if when > today:
        raise ValueError("A contribution cannot be dated in the future.")
    now = db.utcnow()
    db.execute(
        """INSERT INTO goal_contributions(household_id, goal_id, amount_cents, occurred_on, note, created_at)
           VALUES (?,?,?,?,?,?)""",
        (household_id, goal_id, amount, day, note, now),
    )
    new_saved = max(0, int(goal["saved_cents"]) + amount)
    status = "achieved" if new_saved >= goal["target_cents"] else goal["status"]
    db.execute(
        "UPDATE goals SET saved_cents = ?, status = ?, achieved_at = ?, updated_at = ? WHERE id = ?",
        (new_saved, status, now if status == "achieved" else goal["achieved_at"], now, goal_id),
    )
    return {"saved_cents": new_saved, "achieved": status == "achieved"}


def contributions(household_id: int, goal_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        """SELECT * FROM goal_contributions WHERE household_id = ? AND goal_id = ?
           ORDER BY occurred_on DESC, id DESC""", (household_id, goal_id))]


def delete(household_id: int, goal_id: int) -> None:
    db.execute("DELETE FROM goals WHERE household_id = ? AND id = ?", (household_id, goal_id))

# ---------------------------------------------------------------- P4b: allocations, pace
# A goal's current amount is money that is really there: contributions recorded by hand
# (`saved_cents`), balances the household has *earmarked* on an account
# (`goal_allocations`), minus what has been spent out of the goal (a transaction whose
# `goal_id` points here). The account's own balance is never changed by an allocation —
# earmarking is a label on money that already exists, so the page refuses to label more
# of an account than the account actually holds.
EMOJIS = ("🏦", "🏖️", "🚗", "🏠", "🎓", "💍", "🧸", "🛡️", "✈️", "💻", "🎁", "🐣")


def allocations(household_id: int, goal_id: int | None = None) -> list[dict]:
    from . import networth
    sql = ("SELECT a.*, acct.name AS account_name, acct.display_name, acct.current_balance_cents,"
           " acct.type AS account_type FROM goal_allocations a"
           " JOIN accounts acct ON acct.id = a.account_id"
           " WHERE a.household_id = ?")
    args: list = [household_id]
    if goal_id is not None:
        sql += " AND a.goal_id = ?"
        args.append(goal_id)
    sql += " ORDER BY a.created_at, a.id"
    rows = [dict(r) for r in db.query_all(sql, tuple(args))]
    for row in rows:
        row["account"] = networth.account_label(row)
    return rows


def allocated_by_account(household_id: int) -> dict[int, int]:
    rows = db.query_all(
        "SELECT account_id, SUM(amount_cents) AS total FROM goal_allocations"
        " WHERE household_id = ? GROUP BY account_id", (household_id,))
    return {int(r["account_id"]): int(r["total"] or 0) for r in rows}


def allocated_total(household_id: int, goal_id: int) -> int:
    row = db.query_one(
        "SELECT COALESCE(SUM(amount_cents), 0) AS total FROM goal_allocations"
        " WHERE household_id = ? AND goal_id = ?", (household_id, goal_id))
    return int(row["total"] or 0) if row else 0


def spent_from_goal(household_id: int) -> dict[int, int]:
    """Spending a transaction took OUT of a goal (P2's `transactions.goal_id`)."""
    rows = db.query_all(
        "SELECT goal_id, SUM(-amount_cents) AS total FROM transactions"
        " WHERE household_id = ? AND goal_id IS NOT NULL AND deleted_at IS NULL"
        "   AND amount_cents < 0 AND is_transfer = 0 GROUP BY goal_id", (household_id,))
    return {int(r["goal_id"]): int(r["total"] or 0) for r in rows}


def allocate(household_id: int, goal_id: int, account_id: int, cents: int,
             note: str | None = None) -> int:
    from . import networth
    amount = int(cents)
    if amount <= 0:
        raise ValueError("Enter an amount above zero.")
    goal = db.query_one("SELECT * FROM goals WHERE household_id = ? AND id = ?", (household_id, goal_id))
    if goal is None:
        raise ValueError("Goal not found.")
    account = db.query_one("SELECT * FROM accounts WHERE household_id = ? AND id = ?",
                           (household_id, account_id))
    if account is None:
        raise ValueError("Account not found.")
    if networth.is_liability(account["type"]):
        raise ValueError("Allocate from an asset account, not a liability.")
    balance = max(0, int(account["current_balance_cents"] or 0))
    already = allocated_by_account(household_id).get(account_id, 0)
    if already + amount > balance:
        raise ValueError(
            f"That is more than {networth.account_label(dict(account))} has left to earmark.")
    return int(db.execute(
        "INSERT INTO goal_allocations(household_id, goal_id, account_id, amount_cents, note, created_at)"
        " VALUES (?,?,?,?,?,?)", (household_id, goal_id, account_id, amount, note, db.utcnow())))


def release(household_id: int, allocation_id: int) -> None:
    db.execute("DELETE FROM goal_allocations WHERE household_id = ? AND id = ?",
               (household_id, allocation_id))


def allocation_options(household_id: int) -> list[dict]:
    """Asset accounts with their un-earmarked balance — what Allocate funds may offer."""
    from . import networth
    used = allocated_by_account(household_id)
    out = []
    for account in networth.list_accounts(household_id):
        if account.get("is_liability"):
            continue
        balance = max(0, int(account["current_balance_cents"] or 0))
        free = balance - used.get(account["id"], 0)
        if balance <= 0:
            continue
        out.append({"id": account["id"], "label": networth.account_label(account),
                    "balance_cents": balance, "free_cents": max(0, free)})
    return out


def pace_pct(goal: dict, today: date) -> float | None:
    """Where a linear plan should be today, as a percent of the target."""
    if not goal.get("target_date"):
        return None
    try:
        due = date.fromisoformat(goal["target_date"])
        started = date.fromisoformat((goal.get("created_at") or "")[:10])
    except ValueError:
        return None
    span = (due - started).days
    if span <= 0:
        return 100.0
    elapsed = max(0, (today - started).days)
    return round(min(100.0, elapsed / span * 100), 1)


def status_for(done: bool, pct: float, pace: float | None) -> str:
    """On track | At risk | Completed | Behind — pace decides, never a guess."""
    if done:
        return "completed"
    if pace is None:
        return "no-deadline"
    gap = pct - pace
    if gap >= 0:
        return "on-track"
    if gap >= -5:
        return "at-risk"
    return "behind"


def projected_completion(goal: dict, total_cents: int, monthly_cents: int,
                         today: date) -> str | None:
    """When this goal lands at the current rate — or None when there is no rate yet."""
    remaining = max(0, int(goal["target_cents"]) - int(total_cents))
    if remaining == 0:
        return today.isoformat()
    rate = int(monthly_cents or 0)
    if rate <= 0:
        return None
    months = remaining / rate
    days = int(round(months * 30.44))
    return (today + timedelta(days=days)).isoformat()


def monthly_rate(goal: dict, total_cents: int, today: date) -> int:
    """The planned monthly amount, else the rate the history actually shows."""
    if int(goal.get("monthly_cents") or 0) > 0:
        return int(goal["monthly_cents"])
    try:
        started = date.fromisoformat((goal.get("created_at") or "")[:10])
    except ValueError:
        return 0
    months = max(1.0, (today - started).days / 30.44)
    return int(total_cents / months) if total_cents > 0 else 0


def card(household_id: int, goal: dict, today: date | None = None) -> dict:
    """One goal as the page draws it: amount, pace tick, status, projection."""
    from . import networth
    today = today or db.local_today()
    out = dict(goal)
    target = max(0, int(goal["target_cents"]))
    kind = goal.get("kind") or "save"
    owed = None
    if kind == "debt" and goal.get("account_id"):
        account = db.query_one("SELECT * FROM accounts WHERE household_id = ? AND id = ?",
                               (household_id, goal["account_id"]))
        if account:
            owed = abs(int(account["current_balance_cents"] or 0))
    if kind == "debt" and owed is not None:
        start = max(int(goal.get("start_cents") or 0), owed, target)
        total = max(0, start - owed)
        remaining = owed
        pct = (total / target * 100) if target else 0.0
        detail = {"owed_cents": owed, "start_cents": start}
    else:
        allocated = allocated_total(household_id, goal["id"])
        spent = spent_from_goal(household_id).get(int(goal["id"]), 0)
        total = max(0, int(goal["saved_cents"]) + allocated - spent)
        remaining = max(0, target - total)
        pct = (total / target * 100) if target else 0.0
        detail = {"allocated_cents": allocated, "spent_cents": spent,
                  "contributed_cents": int(goal["saved_cents"])}
    pct = max(0.0, min(100.0, pct))
    done = target > 0 and total >= target
    pace = pace_pct(goal, today)
    months_left = None
    monthly_needed = None
    if goal.get("target_date"):
        try:
            due = date.fromisoformat(goal["target_date"])
            months_left = max(0.0, (due - today).days / 30.44)
            monthly_needed = int(math.ceil(remaining / months_left)) if months_left > 0.1 else remaining
        except ValueError:
            pass
    rate = monthly_rate(out, total, today)
    out.update({
        "kind": kind,
        "target_cents": target,
        "total_cents": total,
        "remaining_cents": remaining,
        "pct": pct,
        "pace_pct": pace,
        "pace_status": status_for(done, pct, pace),
        "is_done": done,
        "months_left": months_left,
        "monthly_needed_cents": monthly_needed,
        "monthly_cents": rate,
        "projected_on": projected_completion(goal, total, rate, today),
        "emoji": goal.get("emoji") or ("🏦" if kind == "save" else "💳"),
        "allocations": allocations(household_id, goal["id"]) if kind != "debt" else [],
        **detail,
    })
    return out


def cards(household_id: int, kind: str = "save") -> list[dict]:
    rows = db.query_all(
        "SELECT * FROM goals WHERE household_id = ? AND COALESCE(kind,'save') = ?"
        " ORDER BY status = 'achieved', COALESCE(target_date, '9999-12-31'), name", (household_id, kind))
    return [card(household_id, dict(r)) for r in rows]


def activity(household_id: int, goal_id: int) -> list[dict]:
    """Contributions, allocations and spending out of the goal, newest first."""
    out = []
    for row in contributions(household_id, goal_id):
        out.append({"kind": "contribution", "on": row["occurred_on"],
                    "amount_cents": int(row["amount_cents"]), "note": row.get("note") or "",
                    "label": "Added"})
    for row in allocations(household_id, goal_id):
        out.append({"kind": "allocation", "on": (row.get("created_at") or "")[:10],
                    "amount_cents": int(row["amount_cents"]), "note": row["account"],
                    "label": "Earmarked"})
    rows = db.query_all(
        "SELECT id, COALESCE(authorized_on, posted_on) AS on_date, merchant, amount_cents FROM transactions"
        " WHERE household_id = ? AND goal_id = ? AND deleted_at IS NULL AND amount_cents < 0"
        " ORDER BY on_date DESC, id DESC LIMIT 40", (household_id, goal_id))
    for row in rows:
        out.append({"kind": "spend", "on": row["on_date"], "amount_cents": -int(row["amount_cents"]),
                    "note": row["merchant"], "label": "Spent from goal"})
    out.sort(key=lambda r: (r["on"], r["amount_cents"]), reverse=True)
    return out


def dashboard_cards(household_id: int, limit: int = 3) -> list[dict]:
    """The Goals card P5 draws on the Dashboard: active goals, closest to done first."""
    rows = [c for c in cards(household_id, "save") if c.get("status") != "paused"]
    rows.sort(key=lambda c: (c["is_done"], -c["pct"]))
    return rows[:limit]
