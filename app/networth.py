"""Accounts domain logic and net worth snapshots."""
from __future__ import annotations

import bisect
from datetime import date, timedelta

from . import db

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


RANGES: list[tuple[str, str]] = [("30d", "30D"), ("ytd", "YTD"), ("1y", "1Y"), ("3y", "3Y"), ("all", "All")]
# Enough points for a 1100px chart; more snapshots than this are sampled, never dropped
# from the figures.
CHART_POINTS = 720
RANGE_LABELS = {
    "30d": "over the last 30 days",
    "1m": "over the last month",
    "3m": "over the last 3 months",
    "6m": "over the last 6 months",
    "ytd": "year to date",
    "1y": "over the last year",
    "3y": "over the last 3 years",
    "all": "all time",
}


def _range_start(key: str, latest: date) -> date | None:
    if key == "ytd":
        return date(latest.year, 1, 1)
    if key == "1y":
        return latest - timedelta(days=365)
    if key == "3y":
        return latest - timedelta(days=1095)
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


ESTIMATE_NOTE = "Estimated from account balances; untracked assets held flat"


def first_snapshot_date(household_id: int) -> str | None:
    row = db.query_one(
        "SELECT MIN(as_of_date) AS d FROM net_worth_snapshots WHERE household_id = ?",
        (household_id,),
    )
    return row["d"] if row and row["d"] else None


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
    dates = sorted({r["as_of_date"] for r in rows if r["as_of_date"] < first})
    if not dates:
        return {"rows": [], "start": None, "end": None, "join": first, "points": 0,
                "accounts": len(accounts), "held_flat": 0, "from_history": 0}

    # Per account: a list of days and balances, plus what to use before its first row.
    series_for: dict[int, tuple[list[str], list[int], int]] = {}
    for account in accounts:
        pairs = by_account.get(account["id"]) or []
        if pairs:
            series_for[account["id"]] = ([p[0] for p in pairs], [p[1] for p in pairs],
                                         pairs[0][1])
        else:
            series_for[account["id"]] = ([], [], int(account["current_balance_cents"]))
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
            value = values[index] if index >= 0 else fallback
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


def range_tabs(household_id: int, active: str) -> list[dict]:
    """The range tabs, with the ones the history cannot honour marked unavailable.

    Three tabs showing one identical number under three labels is worse than a
    disabled tab: `available` is false whenever the frame starts before the first
    snapshot, and the template renders those as plain text, not links.
    """
    tabs = []
    for key, label in RANGES:
        win = window(household_id, key)
        tabs.append({
            "key": key, "label": label,
            "available": bool(win) and (key == "all" or not win["partial"]),
            "active": key == active,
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
