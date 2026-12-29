"""Monthly budgets: envelopes, rollover, copy, auto-budget, safe-to-spend."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from . import categories, db, money, networth, recurring, spend, txledger

LIABILITY_TYPES = networth.LIABILITY_TYPES

_emoji = txledger.emoji_for
_slug = txledger.group_slug


# ---------------------------------------------------------------- months
_MONTH_RE = r"^(\d{4})-(\d{2})$"


def is_month(value) -> bool:
    """A real ``YYYY-MM`` key. A typo must fall back, never reach date()."""
    import re

    match = re.match(_MONTH_RE, str(value or ""))
    if not match:
        return False
    year, month = int(match.group(1)), int(match.group(2))
    return 2000 <= year <= 2100 and 1 <= month <= 12


def month_key(value: date | str | None = None) -> str:
    """Normalise to ``YYYY-MM``; anything invalid becomes the current local month."""
    today = db.local_now().date()
    if isinstance(value, str) and is_month(value):
        return value
    if isinstance(value, date):
        return value.strftime("%Y-%m")
    if isinstance(value, str) and value[:7] and is_month(value[:7]) and len(value) >= 10:
        # A full ISO date is a legitimate way to name a month.
        return value[:7]
    return today.strftime("%Y-%m")


def parse_month(value: str) -> tuple[int, int]:
    if is_month(value):
        year, month = str(value).split("-")
        return int(year), int(month)
    today = db.local_now().date()
    return today.year, today.month


def shift_month(value: str, delta: int) -> str:
    year, month = parse_month(value)
    index = year * 12 + (month - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def month_bounds(value: str) -> tuple[str, str]:
    year, month = parse_month(value)
    first = date(year, month, 1)
    nxt = date(year + (month == 12), (month % 12) + 1, 1)
    return first.isoformat(), (nxt - timedelta(days=1)).isoformat()


def month_label(value: str) -> str:
    year, month = parse_month(value)
    return date(year, month, 1).strftime("%B %Y")


def month_grid(value: str) -> list[list[dict | None]]:
    """Calendar cells for a month, Sunday-first, padded to whole weeks."""
    year, month = parse_month(value)
    last_day = calendar.monthrange(year, month)[1]
    first = date(year, month, 1)
    cells: list[dict | None] = [None] * ((first.weekday() + 1) % 7)
    cells += [{"day": d, "iso": date(year, month, d).isoformat()} for d in range(1, last_day + 1)]
    while len(cells) % 7:
        cells.append(None)
    return [cells[i:i + 7] for i in range(0, len(cells), 7)]


def income_history(household_id: int, month: str, months: int = 3) -> tuple[int, int]:
    """Average actual income over the months before `month`.

    Returns (average cents, months counted). Only months that actually received
    income-kind money are counted: a spend-only month would drag the average
    down as if the household had earned nothing.
    """
    total = 0
    used = 0
    for back in range(1, months + 1):
        start, end = month_bounds(shift_month(month, -back))
        income = spend.totals(household_id, start, end)["income_cents"]
        if income:
            total += int(income)
            used += 1
    return (round(total / used) if used else 0, used)


# ---------------------------------------------------------------- spend
def spent_map(household_id: int) -> dict[tuple[str, int], int]:
    """Cents spent per (month, category), net of refunds, splits included.

    This is the canonical spend by category; a category that was net-credited
    carries a negative value rather than being clamped to zero.
    """
    return spend.spent_by_month(household_id)


def spent_in(spent: dict[tuple[str, int], int], month: str, category_id: int) -> int:
    return spent.get((month, category_id), 0)


# ---------------------------------------------------------------- rows
def _budget_rows(household_id: int) -> list[dict]:
    rows = db.query_all("SELECT * FROM budgets WHERE household_id = ?", (household_id,))
    return [dict(r) for r in rows]


def grid(household_id: int, month: str, spent: dict | None = None,
         today: date | None = None, totals: dict | None = None,
         cats: list[dict] | None = None) -> dict[str, Any]:
    month = month_key(month)
    today = today or db.local_now().date()
    start_iso, end_iso = month_bounds(month)
    # The year view builds twelve grids from one category list; re-reading it per month
    # was most of that page's time.
    cats = cats if cats is not None else categories.list_categories(household_id,
                                                                   include_archived=True)
    has_children = {c["parent_id"] for c in cats if c["parent_id"]}
    budgets = {(r["month"], r["category_id"]): r for r in _budget_rows(household_id)}
    spent = spent if spent is not None else spent_map(household_id)

    rows: list[dict] = []
    for c in cats:
        if c["kind"] != "expense":
            continue
        # A category the household removed from the Budget tab stays in the ledger's
        # filters and reports, but never takes a row here — its spend is reported
        # under "Not in this table" so the header still adds up.
        if c.get("hide_from_budget"):
            continue
        row = budgets.get((month, c["id"]))
        archived = bool(c.get("archived_at"))
        # Archived categories keep a row when they still carry history or a plan;
        # otherwise archiving a category would erase its spend from the tab.
        if archived and row is None and not spent_in(spent, month, c["id"]):
            continue
        # Budget leaves by default; show a parent only if it already carries a budget row.
        if c["id"] in has_children and row is None:
            continue
        # System buckets (Uncategorized) only appear once someone budgets them.
        if c.get("is_system") and row is None and not archived:
            continue
        budget_cents = row["budget_cents"] if row else 0
        rollover = bool(row["rollover"]) if row else False
        carry = carry_in(household_id, month, c["id"], budgets, spent) if row else 0
        used = spent_in(spent, month, c["id"])
        available = budget_cents + carry
        group = c.get("group_name") or "Other"
        rows.append({
            "id": c["id"],
            "name": c["name"],
            "archived": archived,
            "parent_id": c["parent_id"],
            "budget_cents": budget_cents,
            "rollover": rollover,
            "carry_cents": carry,
            "available_cents": available,
            "spent_cents": used,
            "remaining_cents": available - used,
            "has_row": row is not None,
            "pct": min(999, round(used / available * 100)) if available > 0 else None,
            # P3: the row knows its group so the table can be sectioned without a second
            # query, and its glyph comes from the one emoji map the ledger uses.
            "group": group,
            "group_slug": _slug(group),
            "emoji": _emoji(c["name"], c["kind"]),
            "href": ("/transactions?" + urlencode({"category_id": c["id"], "from": start_iso,
                                                   "to": end_iso, "kind": "expense"})),
        })

    # The header is the canonical month spend — the same number Home, Reports and
    # the ledger show. The table cannot contain every cent of it (a hidden category
    # or spend filed straight on a parent has no row), so the remainder is stated
    # explicitly instead of silently disagreeing with the header.
    start, end = month_bounds(month)
    # A caller building twelve months (the year and decade views) hands in the month's
    # canonical totals so the flow query runs once for the range instead of twelve times.
    if totals is None:
        totals = spend.totals(household_id, start, end)
    all_spent = int(totals["expense_cents"])
    budgeted = sum(r["budget_cents"] for r in rows)
    carry_total = sum(r["carry_cents"] for r in rows)
    spent_total = sum(r["spent_cents"] for r in rows)
    plan = db.query_one(
        "SELECT expected_income_cents FROM monthly_plans WHERE household_id = ? AND month = ?",
        (household_id, month),
    )
    expected = plan["expected_income_cents"] if plan else 0
    auto_income = False
    income_note = ""
    if not expected:
        hist, months_used = income_history(household_id, month)
        if hist:
            expected = hist
            auto_income = True
            income_note = (f"Average of the last {months_used} month"
                           f"{'' if months_used == 1 else 's'} of income")
        else:
            expected = recurring.income_for_month(household_id, month)
            auto_income = expected > 0
            if auto_income:
                income_note = "From Bills & Income"
    # Before the ledger starts there is no history to average and no honest
    # expectation: show a dash rather than a number invented from today's schedule.
    first = db.query_one(
        # The ledger starts on the first day it knows about, by effective date: a
        # charge authorised in the first days of a month is that month's history even
        # though the bank posted it in the next one.
        f"SELECT MIN({spend.EFFECTIVE}) AS d FROM transactions t"
        " WHERE t.household_id = ? AND t.deleted_at IS NULL",
        (household_id,),
    )["d"]
    before_history = bool(first) and month < first[:7]
    left_to_budget = None
    if expected and not before_history:
        # Rollover money already carried in is part of what is available, so it
        # comes off what is still free to assign.
        left_to_budget = expected - budgeted - carry_total
    income_cents = int(totals["income_cents"])
    groups = group_rows(rows, collapsed={}, hide_zero=False)
    return {
        "month": month,
        "label": month_label(month),
        "prev": shift_month(month, -1),
        "next": shift_month(month, 1),
        "start": start_iso,
        "end": end_iso,
        "rows": rows,
        "groups": groups,
        "budgeted_cents": budgeted,
        "carry_cents": carry_total,
        "spent_cents": spent_total,
        "all_spent_cents": all_spent,
        "other_cents": all_spent - spent_total,
        "remaining_cents": budgeted + carry_total - spent_total,
        "expected_income_cents": expected,
        "actual_income_cents": income_cents,
        "auto_income": auto_income,
        "income_note": income_note,
        "left_to_budget_cents": left_to_budget,
        "is_current": month == month_key(),
        "before_history": before_history,
        # The pace tick: where the household should be by today, as a percent of the
        # month. None for a past or future month — a tick on a finished month would be
        # a second, wrong "actual".
        "pace_pct": pace_pct(month, today),
        "days_in_month": calendar.monthrange(*parse_month(month))[1],
        "day_of_month": today.day if month == month_key(today) else None,
        "today": today.isoformat(),
    }


def pace_pct(month: str, today: date | None = None) -> float | None:
    """How far through the month today is, as a percent — the budget's pace tick.

    Only the month being lived in has a pace: a past month is finished (100% is not
    news) and a future month has not started, so both answer None and the bar draws no
    tick rather than a misleading one.
    """
    today = today or db.local_now().date()
    month = month_key(month)
    if month != month_key(today):
        return None
    days = calendar.monthrange(today.year, today.month)[1]
    return round(today.day / days * 100, 1)


def group_rows(rows: list[dict], collapsed: dict[str, bool] | None = None,
               hide_zero: bool = False) -> list[dict]:
    """Section the flat budget rows into the P0 category groups, totals included.

    A group row carries planned/actual/remaining sums so the header of a section is the
    sum of its lines by construction. Group order is the taxonomy's, not alphabetical:
    the same order the ledger's pickers and the settings page use.
    """
    collapsed = collapsed or {}
    order = {name: index for index, name in enumerate(categories.GROUPS)}
    buckets: dict[str, list[dict]] = {}
    for row in rows:
        buckets.setdefault(row["group"], []).append(row)
    out = []
    for name in sorted(buckets, key=lambda n: (order.get(n, len(order)), n)):
        members = buckets[name]
        if hide_zero:
            members = [r for r in members
                       if r["budget_cents"] or r["spent_cents"] or r["carry_cents"]]
            if not members:
                continue
        out.append({
            "name": name,
            "slug": _slug(name),
            "rows": members,
            "planned_rows": [r for r in members if r["has_row"]],
            # A group with no plan and no spend is one slim line, not a header plus an
            # empty body: the structure stays complete without ten blank sections.
            "has_content": any(r["has_row"] for r in members)
                           or any(r["spent_cents"] for r in members),
            "unplanned_rows": [r for r in members if not r["has_row"]],
            "collapsed": bool(collapsed.get(name)),
            "planned_cents": sum(r["budget_cents"] for r in members),
            "carry_cents": sum(r["carry_cents"] for r in members),
            "actual_cents": sum(r["spent_cents"] for r in members),
            "remaining_cents": sum(r["remaining_cents"] for r in members),
            "unbudgeted": [r for r in members if not r["has_row"] and r["spent_cents"]],
            "over": sum(r["remaining_cents"] for r in members) < 0,
            "pct": (min(999, round(sum(r["spent_cents"] for r in members)
                                  / max(1, sum(r["available_cents"] for r in members)) * 100))
                    if sum(r["available_cents"] for r in members) > 0 else None),
        })
    return out


def unbudgeted_rows(grid_data: dict) -> list[dict]:
    """Categories with real spend and no plan in this month, all groups, for the reveal."""
    return [row for row in grid_data["rows"] if not row["has_row"] and row["spent_cents"]]


def income_section(household_id: int, month: str, grid_data: dict | None = None,
                   spent: dict | None = None) -> dict:
    """The Budget table's Income section: the month's plan against what actually came in.

    Planned income is `monthly_plans.expected_income_cents` — one number per month, the
    same one the old Budget page edited. Actual income is `spend.totals`, so the section
    reconciles with every other page without a second definition. The lines underneath
    are the income categories' actuals: information, not a second plan.
    """
    month = month_key(month)
    grid_data = grid_data or grid(household_id, month)
    names = {c["id"]: c for c in categories.list_categories(household_id, include_archived=True)}
    start, end = month_bounds(month)
    rows: dict[int, dict] = {}
    for row in spend.between(household_id, start, end):
        if row["kind"] != "income":
            continue
        cat = names.get(row["category_id"])
        # An income row with no category is real money: keep it, but "Uncategorized" under
        # Income reads like a filing mistake. It is money nobody has sorted yet.
        unsorted = cat is None and row["category_id"] is None
        cat = cat or {"name": "Unsorted income"}
        bucket = rows.setdefault(row["category_id"], {
            "id": row["category_id"], "name": cat["name"],
            "group": cat.get("group_name") or "Income",
            "emoji": "📥" if unsorted else _emoji(cat["name"], "income"),
            "unsorted": unsorted,
            "spent_cents": 0, "count": 0})
        bucket["spent_cents"] += int(row["amount_cents"])
        bucket["count"] += 1
    lines = sorted(rows.values(), key=lambda r: -r["spent_cents"])
    planned = int(grid_data["expected_income_cents"] or 0)
    actual = int(grid_data["actual_income_cents"] or 0)
    for line in lines:
        # A null category is the ledger's `category_id=none` filter, not the string "None".
        line["href"] = "/transactions?" + urlencode({
            "category_id": line["id"] if line["id"] is not None else "none",
            "from": start, "to": end, "kind": "income"})
        line["pct"] = round(line["spent_cents"] / actual * 100, 1) if actual else 0.0
    return {
        "planned_cents": planned,
        "actual_cents": actual,
        "remaining_cents": planned - actual,
        "pct": (min(999, round(actual / planned * 100)) if planned > 0 else None),
        "lines": lines,
        "auto": bool(grid_data.get("auto_income")),
        "note": grid_data.get("income_note") or "",
        "month": month,
    }


def carry_in(household_id: int, month: str, category_id: int,
             budgets: dict | None = None, spent: dict | None = None, limit: int = 36) -> int:
    """Unspent (or overspent) balance carried into `month`. Only when rollover is on."""
    budgets = budgets if budgets is not None else {
        (r["month"], r["category_id"]): r for r in _budget_rows(household_id)
    }
    spent = spent if spent is not None else spent_map(household_id)
    current = budgets.get((month, category_id))
    if current is None or not current["rollover"]:
        return 0
    total = 0
    cursor = shift_month(month, -1)
    for _ in range(limit):
        row = budgets.get((cursor, category_id))
        if row is None or not row["rollover"]:
            break
        total += row["budget_cents"] - spent_in(spent, cursor, category_id)
        cursor = shift_month(cursor, -1)
    return total


# ---------------------------------------------------------------- writes
def set_budget(household_id: int, month: str, category_id: int, cents: int,
               rollover: bool | None = None) -> None:
    """Upsert one envelope. Refuses a category that belongs to another household."""
    month = month_key(month)
    owned = db.query_one(
        "SELECT id FROM categories WHERE id = ? AND household_id = ?",
        (int(category_id), household_id),
    )
    if owned is None:
        raise ValueError("That category is not available.")
    now = db.utcnow()
    existing = db.query_one(
        "SELECT * FROM budgets WHERE household_id = ? AND month = ? AND category_id = ?",
        (household_id, month, category_id),
    )
    cents = max(0, int(cents))
    if existing:
        db.execute(
            "UPDATE budgets SET budget_cents = ?, rollover = ?, updated_at = ? WHERE id = ? AND household_id = ?",
            (cents, int(rollover) if rollover is not None else existing["rollover"], now,
             existing["id"], household_id),
        )
    else:
        db.execute(
            "INSERT INTO budgets(household_id, month, category_id, budget_cents, rollover, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (household_id, month, category_id, cents, 1 if rollover else 0, now, now),
        )


def set_income(household_id: int, month: str, cents: int) -> None:
    now = db.utcnow()
    db.execute(
        "INSERT INTO monthly_plans(household_id, month, expected_income_cents, created_at, updated_at)"
        " VALUES (?,?,?,?,?) ON CONFLICT(household_id, month) DO UPDATE SET"
        " expected_income_cents = excluded.expected_income_cents, updated_at = excluded.updated_at",
        (household_id, month, max(0, int(cents)), now, now),
    )


def copy_month(household_id: int, source: str, target: str, only_missing: bool = True) -> int:
    existing = {
        r["category_id"] for r in db.query_all(
            "SELECT category_id FROM budgets WHERE household_id = ? AND month = ?", (household_id, target)
        )
    }
    source_rows = db.query_all(
        "SELECT * FROM budgets WHERE household_id = ? AND month = ?", (household_id, source)
    )
    now = db.utcnow()
    copied = 0
    for row in source_rows:
        if only_missing and row["category_id"] in existing:
            continue
        db.execute(
            "INSERT INTO budgets(household_id, month, category_id, budget_cents, rollover, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?) ON CONFLICT(household_id, month, category_id) DO UPDATE SET"
            " budget_cents = excluded.budget_cents, rollover = excluded.rollover, updated_at = excluded.updated_at",
            (household_id, target, row["category_id"], row["budget_cents"], row["rollover"], now, now),
        )
        copied += 1
    return copied


def _coverage(household_id: int, month: str, lookback: int) -> tuple[list[str], list[str]]:
    """Split the lookback window into whole months and the partly-covered first one.

    A month before the ledger starts reads as zero spending, which quietly divides a
    fixed bill by one month too many. The first month is only trustworthy for a
    category that actually shows a charge in it — otherwise it is excluded.
    """
    month = month_key(month)
    first = db.query_one(
        # The ledger starts on the first day it knows about, by effective date: a
        # charge authorised in the first days of a month is that month's history even
        # though the bank posted it in the next one.
        f"SELECT MIN({spend.EFFECTIVE}) AS d FROM transactions t"
        " WHERE t.household_id = ? AND t.deleted_at IS NULL",
        (household_id,))["d"]
    today = db.local_now().date().isoformat()
    whole, partial = [], []
    for i in range(1, lookback + 1):
        candidate = shift_month(month, -i)
        _, end = month_bounds(candidate)
        if end >= today:
            continue                      # still in progress
        if not first or candidate > first[:7]:
            whole.append(candidate)
        elif candidate == first[:7] and first[8:10] == "01":
            whole.append(candidate)
        else:
            partial.append(candidate)     # the ledger starts inside this month
    return whole, partial


def usable_months(household_id: int, month: str, lookback: int = 3) -> list[str]:
    return _coverage(household_id, month, lookback)[0]


def auto_budget(household_id: int, month: str, lookback: int = 3) -> int:
    """Set this month's budget from the average spend of the previous N whole months."""
    month = month_key(month)
    spent = spent_map(household_id)
    cats = [c for c in categories.list_categories(household_id) if c["kind"] == "expense"]
    has_children = {c["parent_id"] for c in cats if c["parent_id"]}
    whole, partial = _coverage(household_id, month, lookback)
    if not whole and not partial:
        return 0
    applied = 0
    for c in cats:
        if c["id"] in has_children:
            continue
        # A partial month counts only when this category has data in it.
        window = sorted(whole + [m for m in partial if spent_in(spent, m, c["id"])])
        totals = [spent_in(spent, m, c["id"]) for m in window]
        if not any(totals):
            continue
        average = int(round(sum(totals) / len(window)))
        if average <= 0:
            continue
        set_budget(household_id, month, c["id"], average)
        applied += 1
    return applied


# ---------------------------------------------------------------- safe to spend
def safe_to_spend(household_id: int, month: str | None = None,
                  plan_grid: dict | None = None) -> dict:
    """What is genuinely free to spend this month, as a signed number.

    Cash is liquid money only (see :func:`app.spend.cash_on_hand`): a brokerage
    or Bitcoin balance is not rent money. Bills count only where their category
    budget does not already cover them and only while they are still unpaid.
    The result is not clamped — a deficit is information, not zero.
    """
    month = month_key(month)
    cash = spend.cash_on_hand(household_id)
    household = db.query_one("SELECT buffer_cents FROM households WHERE id = ?", (household_id,))
    buffer = household["buffer_cents"] if household else 0
    g = plan_grid if plan_grid is not None else grid(household_id, month)
    spoken_for = sum(max(0, r["remaining_cents"]) for r in g["rows"])
    bills_uncovered, bill_rows = recurring.month_uncovered(household_id, month, plan_grid=g)
    available = cash["cash_cents"] - buffer - spoken_for - bills_uncovered
    start, end = month_bounds(month)
    spent = int(spend.totals(household_id, start, end)["expense_cents"])
    return {
        "cash_cents": cash["cash_cents"],
        "liquid_cents": cash["liquid_cents"],
        "owed_cents": cash["owed_cents"],
        "buffer_cents": buffer,
        "budget_remaining_cents": spoken_for,
        "bills_uncovered_cents": bills_uncovered,
        "bill_rows": bill_rows,
        "available_cents": available,
        "safe_cents": available,
        "is_deficit": available < 0,
        "month": month,
        "budgeted_cents": g["budgeted_cents"],
        "spent_cents": spent,
        "has_budgets": any(r["has_row"] for r in g["rows"]),
    }


# ---------------------------------------------------------------- copy previous month
COPY_PREVIOUS_KEY = "budget_copy_previous"


def copy_previous_enabled(household_id: int) -> bool:
    """Whether a fresh month starts from last month's plan. On unless switched off."""
    from .alerts import get_setting
    value = get_setting(household_id, COPY_PREVIOUS_KEY)
    return True if value is None else bool(value)


def set_copy_previous(household_id: int, enabled: bool) -> None:
    from .alerts import set_setting
    set_setting(household_id, COPY_PREVIOUS_KEY, bool(enabled))


def fill_from_previous(household_id: int, month: str) -> int:
    """Seed a month that has no budget rows of its own from the month before.

    Only an empty month is seeded: once it holds rows, a category the household
    zeroed on purpose stays zeroed instead of being resurrected on the next view.
    """
    month = month_key(month)
    if not copy_previous_enabled(household_id):
        return 0
    if db.query_one("SELECT COUNT(*) AS n FROM budgets WHERE household_id = ? AND month = ?",
                    (household_id, month))["n"]:
        return 0
    return copy_month(household_id, shift_month(month, -1), month)


# ---------------------------------------------------------------- home curve
def month_spend_curve(household_id: int, today: date | None = None) -> dict[str, Any]:
    """Cumulative daily spend for this month so far against the whole previous month.

    Points share one x scale (day of month) and one dollar scale, so the two lines
    are directly comparable: the solid line simply stops at today.
    """
    today = today or db.local_now().date()
    this_month = month_key(today)
    last_month = shift_month(this_month, -1)
    last_year, last_mon = parse_month(last_month)
    last_days = calendar.monthrange(last_year, last_mon)[1]
    axis_days = max(last_days, calendar.monthrange(today.year, today.month)[1])

    def daily(start: str, end: str) -> dict[int, int]:
        # Same canonical spend as every other screen: refunds reduce the day,
        # pending rows are not money out yet.
        out: dict[int, int] = {}
        for row in spend.between(household_id, start, end):
            if row["kind"] == "income":
                continue
            day = int(row["effective_on"][8:10])
            out[day] = out.get(day, 0) - int(row["amount_cents"])
        return out

    last_daily = daily(*month_bounds(last_month))
    this_daily = daily(month_bounds(this_month)[0], today.isoformat())

    def cumulative(source: dict[int, int], through: int) -> list[int]:
        out, running = [], 0
        for day in range(1, through + 1):
            running += source.get(day, 0)
            out.append(running)
        return out

    last_cum = cumulative(last_daily, last_days)
    this_cum = cumulative(this_daily, today.day)
    peak = money.nice_top(max([last_cum[-1] if last_cum else 0,
                               this_cum[-1] if this_cum else 0, 1]))

    def points(values: list[int]) -> str:
        width, height, pad = 320, 120, 6
        step = (width - 2 * pad) / max(1, axis_days - 1)
        return " ".join(
            f"{round(pad + i * step, 1)},"
            f"{round(height - pad - (value / peak) * (height - 2 * pad), 1)}"
            for i, value in enumerate(values))

    # The scrub reads dollars off the same scale the lines were drawn on; this month's
    # line stops at today, so its tail is null rather than a repeated last value.
    this_scrub = [round(v / 100, 2) for v in this_cum] + [None] * (axis_days - len(this_cum))

    return {
        "days": axis_days,
        "today": today.day,
        "last": {"points": points(last_cum),
                 "total_cents": last_cum[-1] if last_cum else 0},
        "this": {"points": points(this_cum),
                 "total_cents": this_cum[-1] if this_cum else 0},
        "hi": round(peak / 100, 2),
        "labels": [f"Day {d}" for d in range(1, axis_days + 1)],
        "series": [
            {"key": "this", "label": calendar.month_abbr[today.month], "values": this_scrub},
            {"key": "last", "label": calendar.month_abbr[last_mon],
             "values": [round(v / 100, 2) for v in last_cum]},
        ],
        "peak_cents": peak,
        "ticks": [{"pct": round(i / 3 * 100, 1), "label": money.axis_label(peak * i // 3)}
                  for i in range(4)],
        "last_label": month_label(last_month),
        "this_label": month_label(this_month),
        "last_short": calendar.month_abbr[last_mon],
        "this_short": calendar.month_abbr[today.month],
    }


# ---------------------------------------------------------------- year & decade views
def year_grid(household_id: int, year: int, today: date | None = None) -> dict:
    """Twelve months across, the table's categories down, each with its own total.

    Every cell is the same number the month view prints: the grids are built by
    :func:`grid`, so a category's year row is the sum of twelve month rows and nothing
    is re-derived here.
    """
    today = today or db.local_now().date()
    spent = spent_map(household_id)
    months = [f"{year:04d}-{month:02d}" for month in range(1, 13)]
    monthly = spend.monthly_totals(household_id, f"{year:04d}-01-01", f"{year:04d}-12-31")
    cats = categories.list_categories(household_id, include_archived=True)
    grids = {month: grid(household_id, month, spent=spent, today=today,
                         totals=monthly.get(month), cats=cats) for month in months}

    columns = []
    for month in months:
        data = grids[month]
        columns.append({
            "key": month,
            "label": calendar.month_abbr[int(month[5:7])],
            "full": month_label(month),
            "income_cents": data["actual_income_cents"],
            "expense_cents": data["all_spent_cents"],
            "planned_cents": data["budgeted_cents"],
            "is_current": data["is_current"],
        })

    rows: dict[int, dict] = {}
    order: list[int] = []
    for month in months:
        for row in grids[month]["rows"]:
            if row["id"] not in rows:
                rows[row["id"]] = {
                    "id": row["id"], "name": row["name"], "group": row["group"],
                    "group_slug": row["group_slug"], "emoji": row["emoji"],
                    "archived": row["archived"], "months": {}, "total_cents": 0,
                    "planned_cents": 0, "has_plan": False,
                }
                order.append(row["id"])
            bucket = rows[row["id"]]
            bucket["months"][month] = row["spent_cents"]
            bucket["total_cents"] += row["spent_cents"]
            bucket["planned_cents"] += row["budget_cents"]
            bucket["has_plan"] = bucket["has_plan"] or row["has_row"]

    for bucket in rows.values():
        bucket["cells"] = [{"key": month, "cents": bucket["months"].get(month, 0)} for month in months]
        bucket["avg_cents"] = round(bucket["total_cents"] / 12)

    grouped: dict[str, list[dict]] = {}
    for cat_id in order:
        grouped.setdefault(rows[cat_id]["group"], []).append(rows[cat_id])
    group_order = {name: index for index, name in enumerate(categories.GROUPS)}
    groups = [{"name": name, "slug": _slug(name), "rows": grouped[name],
               "total_cents": sum(r["total_cents"] for r in grouped[name]),
               "planned_cents": sum(r["planned_cents"] for r in grouped[name])}
              for name in sorted(grouped, key=lambda n: (group_order.get(n, len(group_order)), n))]

    income = sum(c["income_cents"] for c in columns)
    expense = sum(c["expense_cents"] for c in columns)
    return {
        "year": int(year),
        "prev_year": int(year) - 1,
        "next_year": int(year) + 1,
        "label": str(year),
        "columns": columns,
        "rows": [rows[cat_id] for cat_id in order],
        "groups": groups,
        "income_cents": income,
        "expense_cents": expense,
        "net_cents": income - expense,
        "savings_rate": round((income - expense) / income * 100, 1) if income else None,
        "planned_cents": sum(c["planned_cents"] for c in columns),
        "months_with_data": [c["key"] for c in columns if c["income_cents"] or c["expense_cents"]],
        "today": today.isoformat(),
        "is_current": int(year) == today.year,
    }


def decade_grid(household_id: int, start_year: int, today: date | None = None) -> dict:
    """Ten years across: income, expenses, net and savings rate per year.

    A year the ledger has no rows for prints a dash, never a zero — "we do not know yet"
    and "nothing happened" are different answers and the page says which is which.
    """
    today = today or db.local_now().date()
    years = [int(start_year) + offset for offset in range(10)]
    first = f"{years[0]:04d}-01-01"
    last = f"{years[-1]:04d}-12-31"
    by_month = spend.monthly_totals(household_id, first, last)
    columns = []
    for year in years:
        months = [f"{year:04d}-{month:02d}" for month in range(1, 13)]
        present = [month for month in months if month in by_month]
        income = sum(int(by_month[m]["income_cents"]) for m in present)
        expense = sum(int(by_month[m]["expense_cents"]) for m in present)
        columns.append({
            "year": year,
            "label": str(year),
            "income_cents": income,
            "expense_cents": expense,
            "net_cents": income - expense,
            "savings_rate": round((income - expense) / income * 100, 1) if income else None,
            "has_data": bool(present),
            "is_current": year == today.year,
            "href": f"/budget?view=year&year={year}",
        })
    return {
        "start_year": years[0],
        "end_year": years[-1],
        "prev_start": years[0] - 10,
        "next_start": years[0] + 10,
        "label": f"{years[0]}–{years[-1]}",
        "columns": columns,
        "income_cents": sum(c["income_cents"] for c in columns),
        "expense_cents": sum(c["expense_cents"] for c in columns),
        "net_cents": sum(c["net_cents"] for c in columns),
        "years_with_data": sum(1 for c in columns if c["has_data"]),
        "today": today.isoformat(),
    }


def panel_data(household_id: int, grid_data: dict, income: dict | None = None) -> dict:
    """The sticky right panel: the hero, and planned-vs-actual for the two tabs."""
    income = income or income_section(household_id, grid_data["month"], grid_data)
    planned_income = int(income["planned_cents"])
    actual_income = int(income["actual_cents"])
    planned_expense = int(grid_data["budgeted_cents"])
    actual_expense = int(grid_data["spent_cents"])
    other = int(grid_data["other_cents"])

    def bar(planned: int, actual: int) -> dict:
        pct = min(999, round(actual / planned * 100)) if planned > 0 else (100 if actual else 0)
        return {"planned_cents": planned, "actual_cents": actual,
                "remaining_cents": planned - actual, "pct": pct}

    return {
        "month": grid_data["month"],
        "left_to_budget_cents": grid_data["left_to_budget_cents"],
        "expected_income_cents": planned_income,
        "budgeted_cents": planned_expense,
        "carry_cents": grid_data["carry_cents"],
        "income": bar(planned_income, actual_income),
        "expense": bar(planned_expense, actual_expense),
        "other_cents": other,
        "groups": [{"name": g["name"], "slug": g["slug"],
                    "planned_cents": g["planned_cents"], "actual_cents": g["actual_cents"],
                    "pct": (min(999, round(g["actual_cents"] / g["planned_cents"] * 100))
                            if g["planned_cents"] > 0 else None)}
                   for g in grid_data["groups"]],
        "income_lines": income["lines"],
        "safe": safe_to_spend(household_id, grid_data["month"], plan_grid=grid_data),
    }


# ---------------------------------------------------------------- plan writes
FUTURE_MONTHS = 24


def set_rollover(household_id: int, month: str, category_id: int, on: bool) -> None:
    """Turn a category's rollover on or off for one month.

    Rollover is a property of the envelope, so a category with no envelope yet gets a
    zero-cent row rather than silently doing nothing — otherwise the switch would look
    broken until a plan existed.
    """
    month = month_key(month)
    row = db.query_one(
        "SELECT id FROM budgets WHERE household_id = ? AND month = ? AND category_id = ?",
        (household_id, month, int(category_id)))
    if row is None:
        set_budget(household_id, month, category_id, 0, rollover=bool(on))
        return
    db.execute("UPDATE budgets SET rollover = ?, updated_at = ? WHERE id = ? AND household_id = ?",
               (1 if on else 0, db.utcnow(), row["id"], household_id))


def apply_plan(household_id: int, month: str, category_id: int, cents: int,
               future: bool = False) -> dict:
    """Write one plan, optionally into every future month, and remember how to undo it.

    The previous state of *every* month touched is recorded in `budget_applies`, so the
    undo toast restores the old plan exactly — including months that had no row at all.
    """
    month = month_key(month)
    cents = max(0, int(cents))
    # Refuses a category that belongs to another household, before anything is written.
    if categories.get_category(household_id, int(category_id)) is None:
        raise ValueError("That category is not available.")
    targets = [month]
    if future:
        targets += [shift_month(month, offset) for offset in range(1, FUTURE_MONTHS + 1)]
    previous: dict[str, dict] = {}
    for target in targets:
        row = db.query_one(
            "SELECT budget_cents, rollover FROM budgets WHERE household_id = ? AND month = ?"
            " AND category_id = ?", (household_id, target, int(category_id)))
        previous[target] = ({"cents": int(row["budget_cents"]), "rollover": int(row["rollover"])}
                            if row else None)
        if cents == 0:
            db.execute("DELETE FROM budgets WHERE household_id = ? AND month = ? AND category_id = ?",
                       (household_id, target, int(category_id)))
        else:
            set_budget(household_id, target, category_id, cents)
    import json as _json
    apply_id = db.execute(
        "INSERT INTO budget_applies(household_id, category_id, month, future, previous_json,"
        " created_at) VALUES (?,?,?,?,?,?)",
        (household_id, int(category_id), month, 1 if future else 0,
         _json.dumps(previous, separators=(",", ":")), db.utcnow()))
    return {"apply_id": apply_id, "months": len(targets), "previous": previous}


def undo_apply(household_id: int, apply_id: int) -> int:
    """Put every month an apply touched back exactly as it was. Returns months restored."""
    import json as _json
    row = db.query_one("SELECT * FROM budget_applies WHERE id = ? AND household_id = ?",
                       (int(apply_id), household_id))
    if row is None:
        return 0
    try:
        previous = _json.loads(row["previous_json"] or "{}")
    except ValueError:
        return 0
    restored = 0
    for month, state in previous.items():
        if state is None:
            db.execute("DELETE FROM budgets WHERE household_id = ? AND month = ? AND category_id = ?",
                       (household_id, month, row["category_id"]))
        else:
            set_budget(household_id, month, row["category_id"], int(state.get("cents") or 0),
                       rollover=bool(state.get("rollover")))
        restored += 1
    db.execute("DELETE FROM budget_applies WHERE id = ? AND household_id = ?",
               (int(apply_id), household_id))
    return restored
