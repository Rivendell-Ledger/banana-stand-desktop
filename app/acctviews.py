"""The Accounts page's view-model: type cards, sparklines, the hero window, attribution,
data health and the summary panel.

Nothing here defines money. Every figure is derived from columns that already exist —
`accounts`, `account_balances`, `net_worth_snapshots`, `transactions`, `plaid_items` — so
the hero, the group totals and the snapshot cannot disagree with Home or Net worth. The
one place this module *classifies* (attribution's buckets) is labelled as an estimate in
the template and reconciles to the snapshot delta by a stated residual.
"""
from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from . import db, money, networth, portfolio

# ---------------------------------------------------------------- type groups
# Monarch's order, in the Stand's own words. A type lives in exactly one card, so the
# cards partition the balance sheet and their totals add up to the hero.
GROUP_ORDER: tuple[tuple[str, str, str], ...] = (
    # key, label, kind (asset | liability)
    ("cash", "Cash", "asset"),
    ("credit_card", "Credit cards", "liability"),
    ("loans", "Loans & mortgage", "liability"),
    ("investments", "Investments", "asset"),
    ("retirement", "Retirement", "asset"),
    ("crypto", "Crypto / Bitcoin", "asset"),
    ("property", "Real estate & manual assets", "asset"),
    ("other", "Other", "asset"),
)
GROUP_LABELS = {key: label for key, label, _ in GROUP_ORDER}
GROUP_KIND = {key: kind for key, _, kind in GROUP_ORDER}

_TYPE_GROUP = {}
for _key, _label, _kind in GROUP_ORDER:
    _TYPE_GROUP[_key] = _key
_TYPE_GROUP.update({
    "checking": "cash", "savings": "cash", "cash": "cash",
    "credit_card": "credit_card",
    "loan": "loans", "mortgage": "loans", "other_liability": "loans",
    "brokerage": "investments",
    "retirement": "retirement", "hsa": "retirement", "529": "retirement",
    "crypto": "crypto",
    "real_estate": "property", "other_asset": "property",
})

INVESTMENT_TYPES = {"brokerage", "retirement", "hsa", "529", "crypto"}
CASH_TYPES = {"checking", "savings", "cash", "credit_card", "loan", "mortgage", "other_liability"}


def group_for(account_type: str) -> str:
    return _TYPE_GROUP.get(account_type or "", "other")


# ---------------------------------------------------------------- periods
# Six frames for the hero. `days` is None for the calendar frames, which use the same
# `networth.window` rules the Net worth page has always used (including its "history is
# shorter than this frame" honesty).
PERIODS: tuple[tuple[str, str, str], ...] = (
    ("1m", "1M", "30d"),
    ("3m", "3M", "3m"),
    ("6m", "6M", "6m"),
    ("ytd", "YTD", "ytd"),
    ("1y", "1Y", "1y"),
    ("all", "All", "all"),
)
PERIOD_KEYS = {key: window for key, _, window in PERIODS}
PERIOD_LABELS = {key: label for key, label, _ in PERIODS}
CHART_KEYS = (("net", "Net worth"), ("assets", "Assets"), ("liabilities", "Liabilities"),
              ("performance", "Performance"))


def period_key(value: str | None) -> str:
    value = (value or "").strip().lower()
    return value if value in PERIOD_KEYS else "1m"


def view_qs(base: dict, **over) -> str:
    """A query string for a link that keeps the page's view state.

    Built in Python, not in the template: a Jinja filter cannot take keyword arguments
    and a macro cannot see the block's own variables (P3 paid for that lesson).
    """
    merged = {key: value for key, value in (base or {}).items() if value not in (None, "")}
    for key, value in over.items():
        if value in (None, ""):
            merged.pop(key, None)
        else:
            merged[key] = value
    return urlencode(merged)


def window(hid: int, period: str | None) -> dict | None:
    """The hero's window, in the Accounts page's own frame names."""
    return networth.window(hid, PERIOD_KEYS.get(period_key(period), "30d"))


# ---------------------------------------------------------------- history
def series_dates(days: int = 30, end: date | None = None) -> list[str]:
    end = end or db.local_today()
    return [(end - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]


def base_balances(hid: int, as_of: str, max_age_days: int = 3) -> dict[int, int]:
    """Each account's last recorded balance on or before `as_of`.

    `max_age_days` is what makes the baseline honest: the nightly job writes a row per
    account per day, so a balance older than a few days means the account had already left
    the sheet (archived, or no longer synced). Without the window an archived duplicate
    came back as a "closed account" *and* again as a positive adjustment — two large,
    opposite bars that cancelled out and explained nothing.
    """
    cutoff = (date.fromisoformat(as_of) - timedelta(days=max(0, max_age_days))).isoformat()
    rows = db.query_all(
        """SELECT b.account_id, b.balance_cents
           FROM account_balances b
           JOIN (SELECT account_id, MAX(as_of_date) AS day FROM account_balances
                  WHERE as_of_date <= ? GROUP BY account_id) m
             ON m.account_id = b.account_id AND m.day = b.as_of_date
           JOIN accounts a ON a.id = b.account_id
           WHERE a.household_id = ? AND b.as_of_date >= ?""",
        (as_of, hid, cutoff),
    )
    return {int(r["account_id"]): int(r["balance_cents"]) for r in rows}


def account_series(hid: int, account_ids: list[int], days: int = 30) -> dict[int, list]:
    """Forward-filled daily balances for the sparklines.

    A day with no recorded balance repeats the last one — that is what the balance was —
    and the days before an account's first record are `None`, so a three-day-old account
    does not draw a flat line back to last month.
    """
    dates = series_dates(days)
    if not account_ids:
        return {}
    marks = ",".join("?" for _ in account_ids)
    rows = db.query_all(
        f"""SELECT b.account_id, b.as_of_date, b.balance_cents FROM account_balances b
            JOIN accounts a ON a.id = b.account_id
            WHERE a.household_id = ? AND b.account_id IN ({marks})
              AND b.as_of_date BETWEEN ? AND ?
            ORDER BY b.as_of_date""",
        (hid, *account_ids, dates[0], dates[-1]),
    )
    per: dict[int, dict[str, int]] = {}
    for row in rows:
        per.setdefault(int(row["account_id"]), {})[row["as_of_date"]] = int(row["balance_cents"])
    out: dict[int, list] = {}
    for account_id in account_ids:
        found = per.get(account_id, {})
        last = None
        series = []
        for day in dates:
            if day in found:
                last = found[day]
            series.append(last)
        # Everything after the last real reading is that reading — including today.
        out[account_id] = series
    return out


def _age_text(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        from datetime import datetime
        stamp = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "unknown"
    now = db.local_now()
    local = stamp.astimezone(now.tzinfo) if stamp.tzinfo else stamp
    minutes = max(0, int((now - local).total_seconds() // 60))
    if minutes < 2:
        return "just now"
    if minutes < 60:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'' if hours == 1 else 's'} ago"
    days = hours // 24
    return f"{days} day{'' if days == 1 else 's'} ago"


def _short_age(iso: str | None) -> str:
    """The row's chip-sized version: '14 min ago', '3 h ago', '2 d ago'."""
    text = _age_text(iso)
    if text in ("never", "unknown", "just now"):
        return text
    return (text.replace(" minutes ago", " min ago").replace(" minute ago", " min ago")
                .replace(" hours ago", " h ago").replace(" hour ago", " h ago")
                .replace(" days ago", " d ago").replace(" day ago", " d ago"))


def sync_state(account: dict, feed: dict | None) -> dict:
    """The 'synced N hours ago' line and the status chips for one account."""
    feed = feed or {}
    text = _short_age(account.get("updated_at"))
    chips: list[dict] = []
    if account.get("is_manual") and not account.get("plaid_item_id"):
        chips.append({"label": "manual", "cls": "chip-muted",
                      "title": "Hand-kept: this balance changes only when you edit it"})
    if feed.get("status") == "login_required":
        chips.append({"label": "needs login", "cls": "chip-pending",
                      "title": "The bank wants a fresh sign-in. Reconnect it in Settings → Institutions."})
    elif feed.get("status") not in (None, "good"):
        chips.append({"label": "error", "cls": "chip-pending",
                      "title": f"The connection reported {feed.get('status')}. Fix it in Settings → Institutions."})
    elif feed.get("stale") and not feed.get("manual"):
        chips.append({"label": "stopped syncing", "cls": "chip-pending",
                      "title": f"No fresh balance since {feed.get('as_of') or 'the last sync'}"})
    if account.get("hidden"):
        chips.append({"label": "hidden", "cls": "chip-muted",
                      "title": "Hidden from this list; still counted in net worth"})
    if not account.get("include_in_net_worth"):
        chips.append({"label": "not in net worth", "cls": "chip-muted",
                      "title": "Left out of assets, liabilities and the net-worth total"})
    return {"text": text, "chips": chips, "status": feed.get("status"),
            "age_days": feed.get("age_days"), "stale": bool(feed.get("stale"))}


def utilization(account: dict) -> dict | None:
    """A credit card's share of its limit, when a limit is on file."""
    if account.get("type") != "credit_card":
        return None
    limit = int(account.get("credit_limit_cents") or 0)
    if limit <= 0:
        return None
    pct = int(account.get("current_balance_cents") or 0) / limit * 100
    return {"pct": round(pct, 1),
            "label": f"{pct:.0f}% of limit",
            "over": pct >= 90,
            "limit_cents": limit}


# ---------------------------------------------------------------- cards
SORTS = (("order", "Custom order"), ("name", "Name"), ("balance", "Balance"),
         ("change", "Period change"))


def _sort_rows(rows: list[dict], sort: str, direction: str) -> list[dict]:
    reverse = direction == "desc"
    if sort == "order":
        # `list_accounts` already ordered by (type, display_order, name): the drag order.
        return rows
    if sort == "balance":
        return sorted(rows, key=lambda r: abs(int(r.get("current_balance_cents") or 0)),
                      reverse=reverse)
    if sort == "change":
        return sorted(rows, key=lambda r: (r.get("change_cents") is None,
                                           abs(int(r.get("change_cents") or 0))),
                      reverse=reverse)
    return sorted(rows, key=lambda r: str(r.get("label") or "").lower(), reverse=reverse)


def group_cards(hid: int, accounts: list[dict], win: dict | None, *, sort: str = "order",
                direction: str = "asc", collapsed: dict | None = None,
                freshness: dict | None = None, series: dict | None = None) -> list[dict]:
    """One card per type, in the household's order, with its total and period change.

    `total_cents` counts only the accounts that are in net worth, so the cards add up to
    the hero. An excluded account still appears in its card (that is where you find it to
    put it back) but its balance is reported separately as `excluded_cents`.
    """
    collapsed = collapsed or {}
    freshness = freshness or portfolio.account_freshness(hid)
    if series is None:
        series = account_series(hid, [int(a["id"]) for a in accounts])
    base = base_balances(hid, win["from"]["as_of_date"]) if win else {}
    buckets: dict[str, list[dict]] = {}
    for account in accounts:
        row = dict(account)
        aid = int(row["id"])
        row["spark"] = [v for v in (series.get(aid) or [])]
        row["sync"] = sync_state(row, freshness.get(aid))
        row["utilization"] = utilization(row)
        row["group"] = group_for(row.get("type"))
        base_cents = base.get(aid)
        row["base_cents"] = base_cents
        counted = bool(row.get("include_in_net_worth"))
        if base_cents is None:
            row["change_cents"] = None
            row["change_pct"] = None
        else:
            delta = int(row.get("current_balance_cents") or 0) - int(base_cents)
            if row.get("is_liability"):
                # A liability's balance is what is owed: owing more is a fall in net worth.
                delta = -delta
            row["change_cents"] = delta if counted else None
            row["change_pct"] = (round(delta / abs(base_cents) * 100, 1)
                                 if base_cents else None)
        buckets.setdefault(row["group"], []).append(row)

    cards = []
    for key, label, kind in GROUP_ORDER:
        rows = buckets.get(key) or []
        if not rows:
            continue
        counted = [r for r in rows if r.get("include_in_net_worth")]
        total = sum(int(r.get("current_balance_cents") or 0) for r in counted)
        excluded = sum(int(r.get("current_balance_cents") or 0)
                       for r in rows if not r.get("include_in_net_worth"))
        known = [r["change_cents"] for r in counted if r.get("change_cents") is not None]
        change = sum(known) if known else None
        base_total = sum(int(r.get("base_cents") or 0) for r in counted
                         if r.get("base_cents") is not None)
        cards.append({
            "key": key, "label": label, "kind": kind,
            "accounts": _sort_rows(rows, sort, direction),
            "count": len(rows), "counted": len(counted),
            "total_cents": total, "excluded_cents": excluded,
            "change_cents": change,
            "change_pct": (round(change / abs(base_total) * 100, 1)
                           if change is not None and base_total else None),
            "partial_change": len(known) < len(counted),
            "collapsed": bool(collapsed.get(key)),
            "has_hidden": any(r.get("hidden") for r in rows),
            "has_attention": any(r["sync"]["chips"] and any(
                c["cls"] == "chip-pending" for c in r["sync"]["chips"]) for r in rows),
        })
    return cards


# ---------------------------------------------------------------- hero
def hero(win: dict | None, totals: dict, chart: str = "net", perf: dict | None = None) -> dict:
    """The hero chart's series for the chosen toggle."""
    chart = chart if chart in {key for key, _ in CHART_KEYS} else "net"
    rows = (win or {}).get("rows") or []
    labels = [r["as_of_date"] for r in rows]
    keys = {
        "net": ("net", "Net worth", "net_cents"),
        "assets": ("assets", "Assets", "assets_cents"),
        "liabilities": ("liabilities", "Liabilities", "liabilities_cents"),
    }
    series = []
    if chart in keys:
        key, name, column = keys[chart]
        values = [int(r[column]) for r in rows]
        series = [{"key": key, "name": name, "values": values}]
        if len(values) > 1:
            positions = networth.line_points(values, 1100, 260)
            area = f"6,254 {positions} 1094,254"
        else:
            positions, area = "", ""
        lo, hi = (min(values), max(values)) if values else (0, 0)
    else:
        values = []
        if perf and perf.get("lines"):
            line = perf["lines"][0]
            values = [round(v, 2) for v in line["values"]]
            series = [{"key": "performance", "name": "Investments", "values": values}]
        if len(values) > 1:
            positions = networth.line_points(values, 1100, 260)
            area = f"6,254 {positions} 1094,254"
        else:
            positions, area = "", ""
        lo, hi = (min(values), max(values)) if values else (0, 0)
    return {
        "key": chart, "labels": labels, "series": series, "points": positions,
        "area": area, "lo": lo, "hi": hi,
        "has_data": len(values) > 1,
        "unit": "pct" if chart == "performance" else "money",
        "start": labels[0] if labels else "", "end": labels[-1] if labels else "",
    }


# ---------------------------------------------------------------- attribution
def attribution(hid: int, win: dict | None, accounts: list[dict]) -> dict:
    """Split the period's net-worth change into the parts the books can explain.

    Anchored on the snapshot delta (so the card adds up to the hero pill), then:
      * investment/crypto balance moves  → market moves (estimated: a contribution made
        inside a brokerage is not separated from price)
      * cash, card and loan transaction sums → contributions / paydown (estimated: a
        missing feed shows up as an adjustment instead of a fake flow)
      * accounts created after the base date → new accounts
      * accounts that existed at the base date and are gone now → closed accounts
      * whatever is left → adjustments, stated as the residual it is
    """
    if not win or not win.get("from") or not win.get("to"):
        return {"available": False, "reason": "Net worth needs two snapshots before a change can be split.",
                "rows": [], "delta": 0}
    if win["from"]["as_of_date"] == win["to"]["as_of_date"]:
        return {"available": False, "reason": "Only one snapshot so far — the split appears with the next one.",
                "rows": [], "delta": 0}

    start = win["from"]["as_of_date"]
    end = win["to"]["as_of_date"]
    delta = int(win["delta"])
    base = base_balances(hid, start)
    live = {int(a["id"]): a for a in accounts}
    # "New" means the books had never seen the account before this window: its first
    # recorded balance is inside it. An account whose records merely went stale is not
    # new — it belongs in adjustments, not in a bucket that claims money arrived.
    first_seen = {int(r["account_id"]): r["first_on"] for r in db.query_all(
        """SELECT b.account_id, MIN(b.as_of_date) AS first_on FROM account_balances b
           JOIN accounts a ON a.id = b.account_id WHERE a.household_id = ?
           GROUP BY b.account_id""", (hid,))}

    market = 0
    new_cents = 0
    closed = 0
    cash_accounts: list[int] = []
    for account_id, account in live.items():
        counted = bool(account.get("include_in_net_worth"))
        current = int(account.get("current_balance_cents") or 0)
        if account_id not in base:
            # No balance at the base date: either the books first saw it inside this
            # window (new), or its record is stale/sparse (not derivable → adjustments).
            if counted and (first_seen.get(account_id) or "") > start:
                new_cents += current
            continue
        if not counted:
            # Excluded now: its base balance has left the totals. The residual absorbs the
            # rest, so this is only classified when the account is plainly gone.
            continue
        move = current - int(base[account_id] or 0)
        if group_for(account.get("type")) in ("investments", "retirement", "crypto"):
            market += move
        elif account.get("type") in CASH_TYPES:
            cash_accounts.append(account_id)
        # property / other assets: a manual valuation, left to the residual below.
    gone = {r["id"] for r in db.query_all(
        "SELECT id FROM accounts WHERE household_id = ?", (hid,))}
    for account_id, base_cents in base.items():
        if account_id in live or account_id in gone:
            # Archived (still a row) is an inclusion change, not a closure: it lands in
            # adjustments, where the hint names it.
            continue
        closed -= int(base_cents or 0)

    cash_flow = 0
    if cash_accounts:
        marks = ",".join("?" for _ in cash_accounts)
        row = db.query_one(
            f"""SELECT COALESCE(SUM(amount_cents), 0) AS total FROM transactions
                WHERE household_id = ? AND deleted_at IS NULL
                  AND account_id IN ({marks})
                  AND COALESCE(authorized_on, posted_on) BETWEEN ? AND ?""",
            (hid, *cash_accounts, start, end),
        )
        cash_flow = int(row["total"] or 0) if row else 0

    adjustments = delta - (market + cash_flow + new_cents + closed)
    rows = [
        {"key": "market", "label": "Market moves", "cents": market, "estimated": True,
         "hint": "Balance change on investment, retirement and bitcoin accounts. A contribution made inside one is not separated from price."},
        {"key": "cashflow", "label": "Contributions & paydown", "cents": cash_flow,
         "estimated": True,
         "hint": "The period's transactions on cash, card and loan accounts. A gap in a feed lands in adjustments, not here."},
        {"key": "new", "label": "New accounts", "cents": new_cents, "estimated": False,
         "hint": "Accounts opened after the first snapshot in this period."},
        {"key": "closed", "label": "Removed accounts", "cents": closed, "estimated": False,
         "hint": "Accounts deleted since the first snapshot. An archived account is an inclusion change and sits in adjustments."},
        {"key": "adjustments", "label": "Adjustments", "cents": adjustments,
         "estimated": True,
         "hint": "The part the recorded balances and transactions cannot explain: a manual revaluation, an account archived or excluded, or a feed that missed rows."},
    ]
    biggest = max([abs(r["cents"]) for r in rows] + [1])
    for row_ in rows:
        row_["pct"] = round(abs(row_["cents"]) / biggest * 100, 1)
        row_["share_pct"] = round(row_["cents"] / abs(delta) * 100, 1) if delta else None
    return {"available": True, "reason": "", "rows": rows, "delta": delta,
            "from": start, "to": end,
            "balanced": sum(r["cents"] for r in rows) == delta,
            "estimated_total": market + cash_flow + adjustments}


# ---------------------------------------------------------------- data health
LAG_DAYS = 10


def health(hid: int, accounts: list[dict], freshness: dict | None = None) -> dict:
    """Per-account last sync, the 'transactions behind balance' check and the connections
    that need a human. This is the card that exposed a bank importing balances only."""
    freshness = freshness or portfolio.account_freshness(hid)
    today = db.local_today()
    ten_days_ago = (today - timedelta(days=LAG_DAYS)).isoformat()
    newest = {int(r["account_id"]): r["last_on"] for r in db.query_all(
        """SELECT account_id, MAX(COALESCE(authorized_on, posted_on)) AS last_on
           FROM transactions WHERE household_id = ? AND deleted_at IS NULL
           GROUP BY account_id""", (hid,))}
    then = base_balances(hid, ten_days_ago)
    rows = []
    for account in accounts:
        aid = int(account["id"])
        feed = freshness.get(aid) or {}
        last_on = newest.get(aid)
        moved = (aid in then
                 and int(account.get("current_balance_cents") or 0) != int(then[aid] or 0))
        lag_days = None
        if last_on:
            try:
                lag_days = (today - date.fromisoformat(str(last_on)[:10])).days
            except ValueError:
                lag_days = None
        behind = bool(account.get("plaid_item_id")) and moved and (
            last_on is None or (lag_days is not None and lag_days > LAG_DAYS))
        rows.append({
            "id": aid, "label": networth.account_label(account),
            "institution": account.get("institution") or "",
            "manual": bool(account.get("plaid_item_id")) is False,
            "synced": _age_text(account.get("updated_at")),
            "age_days": feed.get("age_days"),
            "status": feed.get("status"),
            "stale": bool(feed.get("stale")),
            "last_transaction": (str(last_on)[:10] if last_on else ""),
            "lag_days": lag_days,
            "behind": behind,
            "balance_moved": moved,
        })
    # Worst first: a broken connection, then a stale one, then a silent account.
    rows.sort(key=lambda r: (r["status"] in (None, "good"), not r["behind"], -(r["age_days"] or 0)))

    connections = []
    for item in db.query_all(
            """SELECT plaid_item_id, institution_name, status, error_code, last_sync_at,
                      last_sync_summary
               FROM plaid_items WHERE household_id = ? ORDER BY created_at""", (hid,)):
        feeds = [networth.account_label(a) for a in accounts
                 if a.get("plaid_item_id") == item["plaid_item_id"]]
        connections.append({
            "institution": item["institution_name"] or "Institution",
            "status": item["status"], "error_code": item["error_code"],
            "last_sync": _age_text(item["last_sync_at"]),
            "summary": item["last_sync_summary"] or "",
            "accounts": feeds, "account_count": len(feeds),
            "needs_attention": item["status"] != "good",
        })
    attention = [c for c in connections if c["needs_attention"]]
    return {
        "rows": rows,
        "connections": connections,
        "attention": attention,
        "needs_attention": len(attention),
        "behind": [r for r in rows if r["behind"]],
        "manual_count": sum(1 for a in accounts if not a.get("plaid_item_id")),
        "account_count": len(accounts),
        "lag_days": LAG_DAYS,
    }


# ---------------------------------------------------------------- summary + CSV
def summary(accounts: list[dict], cards: list[dict] | None = None) -> dict:
    cards = cards or []
    counted = [a for a in accounts if a.get("include_in_net_worth")]
    totals = networth.totals(accounts)
    asset_cards = [c for c in cards if c["kind"] == "asset" and c["total_cents"]]
    liability_cards = [c for c in cards if c["kind"] == "liability" and c["total_cents"]]
    asset_total = sum(c["total_cents"] for c in asset_cards) or 1
    liability_total = sum(c["total_cents"] for c in liability_cards) or 1
    for card in asset_cards:
        card["share_pct"] = round(card["total_cents"] / asset_total * 100, 1)
    for card in liability_cards:
        card["share_pct"] = round(card["total_cents"] / liability_total * 100, 1)
    return {
        "totals": totals, "assets": asset_cards, "liabilities": liability_cards,
        "count": len(counted), "excluded_count": len(accounts) - len(counted),
        "asset_total": totals["assets"], "liability_total": totals["liabilities"],
    }


def csv_rows(hid: int, accounts: list[dict], freshness: dict | None = None) -> list[list[str]]:
    """The balances CSV: one row per account, the same label every screen prints."""
    freshness = freshness or portfolio.account_freshness(hid)
    members = networth.household_members(hid)
    out = [["Institution", "Account", "Original name", "Type", "Owner", "Mask",
            "Balance", "In net worth", "Hidden", "Last sync"]]
    for account in accounts:
        feed = freshness.get(int(account["id"])) or {}
        balance = money.format_money(int(account.get("current_balance_cents") or 0)).replace("−", "-")
        out.append([
            str(account.get("institution") or ""),
            networth.account_label(account),
            str(account.get("name") or ""),
            networth.TYPE_LABELS.get(account.get("type"), str(account.get("type") or "")),
            networth.owner_label(account.get("owner_person"), members),
            str(account.get("mask") or ""),
            balance,
            "yes" if account.get("include_in_net_worth") else "no",
            "yes" if account.get("hidden") else "no",
            str(feed.get("as_of") or account.get("updated_at") or "")[:10],
        ])
    return out
