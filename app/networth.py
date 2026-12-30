"""Accounts domain logic and net worth snapshots."""
from __future__ import annotations

import bisect
import logging
from datetime import date, timedelta
from urllib.parse import urlencode

from . import db

logger = logging.getLogger(__name__)

LIABILITY_TYPES = {"credit_card", "loan", "mortgage", "other_liability"}
BITCOIN_TYPE = "crypto"

ACCOUNT_TYPES: list[tuple[str, str, str]] = [
    # (value, label, group)
    ("checking", "Checking", "asset"),
    ("savings", "Savings", "asset"),
    ("brokerage", "Brokerage", "asset"),
    ("retirement", "Retirement", "asset"),
    ("hsa", "HSA", "asset"),
    ("529", "529 plan", "asset"),
    ("cash", "Cash", "asset"),
    ("crypto", "Bitcoin", "asset"),
    ("real_estate", "Real estate", "asset"),
    ("other_asset", "Other asset", "asset"),
    ("credit_card", "Credit card", "liability"),
    ("loan", "Loan", "liability"),
    ("mortgage", "Mortgage", "liability"),
    ("other_liability", "Other debt", "liability"),
]

TYPE_LABELS = {value: label for value, label, _ in ACCOUNT_TYPES}
TYPE_GROUPS = {value: group for value, _, group in ACCOUNT_TYPES}


def is_liability(account_type: str) -> bool:
    return account_type in LIABILITY_TYPES


def account_label(account: dict) -> str:
    """What to print for an account: the household's own name, else the bank's.

    One helper for every surface, so the Accounts list, the ledger, the reports and the
    CSV export cannot disagree about what an account is called. `name` stays the
    provider's (or the manual) name and is shown as the subtitle when a display name
    is set.
    """
    return (account.get("display_name") or account.get("name") or "").strip() or "Account"


def owner_label(owner_person, members: list[str] | None = None) -> str:
    """`Shared` or the household member's name. 0 means shared, 1/2 are the people."""
    try:
        owner = int(owner_person or 0)
    except (TypeError, ValueError):
        owner = 0
    if owner <= 0:
        return "Shared"
    members = members or []
    if 0 < owner <= len(members):
        return members[owner - 1]
    return f"Person {owner}"


def household_members(household_id: int) -> list[str]:
    """Member display names in person order (person 1 first)."""
    return [r["display_name"] for r in db.query_all(
        "SELECT display_name FROM users WHERE household_id = ? ORDER BY id", (household_id,))]


def _decorate(item: dict, members: list[str]) -> dict:
    item["label"] = account_label(item)
    item["owner_label"] = owner_label(item.get("owner_person"), members)
    # A letter badge when there is no logo to fetch: the institution's first letter.
    item["initial"] = ((item.get("institution") or item.get("name") or "?")
                       .strip()[:1] or "?").upper()
    item["renamed"] = bool((item.get("display_name") or "").strip())
    return item


def is_bitcoin(account_type: str) -> bool:
    return account_type == BITCOIN_TYPE


def list_accounts(household_id: int, include_archived: bool = False) -> list[dict]:
    sql = (
        "SELECT * FROM accounts WHERE household_id = ?"
        + ("" if include_archived else " AND archived_at IS NULL")
        + " ORDER BY type, display_order, name COLLATE NOCASE"
    )
    rows = db.query_all(sql, (household_id,))
    members = household_members(household_id)
    accounts = []
    for row in rows:
        item = dict(row)
        item["is_liability"] = is_liability(item["type"])
        item["type_label"] = TYPE_LABELS.get(item["type"], item["type"].title())
        accounts.append(_decorate(item, members))
    return accounts


def get_account(household_id: int, account_id: int) -> dict | None:
    row = db.query_one(
        "SELECT * FROM accounts WHERE id = ? AND household_id = ?", (account_id, household_id)
    )
    if row is None:
        return None
    item = dict(row)
    item["is_liability"] = is_liability(item["type"])
    item["type_label"] = TYPE_LABELS.get(item["type"], item["type"].title())
    return _decorate(item, household_members(household_id))


def totals(accounts: list[dict]) -> dict:
    counted = [a for a in accounts if a["include_in_net_worth"]]
    assets = sum(a["current_balance_cents"] for a in counted if not a["is_liability"])
    liabilities = sum(a["current_balance_cents"] for a in counted if a["is_liability"])
    return {
        "assets": assets,
        "liabilities": liabilities,
        "net": assets - liabilities,
        # The counts describe the summed set: an account excluded from net worth is
        # not one of the accounts the totals are built from.
        "asset_count": sum(1 for a in counted if not a["is_liability"]),
        "liability_count": sum(1 for a in counted if a["is_liability"]),
    }


def excluded(accounts: list[dict]) -> dict:
    """Live accounts the balance sheet shows but the totals leave out."""
    rows = [a for a in accounts if not a["include_in_net_worth"]]
    return {
        "count": len(rows),
        "assets": sum(a["current_balance_cents"] for a in rows if not a["is_liability"]),
        "liabilities": sum(a["current_balance_cents"] for a in rows if a["is_liability"]),
        "accounts": rows,
    }


def record_balance(account_id: int, balance_cents: int, as_of: str | None = None, source: str = "manual",
                   available_cents: int | None = None) -> None:
    as_of = as_of or db.local_today().isoformat()
    db.execute(
        """
        INSERT INTO account_balances(account_id, as_of_date, balance_cents, available_cents, source, created_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(account_id, as_of_date)
        DO UPDATE SET balance_cents = excluded.balance_cents,
                      available_cents = excluded.available_cents,
                      source = excluded.source
        """,
        (account_id, as_of, balance_cents, available_cents, source, db.utcnow()),
    )


def recalc(household_id: int, as_of: str | None = None) -> dict:
    """Recompute the household net worth snapshot for a date. Idempotent."""
    as_of = as_of or db.local_today().isoformat()
    accounts = list_accounts(household_id)
    t = totals(accounts)
    db.execute(
        """
        INSERT INTO net_worth_snapshots(as_of_date, household_id, assets_cents, liabilities_cents, net_cents, created_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(as_of_date, household_id)
        DO UPDATE SET assets_cents = excluded.assets_cents,
                      liabilities_cents = excluded.liabilities_cents,
                      net_cents = excluded.net_cents
        """,
        (as_of, household_id, t["assets"], t["liabilities"], t["net"], db.utcnow()),
    )
    return t


def snapshot(household_id: int, as_of: str | None = None) -> dict:
    """Record every account's balance and the household net worth for one day.

    Run nightly so the trend has an unbroken line: page-load snapshots only capture the
    moments someone happened to look, and an evening's balance updates can land after one.
    Idempotent — re-running for the same date updates the row in place.
    """
    as_of = as_of or db.local_today().isoformat()
    accounts = list_accounts(household_id)
    for account in accounts:
        record_balance(account["id"], account["current_balance_cents"], as_of=as_of, source="nightly",
                       available_cents=account.get("available_balance_cents"))
    result = recalc(household_id, as_of)
    result["accounts"] = len(accounts)
    result["as_of"] = as_of
    return result


def series(household_id: int, limit: int | None = None) -> list[dict]:
    """Every snapshot, oldest first. `limit` decimates for drawing, never for math."""
    rows = db.query_all(
        "SELECT as_of_date, assets_cents, liabilities_cents, net_cents FROM net_worth_snapshots"
        " WHERE household_id = ? ORDER BY as_of_date",
        (household_id,),
    )
    # A snapshot taken before the household had any accounts is not history: an
    # all-zero row would draw every chart up from the origin.
    kept = [dict(r) for r in rows if r["assets_cents"] or r["liabilities_cents"]]
    return decimate(kept, limit) if limit else kept


def decimate(rows: list[dict], limit: int) -> list[dict]:
    """Thin a series for the chart, keeping the first and last point.

    "All time" must never quietly lose its oldest snapshot, so the whole history is
    read and the *drawing* is sampled — every figure the page states still comes
    from the full series.
    """
    if limit <= 2 or len(rows) <= limit:
        return rows
    step = (len(rows) - 1) / (limit - 1)
    picks = {round(i * step) for i in range(limit)}
    picks.add(len(rows) - 1)
    return [rows[i] for i in sorted(picks)]


RANGES: list[tuple[str, str]] = [("30d", "30D"), ("ytd", "YTD"), ("1y", "1Y"), ("2y", "2Y"),
                                 ("3y", "3Y"), ("all", "All")]
# Enough points for a 1100px chart; more snapshots than this are sampled, never dropped
# from the figures.
CHART_POINTS = 720
RANGE_LABELS = {
    "30d": "over the last 30 days",
    "1w": "over the last week",
    "1m": "over the last month",
    "3m": "over the last 3 months",
    "6m": "over the last 6 months",
    "ytd": "year to date",
    "1y": "over the last year",
    "2y": "over the last two years",
    "3y": "over the last 3 years",
    "all": "all time",
}


def _range_start(key: str, latest: date) -> date | None:
    if key == "ytd":
        return date(latest.year, 1, 1)
    if key == "1y":
        return latest - timedelta(days=365)
    if key == "2y":
        return latest - timedelta(days=730)
    if key == "3y":
        return latest - timedelta(days=1095)
    if key == "1w":
        return latest - timedelta(days=7)
    if key == "30d" or key == "1m":
        return latest - timedelta(days=30)
    if key == "3m":
        return latest - timedelta(days=91)
    if key == "6m":
        return latest - timedelta(days=182)
    return None


def window(household_id: int, key: str = "30d") -> dict | None:
    """The series clipped to a standard frame, plus the change across that frame.

    `partial` is true when history does not reach back to the frame's start, so
    the UI can say "since Nov 21" instead of pretending to a full 30 days. The
    change is always computed from the full series; only the drawing is sampled.
    """
    if key not in RANGE_LABELS:
        key = "30d"
    rows = series(household_id)
    if not rows:
        return None
    latest = rows[-1]
    latest_date = date.fromisoformat(latest["as_of_date"])
    start = _range_start(key, latest_date)
    if start is None:
        base = rows[0]
        clipped = rows
    else:
        older = [r for r in rows if r["as_of_date"] <= start.isoformat()]
        base = older[-1] if older else rows[0]
        clipped = [r for r in rows if r["as_of_date"] >= base["as_of_date"]]
    base_date = date.fromisoformat(base["as_of_date"])
    span = (latest_date - base_date).days
    delta = latest["net_cents"] - base["net_cents"]
    pct = (delta / abs(base["net_cents"]) * 100) if base["net_cents"] else None
    # Snapshots are sparse, so the nearest base can sit well outside the frame. When it
    # does, name the real date rather than claiming a full 30 days.
    gap = (base_date - start).days if start else 0
    return {
        "key": key, "label": RANGE_LABELS[key], "rows": decimate(clipped, CHART_POINTS),
        "from": base, "to": latest, "delta": delta, "pct": pct, "days": span,
        "partial": bool(start) and gap > 0,
        "approx": bool(start) and abs(gap) > 2,
        # What the caption must say when the frame cannot be honoured.
        "since": base["as_of_date"],
        "frame_start": start.isoformat() if start else rows[0]["as_of_date"],
        "history_start": rows[0]["as_of_date"],
        "points": len(clipped),
    }


ESTIMATE_NOTE = ("Estimated from your transactions and account balances; investments and "
                 "other assets held flat before their first record")
# A reconstructed account may miss its recorded balances by this much (median, relative)
# before the estimate refuses to draw it and holds it flat at its earliest known value.
BACKFILL_TOLERANCE = 0.01


def first_snapshot_date(household_id: int) -> str | None:
    row = db.query_one(
        "SELECT MIN(as_of_date) AS d FROM net_worth_snapshots WHERE household_id = ?",
        (household_id,),
    )
    return row["d"] if row and row["d"] else None


def _transaction_flows(household_id: int, ids: list[int]) -> tuple[dict[int, list[tuple[str, int]]], str | None]:
    """Signed amounts per account by effective date, and the ledger's earliest date.

    `COALESCE(authorized_on, posted_on)` is the app's one effective date — the same one the
    ledger's day sections use — so a pending charge lands on the day it happened.
    """
    if not ids:
        return {}, None
    marks = ",".join("?" * len(ids))
    rows = db.query_all(
        f"SELECT account_id, COALESCE(authorized_on, posted_on) AS d, amount_cents"
        f" FROM transactions WHERE household_id = ? AND deleted_at IS NULL"
        f" AND account_id IN ({marks}) ORDER BY d, id",
        (household_id, *ids),
    )
    flows: dict[int, list[tuple[str, int]]] = {}
    earliest = None
    for row in rows:
        day = row["d"]
        if not day:
            continue
        flows.setdefault(int(row["account_id"]), []).append((day, int(row["amount_cents"] or 0)))
        if earliest is None or day < earliest:
            earliest = day
    return flows, earliest


def _backcalc_value(anchor_day: str, anchor_value: int, days: list[str],
                    cumulative: list[int], day: str) -> int:
    """The balance on `day`, from the anchored balance and the flow that followed it.

    A transaction moves the account by its signed amount whatever the account type is: a
    charge of -750 lowers a checking balance by 750 and raises a card's owed balance by
    750, because a debt is stored as a positive magnitude. Transfers count here — moving
    money between two of our own accounts really does move both balances; this is
    account-level bookkeeping, not the income/spend split.
    """
    start = bisect.bisect_right(days, day)
    stop = bisect.bisect_left(days, anchor_day)
    if stop <= start:
        return anchor_value
    moved = cumulative[stop - 1] - (cumulative[start - 1] if start else 0)
    return anchor_value - moved


def estimated_history(household_id: int, limit: int | None = None) -> dict:
    """Net worth before the first real snapshot, derived from `account_balances`.

    The honest way to draw 2024-10 onward when snapshots only start in 2026-11: for each
    day the balance file covers, every account included in net worth contributes the last
    balance recorded at or before that day. An account whose history starts later is held
    *backwards* at its first recorded balance, and one with no balance rows at all (a
    house, a wallet, a plan) is held at today's balance. That is why the series is marked
    estimated — the untracked part is a flat assumption, not observed history.

    Nothing is written: `net_worth_snapshots` keeps only real snapshots, so every figure
    the rest of the app prints stays exactly what it was.
    """
    first = first_snapshot_date(household_id)
    if not first:
        return {"rows": [], "start": None, "end": None, "join": None, "points": 0,
                "accounts": 0, "held_flat": 0, "from_history": 0}
    accounts = [a for a in list_accounts(household_id) if a["include_in_net_worth"]]
    if not accounts:
        return {"rows": [], "start": None, "end": None, "join": first, "points": 0,
                "accounts": 0, "held_flat": 0, "from_history": 0}
    ids = [a["id"] for a in accounts]
    marks = ",".join("?" * len(ids))
    rows = db.query_all(
        f"SELECT account_id, as_of_date, balance_cents FROM account_balances"
        f" WHERE account_id IN ({marks}) ORDER BY account_id, as_of_date",
        tuple(ids),
    )
    by_account: dict[int, list[tuple[str, int]]] = {}
    for r in rows:
        by_account.setdefault(r["account_id"], []).append((r["as_of_date"], r["balance_cents"]))
    balance_dates = sorted({r["as_of_date"] for r in rows if r["as_of_date"] < first})
    if not balance_dates:
        return {"rows": [], "start": None, "end": None, "join": first, "points": 0,
                "accounts": len(accounts), "held_flat": 0, "from_history": 0,
                "from_transactions": 0, "accuracy": {}}

    # The transaction ledger is the only evidence older than the first balance row. For an
    # account whose balance history starts in 2024, the balance on any earlier day is the
    # first recorded balance minus every transaction that landed between that day and the
    # anchor. Nothing here is stored; it is a read-time reconstruction and is drawn dashed.
    flows, earliest_txn = _transaction_flows(household_id, ids)
    first_row_date = min(pairs[0][0] for pairs in by_account.values())

    # Days to draw: the balance file's own dates (unchanged, so 2024-10 onward is the real
    # file) plus one row per day from the earliest transaction up to the first balance row.
    dates = set(balance_dates)
    if earliest_txn and earliest_txn < first_row_date:
        day = date.fromisoformat(earliest_txn)
        stop = date.fromisoformat(first_row_date)
        while day < stop:
            dates.add(day.isoformat())
            day += timedelta(days=1)
    dates = sorted(d for d in dates if d < first)

    # Per account: a list of days and balances, plus what to use before its first row.
    series_for: dict[int, tuple[list[str], list[int], int]] = {}
    backcalc: dict[int, tuple[str, int, list[str], list[int]]] = {}
    accuracy: dict[str, dict] = {}
    for account in accounts:
        pairs = by_account.get(account["id"]) or []
        if pairs:
            series_for[account["id"]] = ([p[0] for p in pairs], [p[1] for p in pairs],
                                         pairs[0][1])
        else:
            series_for[account["id"]] = ([], [], int(account["current_balance_cents"]))
        account_flows = flows.get(int(account["id"])) or []
        if not pairs or not account_flows:
            continue
        anchor_day, anchor_value = pairs[0]
        days = [f[0] for f in account_flows]
        cumulative: list[int] = []
        running = 0
        for _day, cents in account_flows:
            running += cents
            cumulative.append(running)
        # Does the model reproduce the balances it can see? The test is one step at a time:
        # predict each recorded balance from the one before it plus the flow in between.
        # A short step is what the backward walk actually does, so a median step error is
        # the honest measure of it; a cumulative error over two years would only restate
        # the ledger's own gaps.
        errors = []
        abs_errors = []
        for (prev_day, prev_value), (row_day, row_value) in zip(pairs, pairs[1:]):
            predicted = _backcalc_value(prev_day, prev_value, days, cumulative, row_day)
            abs_errors.append(abs(predicted - row_value))
            if row_value:
                errors.append(abs(predicted - row_value) / abs(row_value))
        kind = account.get("type") or "other"
        bucket = accuracy.setdefault(kind, {"accounts": 0, "tested": 0, "used": 0,
                                            "median_pct": None, "p90_pct": None,
                                            "max_pct": None, "median_abs_cents": None,
                                            "_medians": [], "_p90": [], "_abs": []})
        bucket["accounts"] += 1
        if errors:
            errors.sort()
            median = errors[len(errors) // 2]
            bucket["tested"] += 1
            bucket["max_pct"] = max(bucket["max_pct"] or 0.0, max(errors)) * 100.0
            bucket["_medians"].append(median * 100.0)
            bucket["_p90"].append(errors[int(len(errors) * 0.9)] * 100.0)
            abs_errors.sort()
            bucket["_abs"].append(abs_errors[len(abs_errors) // 2])
            if median < BACKFILL_TOLERANCE:
                backcalc[account["id"]] = (anchor_day, anchor_value, days, cumulative)
                bucket["used"] += 1
    for bucket in accuracy.values():
        def _mid(values):
            values = sorted(values)
            return round(values[len(values) // 2], 3) if values else None
        bucket["median_pct"] = _mid(bucket.pop("_medians", []))
        bucket["p90_pct"] = _mid(bucket.pop("_p90", []))
        bucket["median_abs_cents"] = _mid(bucket.pop("_abs", []))
        bucket["median_abs_cents"] = int(bucket["median_abs_cents"]) if bucket["median_abs_cents"] is not None else None
        bucket["max_pct"] = round(bucket["max_pct"], 3) if bucket["max_pct"] is not None else None
    held_flat = sum(1 for a in accounts if not by_account.get(a["id"]))
    # Monarch's export changed the sign it uses for debts part-way through the file (every
    # liability row before 2026 is negative, every recent one positive, and the positive
    # ones match the Stand's own balance). A debt is a magnitude here, so the estimate
    # takes the absolute value of a liability's balance rather than trusting the export's
    # sign on any given day.
    liability = {a["id"]: a["is_liability"] for a in accounts}

    out: list[dict] = []
    for day in dates:
        assets = liabilities = 0
        for account in accounts:
            days, values, fallback = series_for[account["id"]]
            index = bisect.bisect_right(days, day) - 1
            if index >= 0:
                value = values[index]
            elif account["id"] in backcalc:
                anchor_day, anchor_value, flow_days, cumulative = backcalc[account["id"]]
                value = _backcalc_value(anchor_day, anchor_value, flow_days, cumulative, day)
            else:
                value = fallback
            if liability[account["id"]]:
                liabilities += abs(value)
            else:
                assets += value
        out.append({"as_of_date": day, "assets_cents": int(assets),
                    "liabilities_cents": int(liabilities), "net_cents": int(assets - liabilities),
                    "estimated": True})

    last = out[-1]
    real = series(household_id)
    first_net = real[0]["net_cents"] if real else 0
    gap = last["net_cents"] - first_net
    return {
        "rows": decimate(out, limit) if limit else out,
        "start": out[0]["as_of_date"], "end": last["as_of_date"], "join": first,
        "points": len(out), "accounts": len(accounts), "held_flat": held_flat,
        "from_history": len(accounts) - held_flat,
        "from_transactions": len(backcalc),
        "accuracy": accuracy,
        "join_assets_cents": last["assets_cents"],
        "join_liabilities_cents": last["liabilities_cents"],
        "join_net_cents": last["net_cents"],
        "first_real_net_cents": first_net,
        "join_gap_cents": gap,
        "join_gap_pct": (abs(gap) / abs(first_net) * 100.0) if first_net else None,
    }


def estimated_chart(estimate: dict, real_rows: list[dict], width: int = 640,
                    height: int = 160, pad: float = 6.0) -> dict | None:
    """Two polylines on one scale: the estimated prefix (dashed) and the real tail.

    The dashed segment ends on the first real snapshot, so the two lines meet instead of
    leaving a gap; hiding the estimate leaves the real line exactly where it was.
    """
    est = (estimate or {}).get("rows") or []
    if not est or not real_rows:
        return None
    combined = est + real_rows
    values = [r["net_cents"] for r in combined]
    lo, hi = min(values), max(values)
    if hi == lo:
        hi = lo + 1
    step = (width - 2 * pad) / max(1, len(values) - 1)

    def xy(index: int) -> str:
        x = pad + index * step
        y = height - pad - (values[index] - lo) * (height - 2 * pad) / (hi - lo)
        return f"{x:.1f},{y:.1f}"

    def area(points: str, first_index: int, last_index: int) -> str:
        left = xy(first_index).split(",")[0]
        right = xy(last_index).split(",")[0]
        return f"{left},{height - pad} {points} {right},{height - pad}"

    est_points = " ".join(xy(i) for i in range(0, len(est)))
    tail = " ".join(xy(i) for i in range(len(est), len(values)))
    # With the estimate shown the solid line begins at the last estimated point, so the
    # two segments meet; with it hidden the solid line begins at the first real snapshot.
    joined = xy(len(est) - 1) + (" " + tail if tail else "")
    real_only = xy(len(est)) + (" " + tail if tail else "")
    return {
        "est_points": est_points,
        "real_points": joined,
        "real_area": area(joined, len(est) - 1, len(values) - 1),
        "real_only_points": real_only,
        "real_only_area": area(real_only, len(est), len(values) - 1),
        "start": est[0]["as_of_date"], "end": combined[-1]["as_of_date"],
        "join": real_rows[0]["as_of_date"], "est_count": len(est),
        "lo": lo, "hi": hi,
    }


def estimate_for_window(estimate: dict, win: dict | None, width: int = 640,
                        height: int = 160) -> dict | None:
    """The estimated prefix clipped to one frame, or None when the frame has no gap.

    A frame that starts before the first snapshot gets the dashes for exactly the days the
    estimate covers before it — 1Y and 2Y on a household whose snapshots start eight weeks
    ago, not just All.
    """
    rows = (win or {}).get("rows") or []
    est = (estimate or {}).get("rows") or []
    if not rows or not est:
        return None
    first = rows[0]["as_of_date"]
    # The dashes start where the frame starts, not where the ledger does: a 30-day view
    # must not draw four years of estimate beside one month of snapshots. `from` is the
    # snapshot at the frame's start, so the frame's own calendar start is what clips it.
    floor = ""
    latest = rows[-1]["as_of_date"] if rows else ""
    if latest:
        start = _range_start((win or {}).get("key") or "1m", date.fromisoformat(latest))
        floor = start.isoformat() if start else ""
    clipped = [r for r in est if r["as_of_date"] < first and r["as_of_date"] >= floor]
    if not clipped:
        return None
    return estimated_chart({"rows": clipped}, rows, width=width, height=height)


def range_tabs(household_id: int, active: str, estimate: dict | None = None) -> list[dict]:
    """The range tabs, with the ones the history cannot honour marked unavailable.

    Three tabs showing one identical number under three labels is worse than a
    disabled tab: `available` is false whenever the frame starts before the first
    snapshot and nothing reconstructs the gap. With an estimate that reaches back
    through the frame, the tab is honest again and stays a link.
    """
    tabs = []
    est_start = (estimate or {}).get("start") or ""
    rows = series(household_id)
    latest = date.fromisoformat(rows[-1]["as_of_date"]) if rows else None
    for key, label in RANGES:
        win = window(household_id, key)
        covered = False
        if estimate and est_start and latest is not None:
            start = _range_start(key, latest)
            if start is None:
                covered = bool(est_start and est_start < (rows[0]["as_of_date"] if rows else ""))
            else:
                covered = est_start <= start.isoformat()
        tabs.append({
            "key": key, "label": label,
            "available": bool(win) and (key == "all" or not win["partial"] or covered),
            "active": key == active,
            "estimated": bool(covered and (win or {}).get("partial")),
        })
    return tabs


def change_since(household_id: int, days: int = 30) -> dict | None:
    """Compare the latest snapshot with the oldest one within the window."""
    win = window(household_id, "30d" if days == 30 else "all")
    if win is None or win["from"]["as_of_date"] == win["to"]["as_of_date"]:
        return None
    return win


def sparkline_points(rows: list[dict], width: int = 640, height: int = 120, pad: int = 8) -> dict:
    """Build SVG polyline points for the net worth series."""
    if not rows:
        return {"points": "", "area": "", "min": 0, "max": 0}
    values = [r["net_cents"] for r in rows]
    lo, hi = min(values), max(values)
    span = hi - lo or 1
    n = len(rows)
    coords = []
    for i, value in enumerate(values):
        x = pad + (width - 2 * pad) * (i / max(1, n - 1))
        y = height - pad - (height - 2 * pad) * ((value - lo) / span)
        coords.append((round(x, 1), round(y, 1)))
    points = " ".join(f"{x},{y}" for x, y in coords)
    area = f"{pad},{height - pad} " + points + f" {width - pad},{height - pad}"
    return {"points": points, "area": area, "min": lo, "max": hi, "first": coords[0], "last": coords[-1]}


def line_points(values, width: int = 640, height: int = 160, pad: float = 6.0,
                lo: int | None = None, hi: int | None = None) -> str:
    n = len(values)
    if not n:
        return ""
    if n == 1:
        return f"{width / 2:.1f},{height / 2:.1f}"
    lo = min(values) if lo is None else lo
    hi = max(values) if hi is None else hi
    if hi == lo:
        hi = lo + 1
    step = (width - 2 * pad) / (n - 1)
    return " ".join(
        f"{pad + i * step:.1f},{height - pad - (v - lo) * (height - 2 * pad) / (hi - lo):.1f}"
        for i, v in enumerate(values)
    )


def chart_geometry(rows: list[dict], width: int = 640, height: int = 160) -> dict:
    """SVG geometry for the two net worth charts.

    The net worth line is drawn in dollars on its own scale. Assets and
    liabilities are drawn as percent growth from the first snapshot, otherwise
    their difference in magnitude flattens both lines.
    """
    if not rows:
        return {}
    net = [r["net_cents"] for r in rows]
    assets = [r["assets_cents"] for r in rows]
    liabilities = [r["liabilities_cents"] for r in rows]

    def growth(values):
        base = values[0]
        return [0.0 if not base else (v - base) / base * 100.0 for v in values]

    g_assets, g_liabilities = growth(assets), growth(liabilities)
    lo = min(g_assets + g_liabilities)
    hi = max(g_assets + g_liabilities)
    if hi == lo:
        hi = lo + 1
    net_points = line_points(net, width, height)
    zero_y = None
    if lo <= 0 <= hi:
        zero_y = round(height - 6 - (0 - lo) * (height - 12) / (hi - lo), 1)
    return {
        "net": {"points": net_points,
                "area": f"6,{height - 6} {net_points} {width - 6},{height - 6}"},
        "assets": {"points": line_points(g_assets, width, height, lo=lo, hi=hi)},
        "liabilities": {"points": line_points(g_liabilities, width, height, lo=lo, hi=hi)},
        "zero_y": zero_y,
        "growth_range": {"lo": round(lo, 2), "hi": round(hi, 2)},
    }


def chart_payload(rows: list[dict], estimated: int = 0) -> dict:
    """The numbers the drag scrubber reads out, one entry per snapshot.

    `estimated` marks how many of the leading points were derived from balances rather
    than read from a snapshot, so the readout can say so.
    """
    return {
        "labels": [r["as_of_date"] for r in rows],
        "estimated": [i < estimated for i in range(len(rows))] if estimated else [],
        "series": [
            {"key": "net", "name": "Net worth", "values": [r["net_cents"] for r in rows]},
            {"key": "assets", "name": "Assets", "values": [r["assets_cents"] for r in rows]},
            {"key": "liabilities", "name": "Liabilities",
             "values": [r["liabilities_cents"] for r in rows]},
        ],
    }


def group_by_institution(accounts):
    """Balance-sheet sections: institutions A-Z, accounts without one last.

    Order inside a section is whatever ``list_accounts`` produced (assets before
    liabilities), so a Chase section reads top to bottom like the sheet.
    """
    buckets: dict[str, list] = {}
    for account in accounts:
        name = (account.get("institution") or "").strip()
        buckets.setdefault(name or "No institution", []).append(account)
    return [
        {"name": name, "accounts": buckets[name]}
        for name in sorted(buckets, key=lambda n: (n == "No institution", n.lower()))
    ]


# ---------------------------------------------------------------- one chart, three surfaces
# The Dashboard card, the Accounts Overview and the Net worth page draw the same chart. One
# payload builder and one template macro serve all three, so a range pill, a crosshair or a
# dashed estimate cannot work on one screen and be dead on another.
SERIES_OPTIONS: tuple[tuple[str, str], ...] = (("net", "Net worth"), ("assets", "Assets"),
                                               ("liabilities", "Liabilities"),
                                               ("performance", "Performance"))
CHART_RANGES: tuple[tuple[str, str], ...] = (("1w", "1W"), ("1m", "1M"), ("3m", "3M"),
                                             ("6m", "6M"), ("ytd", "YTD"), ("1y", "1Y"),
                                             ("2y", "2Y"), ("all", "All"))


def chart_href(base: str, params: dict, fragment: str = "") -> str:
    clean = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    query = urlencode(clean)
    return base + (("?" + query) if query else "") + (fragment or "")


def performance_curve(household_id: int, key: str, *, fetch: bool = True) -> dict | None:
    """The backtest line for a chart range, or None when there is nothing to draw.

    This is the one place the chart asks for prices. Every surface that offers the
    Performance pill goes through `chart_view`, so none of them can render the pill
    without data (the 2.0.3 unification left two of the three passing nothing, and the
    pill drew an empty box for a whole release). A price source hiccup is logged and
    renders the empty note — it must never take the page down.
    """
    from . import performance  # performance imports networth; keep the cycle off module load
    try:
        return performance.curve(household_id, days=performance.days_for(key), fetch=fetch)
    except Exception:  # noqa: BLE001 — a quote source failing is not a page failure
        logger.warning("performance curve failed for range %s", key, exc_info=True)
        return None


def chart_view(household_id: int, key: str = "1m", *, series: str = "net",
               base: str = "/net-worth", range_param: str = "range",
               series_param: str = "", extra: dict | None = None, fragment: str = "",
               width: int = 640, height: int = 160, perf: dict | None = None,
               perf_fetch: bool = True,
               allow_estimate: bool = True, series_options: bool = True) -> dict:
    """Everything one net worth chart needs, for any surface that draws it."""
    # Old links keep working: the dashboard used to offer 30D and 3Y.
    key = {"30d": "1m", "3y": "2y"}.get((key or "").lower(), (key or "").lower())
    key = key if key in RANGE_LABELS else "1m"
    series = series if series in dict(SERIES_OPTIONS) else "net"
    if series == "performance" and perf is None:
        # The chart asks for its own line, so a caller cannot offer the pill and pass nothing.
        # `perf_fetch=False` (Dashboard, Net worth) reads only the cached closes: those pages
        # can sit open all day, and `investing.warm()` fills the cache in the background.
        perf = performance_curve(household_id, key, fetch=perf_fetch)
    estimate = estimated_history(household_id) if allow_estimate else {"rows": [], "start": None}
    win = window(household_id, key)
    rows = (win or {}).get("rows") or []
    estimated = estimate_for_window(estimate, win, width=width, height=height) if series == "net" else None
    est_rows = [r for r in (estimate.get("rows") or [])
                if rows and r["as_of_date"] < rows[0]["as_of_date"]] if estimated else []
    if series == "performance":
        # `performance.curve()` returns benchmark lines plus the dates; accept a bare
        # values/labels pair too so a caller can hand in either shape.
        lines = (perf or {}).get("lines") or []
        values = list(lines[0]["values"]) if lines else list((perf or {}).get("values") or [])
        labels = list((perf or {}).get("dates") or (perf or {}).get("labels") or [])
        if len(values) > 1:
            geometry = line_points(values, width, height)
            data = {"labels": labels, "estimated": [],
                    "series": [{"key": "performance", "name": "Investments", "values": values}]}
            unit, has_data = "pct", True
            start, end = labels[0], labels[-1]
        else:
            geometry, data, unit, has_data = "", {"labels": [], "series": [], "estimated": []}, "pct", False
            start = end = ""
        area = f"6,{height - 6} {geometry} {width - 6},{height - 6}" if geometry else ""
    else:
        charted = [r for r in rows]
        data = chart_payload(est_rows + charted, estimated=len(est_rows))
        for entry in data["series"]:
            if entry["key"] != series:
                entry["values"] = [None] * len(entry["values"])
        data["series"] = [entry for entry in data["series"] if entry["key"] == series]
        unit = "money"
        geometry = estimated["real_points"] if estimated else ""
        if not estimated:
            values = [r["net_cents"] if series == "net" else
                      (r["assets_cents"] if series == "assets" else r["liabilities_cents"])
                      for r in rows]
            geometry = line_points(values, width, height) if len(values) > 1 else ""
        area = (estimated["real_area"] if estimated else
                (f"6,{height - 6} {geometry} {width - 6},{height - 6}" if geometry else ""))
        # One real snapshot plus a reconstructed prefix is a drawable line; the old rule
        # ("two snapshots") left a household with a single snapshot staring at an empty box.
        has_data = bool(geometry) and (len(rows) > 1 or bool(est_rows))
        start = est_rows[0]["as_of_date"] if est_rows else (rows[0]["as_of_date"] if rows else "")
        end = rows[-1]["as_of_date"] if rows else ""
    common = dict(extra or {})
    ranges = []
    for rkey, label in CHART_RANGES:
        tab = _range_status(household_id, rkey, key, estimate)
        params = dict(common)
        params[range_param] = rkey
        if series_param:
            params[series_param] = series
        ranges.append({**tab, "label": label,
                       "href": chart_href(base, params, fragment)})
    series_list = []
    if series_options:
        for skey, label in SERIES_OPTIONS:
            # Performance stays offered even when its price cache is cold: the pill is how
            # the household asks for the backtest, and the chart says it is still loading.
            pass
            params = dict(common)
            params[range_param] = key
            if series_param:
                params[series_param] = skey
            series_list.append({"key": skey, "label": label, "active": skey == series,
                                "href": chart_href(base, params, fragment)})
    return {"key": key, "series": series, "unit": unit, "width": width, "height": height,
            "rows": rows, "win": win, "data": data, "chart": estimated,
            "points": geometry, "area": area, "has_data": has_data,
            "start": start, "end": end, "ranges": ranges, "series_options": series_list,
            "real_start": rows[0]["as_of_date"] if rows else "",
            "note": ESTIMATE_NOTE, "estimated": bool(estimated) or bool(est_rows),
            "empty": ("No price history yet" if series == "performance" else
                      "Not enough history in this range yet — one snapshot is written every "
                      "night and whenever a balance changes."),
            "estimate": estimate}


def _range_status(household_id: int, key: str, active: str, estimate: dict | None) -> dict:
    win = window(household_id, key)
    rows = series(household_id)
    est_start = (estimate or {}).get("start") or ""
    latest = date.fromisoformat(rows[-1]["as_of_date"]) if rows else None
    covered = False
    if est_start and latest is not None:
        start = _range_start(key, latest)
        if start is None:
            covered = bool(rows and est_start < rows[0]["as_of_date"])
        else:
            covered = est_start <= start.isoformat()
    return {"key": key, "active": key == active,
            "available": bool(win) and (key == "all" or not win["partial"] or covered),
            "estimated": bool(covered and (win or {}).get("partial"))}
