"""The Dashboard: card registry, saved layout, the needs-attention tray and the recap.

Every number on this page is read from the module that already owns it — `spend`,
`networth`, `budgets`, `cashflow`, `investing`, `recurring`, `goals`, `retirement`.
Nothing here re-derives a figure, so the Dashboard cannot disagree with the page it
summarises. The card grid stores its order in `dashboard_layout` (one row per user);
the tray's dismissals live in `tray_state`; neither touches localStorage.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from . import (budgets, cashflow, db, goals, investing, networth, portfolio,
               recurring, retirement, spend, txledger, txns)

# key, label, default size, whether the card is home-edition only
#   s = 4 of 12 columns (three per row), m = 6 (two per row), l = 12 (full width)
CARDS: tuple[dict, ...] = (
    {"key": "networth", "label": "Net worth", "size": "m", "desc": "Balance, change, trend"},
    {"key": "spending", "label": "Spending this month", "size": "m", "desc": "Cumulative, against last month"},
    {"key": "budget", "label": "Budget", "size": "m", "desc": "Planned against actual"},
    {"key": "recent", "label": "Recent transactions", "size": "m", "desc": "The last eight rows"},
    {"key": "cashflow", "label": "Cash flow", "size": "s", "desc": "Six months of in and out"},
    {"key": "investments", "label": "Investments", "size": "s", "desc": "Value, day move, movers"},
    {"key": "recurring", "label": "Recurring", "size": "s", "desc": "The next seven days"},
    {"key": "goals", "label": "Goals", "size": "s", "desc": "Closest to done first"},
    {"key": "accounts_health", "label": "Accounts health", "size": "s", "desc": "Sync state and logins"},
    {"key": "review", "label": "Needs review", "size": "s", "desc": "The queue in one number"},
    {"key": "recap", "label": "Your month in money", "size": "m", "desc": "Spend, top categories, streaks"},
    {"key": "retirement", "label": "Retirement", "size": "s", "desc": "The planner's own headline"},
)

BY_KEY = {card["key"]: card for card in CARDS}
SIZES = ("s", "m", "l")
# Bumped when a release needs to re-shape saved layouts once. 1 = 2.0.4 (recap is a
# two-thirds card and Retirement sits beside it).
LAYOUT_VERSION = 1
DEFAULT_LAYOUT = [{"key": c["key"], "size": c["size"], "hidden": 0} for c in CARDS]


def cards_for(edition: str) -> list[dict]:
    """The registry an edition can show. Desktop never gets the chat entry."""
    return [c for c in CARDS if not c.get("home_only") or edition == "home"]


def default_layout(edition: str = "home") -> list[dict]:
    return [{"key": c["key"], "size": c["size"], "hidden": 0} for c in cards_for(edition)]


def _clean_size(size, default: str = "m") -> str:
    return size if size in SIZES else default


def _valid(items: list, edition: str) -> list[dict]:
    allowed = {c["key"]: c for c in cards_for(edition)}
    out: list[dict] = []
    seen: set[str] = set()
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "")
        if key not in allowed or key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "size": _clean_size(raw.get("size"), allowed[key]["size"]),
                    "hidden": 1 if raw.get("hidden") else 0})
    # A card added by a later release appears at the end rather than vanishing.
    for key, card in allowed.items():
        if key not in seen:
            out.append({"key": key, "size": card["size"], "hidden": 0})
    return out


def _normalise(items: list[dict]) -> list[dict]:
    """2.0.4: the recap is a two-thirds card, with Retirement on its row.

    Only those two entries change — every other card keeps its size, its hidden
    flag and its position. Runs once per saved layout (``norm_version``), so a
    household that resizes either card afterwards is not overruled on every load.
    """
    by_key = {item["key"]: item for item in items}
    recap = by_key.get("recap")
    if recap is None:
        return items
    recap["size"] = "m"
    retirement = by_key.get("retirement")
    if retirement is None:
        return items
    retirement["size"] = "s"
    rest = [item for item in items if item["key"] != "retirement"]
    rest.insert([item["key"] for item in rest].index("recap") + 1, retirement)
    return rest


def load_layout(user_id: int, edition: str = "home") -> list[dict]:
    try:
        row = db.query_one("SELECT layout_json, norm_version FROM dashboard_layout"
                           " WHERE user_id = ?", (user_id,))
    except Exception:      # a database restored before migration 030 still renders
        try:
            row = db.query_one("SELECT layout_json FROM dashboard_layout WHERE user_id = ?",
                               (user_id,))
        except Exception:
            row = None
    if row is None:
        return default_layout(edition)
    try:
        items = _valid(json.loads(row["layout_json"] or "[]"), edition)
    except (TypeError, ValueError):
        return default_layout(edition)
    version = row["norm_version"] if "norm_version" in row.keys() else LAYOUT_VERSION
    if (version or 0) < LAYOUT_VERSION:
        # One-time shape change; the row remembers it, so a household that resizes the
        # recap afterwards keeps that choice on every later load.
        items = _normalise(items)
        try:
            db.execute("UPDATE dashboard_layout SET layout_json = ?, norm_version = ?"
                       " WHERE user_id = ?", (json.dumps(items), LAYOUT_VERSION, user_id))
        except Exception:  # a read-only copy still renders the corrected arrangement
            pass
    return items


def save_layout(user_id: int, items: list, edition: str = "home") -> list[dict]:
    clean = _valid(items, edition)
    db.execute(
        """INSERT INTO dashboard_layout(user_id, layout_json, norm_version, updated_at)
           VALUES (?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET layout_json = excluded.layout_json,
             norm_version = excluded.norm_version, updated_at = excluded.updated_at""",
        (user_id, json.dumps(clean), LAYOUT_VERSION, db.utcnow()),
    )
    return clean


def reset_layout(user_id: int, edition: str = "home") -> list[dict]:
    return save_layout(user_id, default_layout(edition), edition)


def normalise_saved_layouts() -> int:
    """Apply the one-shot shape change to every saved layout, at startup.

    `load_layout` does the same for a row it reads, but a household that has not opened
    the dashboard since the release would keep the old arrangement until it did. This
    runs on every start and rewrites only rows below `LAYOUT_VERSION`, so it is safe to
    call repeatedly and never overrules a size the household chose afterwards.
    """
    try:
        rows = db.query_all("SELECT user_id, layout_json, norm_version FROM dashboard_layout")
    except Exception:  # a database restored before migration 030
        return 0
    changed = 0
    for row in rows:
        if (row["norm_version"] or 0) >= LAYOUT_VERSION:
            continue
        try:
            raw = json.loads(row["layout_json"] or "[]")
        except (TypeError, ValueError):
            continue
        items = [item for item in raw if isinstance(item, dict) and item.get("key")] \
            if isinstance(raw, list) else []
        items = _normalise(items)
        db.execute("UPDATE dashboard_layout SET layout_json = ?, norm_version = ?"
                   " WHERE user_id = ?",
                   (json.dumps(items), LAYOUT_VERSION, row["user_id"]))
        changed += 1
    return changed


# ---------------------------------------------------------------- needs-attention tray
def _uncategorized_count(hid: int) -> int:
    row = db.query_one(
        """SELECT COUNT(*) AS n FROM transactions t
            WHERE t.household_id = ? AND t.deleted_at IS NULL
              AND COALESCE(t.hidden, 0) = 0
              AND (t.category_id IS NULL OR t.category_id IN
                   (SELECT id FROM categories WHERE household_id = ? AND name = 'Uncategorized'))""",
        (hid, hid),
    )
    return int(row["n"]) if row else 0


def _review_count(hid: int) -> int:
    row = db.query_one(
        """SELECT COUNT(*) AS n FROM transactions
            WHERE household_id = ? AND deleted_at IS NULL AND COALESCE(hidden, 0) = 0
              AND (COALESCE(needs_review, 0) = 1 OR is_pending = 1)""",
        (hid,),
    )
    return int(row["n"]) if row else 0


def _bills_due(hid: int, today: date) -> dict:
    overdue = recurring.bills_between(hid, today - timedelta(days=60),
                                      today - timedelta(days=1), unpaid_only=True)
    soon = recurring.bills_between(hid, today, today + timedelta(days=7), unpaid_only=True)
    return {"overdue": len(overdue), "soon": len(soon), "total": len(overdue) + len(soon)}


def tray_items(hid: int, user_id: int, today: date | None = None,
               grid_data: dict | None = None) -> list[dict]:
    """Live counts, each with the exact prefiltered screen that fixes it.

    `signature` is what a dismissal sticks to: the item returns when its number moves,
    which is the difference between "I know about these five" and "never tell me again".
    """
    today = today or db.local_today()
    items: list[dict] = []

    review = _review_count(hid)
    if review:
        items.append({"key": "review", "label": "to review", "count": review,
                      "href": "/transactions?needs_review=1", "tone": "warn",
                      "detail": "Bank rows and pending charges nobody has looked at yet"})

    uncat = _uncategorized_count(hid)
    if uncat:
        items.append({"key": "uncategorized", "label": "uncategorized", "count": uncat,
                      "href": "/transactions?uncategorized=1", "tone": "warn",
                      "detail": "Rows with no category — rules cannot file them until one is picked"})

    items_rows = []
    try:
        items_rows = db.query_all(
            """SELECT institution_name, status, last_sync_at, error_code FROM plaid_items
                WHERE household_id = ? AND status != 'good'""", (hid,))
    except Exception:
        items_rows = []
    if items_rows:
        items.append({"key": "connections", "label": "bank connection"
                      f"{'' if len(items_rows) == 1 else 's'} need attention",
                      "count": len(items_rows), "href": "/settings/institutions",
                      "tone": "critical",
                      "detail": ", ".join((r["institution_name"] or "A bank") for r in items_rows[:2])})

    over = 0
    try:
        # The Dashboard's own Budget card needs this grid too; page_data computes it once.
        g = grid_data if grid_data is not None else budgets.grid(hid, budgets.month_key(today))
        over = sum(1 for r in g["rows"] if r["has_row"] and r["remaining_cents"] < 0)
    except Exception:
        over = 0
    if over:
        items.append({"key": "over_budget", "label": "over budget", "count": over,
                      "href": f"/budget?month={budgets.month_key(today)}", "tone": "warn",
                      "detail": "Categories past their envelope this month"})

    bills = _bills_due(hid, today)
    if bills["total"]:
        items.append({"key": "bills", "label": "bill"
                      f"{'' if bills['total'] == 1 else 's'} due or overdue",
                      "count": bills["total"], "href": "/recurring", "tone": "info",
                      "detail": (f"{bills['overdue']} overdue · {bills['soon']} in the next 7 days"
                                 if bills["overdue"] else "Due in the next 7 days")})

    unmatched = txns.unmatched_transfers(hid)
    if unmatched:
        items.append({"key": "unmatched", "label": "unmatched transfer"
                      f"{'' if unmatched == 1 else 's'}",
                      "count": unmatched, "href": "/transactions?kind=transfer", "tone": "info",
                      "detail": "One side of a money movement with no opposite leg"})

    dupes = txledger.possible_duplicates(hid)
    if dupes:
        items.append({"key": "duplicates", "label": "duplicate merchant suggestion"
                      f"{'' if len(dupes) == 1 else 's'}",
                      "count": len(dupes), "href": "/settings/merchants", "tone": "info",
                      "detail": "Names close enough to be one shop — merging keeps reports clean"})

    state = {}
    try:
        for row in db.query_all("SELECT item_key, state, signature, until_date FROM tray_state"
                                " WHERE user_id = ?", (user_id,)):
            state[row["item_key"]] = dict(row)
    except Exception:
        state = {}
    visible = []
    for item in items:
        item["signature"] = str(item["count"])
        saved = state.get(item["key"])
        if saved:
            if saved["state"] == "snoozed" and (saved["until_date"] or "") >= today.isoformat():
                continue
            if saved["state"] == "dismissed" and saved["signature"] == item["signature"]:
                continue
        visible.append(item)
    return visible


def set_tray_state(user_id: int, key: str, action: str, signature: str = "",
                   days: int = 7) -> bool:
    """Dismiss one item until its count changes, or snooze it for a few days."""
    if action not in {"dismiss", "snooze", "restore"}:
        return False
    if action == "restore":
        db.execute("DELETE FROM tray_state WHERE user_id = ? AND item_key = ?", (user_id, key))
        return True
    until = (db.local_today() + timedelta(days=max(1, min(30, days)))).isoformat()
    db.execute(
        """INSERT INTO tray_state(user_id, item_key, state, signature, until_date, updated_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(user_id, item_key) DO UPDATE SET state = excluded.state,
             signature = excluded.signature, until_date = excluded.until_date,
             updated_at = excluded.updated_at""",
        (user_id, key, "snoozed" if action == "snooze" else "dismissed",
         signature, until if action == "snooze" else None, db.utcnow()),
    )
    return True


# ---------------------------------------------------------------- month recap
def _category_names(hid: int) -> dict[int, str]:
    return {int(r["id"]): r["name"] for r in db.query_all(
        "SELECT id, name FROM categories WHERE household_id = ?", (hid,))}


def _streak(hid: int, start: str, end: str, today: date) -> int:
    """Longest run of days with no expense in the month so far."""
    days = {int(r["effective_on"][8:10]) for r in spend.between(hid, start, end)
            if r["kind"] != "income"}
    last = min(today.day, int(end[8:10])) if end[:7] == today.isoformat()[:7] else int(end[8:10])
    best = run = 0
    for day in range(1, last + 1):
        if day in days:
            run = 0
        else:
            run += 1
            best = max(best, run)
    return best


def month_recap(hid: int, today: date | None = None) -> dict:
    """'Your month in money' — all of it from spend.py, including the comparison."""
    today = today or db.local_today()
    month = budgets.month_key(today)
    start, end = budgets.month_bounds(month)
    last_month = budgets.shift_month(month, -1)
    last_start, last_end = budgets.month_bounds(last_month)
    now = spend.totals(hid, start, end)
    before = spend.totals(hid, last_start, last_end)
    names = _category_names(hid)
    this_cats = spend.category_totals(hid, start, end)
    last_cats = spend.category_totals(hid, last_start, last_end)
    rows = []
    for cid, bucket in this_cats.items():
        prev = int((last_cats.get(cid) or {}).get("cents", 0))
        rows.append({"id": cid, "name": names.get(cid) or "Uncategorized",
                     "cents": int(bucket["cents"]), "last_cents": prev,
                     "change_cents": int(bucket["cents"]) - prev})
    top = sorted([r for r in rows if r["cents"] > 0], key=lambda r: -r["cents"])[:3]
    changes = [r for r in rows if r["last_cents"] or r["cents"]]
    biggest = max(changes, key=lambda r: abs(r["change_cents"]), default=None)
    largest = None
    for row in spend.between(hid, start, end):
        if row["kind"] == "income":
            continue
        cents = -int(row["amount_cents"])
        if largest is None or cents > largest["cents"]:
            largest = {"cents": cents, "merchant": row["merchant"] or "No merchant",
                       "on": row["effective_on"], "id": row.get("txn_id")}
    rate = (round(now["net_cents"] / now["income_cents"] * 100, 1)
            if now["income_cents"] else None)
    return {
        "month": month, "label": budgets.month_label(month),
        "last_label": budgets.month_label(last_month),
        "spent_cents": now["expense_cents"], "last_spent_cents": before["expense_cents"],
        "delta_cents": now["expense_cents"] - before["expense_cents"],
        "income_cents": now["income_cents"],
        "savings_rate": rate,
        "top": top,
        "biggest": biggest,
        "streak": _streak(hid, start, end, today),
        "largest": largest,
        "has_data": bool(now["count"] or before["count"]),
    }


# ---------------------------------------------------------------- card data
def _networth(hid: int, key: str = "1m", series: str = "net") -> dict:
    """The card's chart is the shared component, not a second static drawing.

    Same payload builder as the Accounts Overview and the Net worth page, so the range
    pills, the crosshair with its tooltip and the dashed estimate cannot work on one
    screen and be dead on this one.
    """
    accounts = networth.list_accounts(hid)
    totals = networth.totals(accounts)
    # Cached closes only: the card can sit on screen all day, so it must never block on a
    # quote fetch per symbol. `investing.warm()` refreshes the cache in the background.
    view = networth.chart_view(hid, key, series=series, base="/", range_param="range",
                               series_param="series", fragment="#card-networth",
                               width=320, height=110, perf_fetch=False)
    return {"accounts": accounts, "totals": totals, "frame": view["win"], "chart": view}


def _spending(hid: int, today: date) -> dict:
    month = budgets.month_key(today)
    start, end = budgets.month_bounds(month)
    last_start, last_end = budgets.month_bounds(budgets.shift_month(month, -1))
    return {
        "curve": budgets.month_spend_curve(hid, today),
        "totals": spend.totals(hid, start, end),
        "last": spend.totals(hid, last_start, last_end),
        "month": month,
    }


def _budget(hid: int, today: date, grid_data: dict | None = None) -> dict:
    month = budgets.month_key(today)
    g = grid_data if grid_data is not None else budgets.grid(hid, month)
    safe = budgets.safe_to_spend(hid, month, plan_grid=g)
    return {"grid": g, "safe": safe}


def _cashflow(hid: int, today: date) -> dict:
    data = cashflow.series(hid, "monthly", today.year, today=today)
    return {"buckets": data["buckets"][-6:], "chart": cashflow.chart_geometry(
        data["buckets"][-6:], width=340, height=120)}


def _investments(hid: int) -> dict:
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    view = investing.holdings_view(hid, rows)
    decorated = [r for group in view["groups"] for r in group["rows"]]
    movers = [r for r in decorated
              if r.get("day_pct") is not None and not r.get("informational")]
    movers.sort(key=lambda r: -abs(float(r["day_pct"])))
    return {"rows": rows, "totals": view["totals"], "day": investing.day_change(rows),
            "movers": movers[:3]}


def _recurring(hid: int, today: date) -> dict:
    upcoming = []
    for bill in recurring.active(hid):
        for due in recurring.occurrences(bill, today, today + timedelta(days=7)):
            if recurring.occurrence_paid(hid, bill, due):
                continue
            upcoming.append({"id": bill["id"], "name": bill["name"],
                             "due_on": due.isoformat(), "amount_cents": bill["amount_cents"],
                             "kind": bill["kind"], "days": (due - today).days})
    upcoming.sort(key=lambda r: (r["due_on"], r["name"]))
    overdue = len(recurring.bills_between(hid, today - timedelta(days=60),
                                          today - timedelta(days=1), unpaid_only=True))
    return {"upcoming": upcoming[:6], "overdue": overdue, "count": len(upcoming)}


def _accounts_health(hid: int, today: date) -> dict:
    items = []
    try:
        items = [dict(r) for r in db.query_all(
            """SELECT institution_name, status, last_sync_at, error_code FROM plaid_items
                WHERE household_id = ? ORDER BY institution_name""", (hid,))]
    except Exception:
        items = []
    accounts = networth.list_accounts(hid)
    connected = sum(1 for a in accounts if a.get("plaid_item_id"))
    stale = []
    for item in items:
        last = (item["last_sync_at"] or "")[:10]
        item["days"] = None
        if last:
            try:
                item["days"] = (today - date.fromisoformat(last)).days
            except ValueError:
                item["days"] = None
    return {"banks": items, "accounts": len(accounts), "connected": connected,
            "manual": len(accounts) - connected}


def _review(hid: int) -> dict:
    pending_rows = [dict(r) for r in db.query_all(
        """SELECT t.id, t.merchant, t.amount_cents,
                  COALESCE(t.authorized_on, t.posted_on) AS effective_on,
                  COALESCE(a.display_name, a.name) AS account_name
             FROM transactions t JOIN accounts a ON a.id = t.account_id
            WHERE t.household_id = ? AND t.is_pending = 1 AND t.deleted_at IS NULL
            ORDER BY COALESCE(t.authorized_on, t.posted_on) DESC, t.id DESC""", (hid,))]
    return {"review": _review_count(hid), "pending": len(pending_rows),
            "pending_rows": pending_rows,
            "uncategorized": _uncategorized_count(hid)}


def _recent(hid: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        """SELECT t.id, t.merchant, t.amount_cents, t.is_pending,
                  COALESCE(t.needs_review, 0) AS needs_review,
                  COALESCE(t.authorized_on, t.posted_on) AS effective_on,
                  c.name AS category_name, COALESCE(a.display_name, a.name) AS account_name
             FROM transactions t
             LEFT JOIN categories c ON c.id = t.category_id
             LEFT JOIN accounts a ON a.id = t.account_id
            WHERE t.household_id = ? AND t.deleted_at IS NULL AND COALESCE(t.hidden, 0) = 0
            ORDER BY COALESCE(t.authorized_on, t.posted_on) DESC, t.id DESC LIMIT 8""",
        (hid,))]


def _retirement(hid: int) -> dict:
    """The planner's own projection, worded exactly as its Outlook tab words it."""
    plan = retirement.load_plan(hid)
    try:
        result = retirement.project(hid, plan)
    except Exception:
        return {"ready": False, "reason": "The planner could not run on the current accounts."}
    if not result.get("ready"):
        return {"ready": False, "reason": result.get("reason") or "The plan needs a birth year first."}
    return {"ready": True, "result": result, "max_age": plan.get("max_age")}


def page_data(user: dict, edition: str, today: date | None = None,
              range_key: str = "1m", series_key: str = "net") -> dict:
    hid = user["household_id"]
    today = today or db.local_today()
    # One month grid feeds the tray's "over budget" count and the Budget card; it used to
    # be built twice, at ~90 ms a piece on a three-year ledger.
    grid_data = budgets.grid(hid, budgets.month_key(today))
    return {
        "layout": load_layout(user["id"], edition),
        "cards": {c["key"]: c for c in cards_for(edition)},
        "tray": tray_items(hid, user["id"], today, grid_data=grid_data),
        "networth": _networth(hid, range_key, series_key),
        "spending": _spending(hid, today),
        "budget": _budget(hid, today, grid_data=grid_data),
        "cashflow": _cashflow(hid, today),
        "investments": _investments(hid),
        "recurring": _recurring(hid, today),
        "goals": goals.dashboard_cards(hid, 3),
        "accounts_health": _accounts_health(hid, today),
        "review": _review(hid),
        "recent": _recent(hid),
        "recap": month_recap(hid, today),
        "retirement": _retirement(hid),
        "today": today,
    }
