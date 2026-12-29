"""Portfolio: holdings, allocation, returns (XIRR) and option positions."""
from __future__ import annotations

from datetime import date
import math

from . import db, networth, quotes

INVESTMENT_TYPES = {"brokerage", "retirement", "hsa", "crypto"}
KINDS = [
    ("stock", "Stock"),
    ("etf", "ETF"),
    ("fund", "Mutual fund"),
    ("bond", "Bond"),
    ("crypto", "Crypto"),
    ("cash", "Cash"),
    ("other", "Other"),
]
KIND_LABELS = dict(KINDS)
# Account-value rows borrow their account's type; these never belong in the add-holding picker.
KIND_LABELS.update({"bitcoin": "Bitcoin", "other_asset": "Other asset"})
OPTION_TYPES = [("put", "Put"), ("call", "Call")]


# ---------------------------------------------------------------- securities
def ensure_security(household_id: int, symbol: str, name: str | None = None, kind: str = "stock") -> int:
    symbol = (symbol or "").strip().upper()[:20]
    if not symbol:
        raise ValueError("Symbol is required.")
    row = db.query_one("SELECT id FROM securities WHERE household_id = ? AND symbol = ?",
                       (household_id, symbol))
    if row:
        if name or kind:
            db.execute("UPDATE securities SET name = COALESCE(?, name), kind = COALESCE(?, kind) WHERE id = ?",
                       (name, kind, row["id"]))
        return row["id"]
    return db.execute(
        "INSERT INTO securities(household_id, symbol, name, kind, created_at) VALUES (?,?,?,?,?)",
        (household_id, symbol, (name or symbol).strip()[:80], kind, db.utcnow()),
    )


def holdings(household_id: int) -> list[dict]:
    rows = db.query_all(
        """SELECT h.*, s.symbol, s.name AS security_name, s.kind, s.sector,
                  a.name AS account_name, a.type AS account_type, a.plaid_item_id
           FROM holdings h
           JOIN securities s ON s.id = h.security_id
           JOIN accounts a ON a.id = h.account_id
           WHERE h.household_id = ? AND a.archived_at IS NULL
           ORDER BY s.symbol""",
        (household_id,),
    )
    out = []
    for row in rows:
        item = dict(row)
        qty = float(item["quantity"] or 0)
        item["value_cents"] = int(round(qty * item["price_cents"]))
        item["gain_cents"] = item["value_cents"] - item["cost_basis_cents"]
        # A short position carries a negative cost basis (premium received). Dividing
        # by the signed number would print a winner as a loser, so the denominator is
        # the magnitude; the dollar gain keeps its sign.
        basis = abs(int(item["cost_basis_cents"] or 0))
        item["gain_pct"] = (item["gain_cents"] / basis * 100) if basis else None
        item["is_short"] = qty < 0
        item["kind_label"] = KIND_LABELS.get(item["kind"], item["kind"].title())
        # A position typed into a connected account is there to watch, not to revalue
        # the account: the broker's balance already covers that money.
        item["informational"] = bool(item["plaid_item_id"]) and item["source"] != "plaid"
        # A price is only as good as its date. When the quote chain stops answering,
        # the row must say how old its price is instead of quietly looking current.
        item["price_age_days"] = None
        if item.get("priced_on"):
            try:
                item["price_age_days"] = (db.local_today() - date.fromisoformat(str(item["priced_on"])[:10])).days
            except (ValueError, TypeError):
                item["price_age_days"] = None
        item["price_stale"] = bool(
            item["price_age_days"] is not None and item["price_age_days"] > quotes.STALE_PRICE_DAYS
        )
        out.append(item)
    return out


def group_by_account(rows: list[dict]) -> list[dict]:
    """Sections for the holdings table: one per account, alphabetically.

    Keyed on the account id: two accounts that happen to share a display name are
    still two balances, two subtotals and two freshness chips.
    """
    groups: dict[int, dict] = {}
    for row in rows:
        key = row.get("account_id")
        group = groups.setdefault(
            key,
            {"name": row["account_name"], "rows": [], "value_cents": 0, "gain_cents": 0,
             "account_id": row.get("account_id"), "live_cents": 0, "reported_cents": 0,
             "newest_price": None},
        )
        group["rows"].append(row)
        if not row.get("informational"):
            group["value_cents"] += row["value_cents"]
            group["gain_cents"] += row["gain_cents"]
        if row.get("informational"):
            group["live_cents"] += row["value_cents"]
        if row.get("is_account_value"):
            group["reported_cents"] += row["value_cents"]
        if row.get("priced_on") and (group["newest_price"] is None or row["priced_on"] > group["newest_price"]):
            group["newest_price"] = row["priced_on"]
    for group in groups.values():
        # A balance row carries cost equal to value, so it must not claim a $0.00 gain.
        group["has_gain"] = any(
            not r.get("is_account_value") and not r.get("informational") for r in group["rows"]
        )
        # Hand-kept positions on top of a synced balance: their sum vs the balance is the
        # drift between what the market says and what the institution last reported.
        group["drift_cents"] = None
        if group["reported_cents"] and group["live_cents"]:
            group["drift_cents"] = group["live_cents"] - group["reported_cents"]
            group["drift_pct"] = group["drift_cents"] / group["reported_cents"] * 100
    return [groups[key] for key in sorted(groups, key=lambda k: (str(groups[k]["name"]).lower(), k))]


STALE_DAYS = 4


def account_freshness(household_id: int, today: date | None = None) -> dict[int, dict]:
    """How old each account's balance is, and whether its feed is still reporting.

    Balances are stamped by the hourly Plaid poll, so a stale timestamp on a linked
    account means the Item stopped talking — that is the signal worth showing on the
    portfolio, not just the position prices inside it. A hand-kept balance goes stale
    on the same clock: it is the account nobody will notice drifting.
    """
    today = today or db.local_today()
    items = {r["plaid_item_id"]: dict(r) for r in db.query_all(
        "SELECT plaid_item_id, institution_name, status FROM plaid_items WHERE household_id = ?",
        (household_id,))}
    out: dict[int, dict] = {}
    for account in db.query_all(
        """SELECT id, updated_at, plaid_item_id FROM accounts
           WHERE household_id = ? AND archived_at IS NULL""",
        (household_id,),
    ):
        # updated_at is UTC; the chip is about the household's calendar day.
        day = db.local_date_of(account["updated_at"])
        as_of = day.isoformat() if day else ""
        age_days = (today - day).days if day else None
        as_of_md = f"{as_of[5:7]}/{as_of[8:10]}" if len(as_of) == 10 else as_of
        item = items.get(account["plaid_item_id"]) if account["plaid_item_id"] else None
        if item is None:
            out[account["id"]] = {"as_of": as_of, "as_of_md": as_of_md, "age_days": age_days,
                                  "source": "manual", "status": None, "manual": True,
                                  "stale": age_days is not None and age_days > STALE_DAYS}
            continue
        # Four days, not one: Friday's balance is still the last word on a Monday.
        stale = item["status"] != "good" or (age_days is not None and age_days > STALE_DAYS)
        out[account["id"]] = {"as_of": as_of, "as_of_md": as_of_md, "age_days": age_days,
                              "source": item["institution_name"] or "institution",
                              "status": item["status"], "manual": False, "stale": stale}
    return out


def account_value_rows(household_id: int, rows: list[dict]) -> list[dict]:
    """Accounts marked "add to portfolio" that still need a balance row.

    A linked brokerage reports positions itself, so its balance must not be added
    on top of them. A connected account with only *manual* positions is different:
    those are extras the broker feed does not include, so the broker balance stays
    and the manual rows sit on top of it. A manual account's balance is derived from
    its holdings, so it never needs a separate row.
    """
    synced = {r["account_id"] for r in rows if r.get("source") == "plaid"}
    held = {r["account_id"] for r in rows}
    out = []
    for account in db.query_all(
        """SELECT id, name, type, units_sats, current_balance_cents, plaid_item_id FROM accounts
           WHERE household_id = ? AND archived_at IS NULL AND include_in_portfolio = 1
           ORDER BY name COLLATE NOCASE""",
        (household_id,),
    ):
        if account["id"] in synced:
            continue
        if account["id"] in held and not account["plaid_item_id"]:
            continue
        if not account["current_balance_cents"]:
            continue
        value = int(account["current_balance_cents"])
        # The account's type is the better label: three crypto accounts should read as
        # Bitcoin, not three anonymous "Account" rows.
        if account["type"] == "crypto":
            kind, kind_label = "bitcoin", "Bitcoin"
        elif account["type"] == "other_asset":
            kind, kind_label = "other_asset", "Other asset"
        else:
            kind, kind_label = "other", "Account"
        out.append({
            "id": None,
            "account_id": account["id"],
            "account_name": account["name"],
            "account_type": account["type"],
            "units_sats": account["units_sats"],
            "symbol": "—",
            "security_name": account["name"],
            "kind": kind,
            "kind_label": kind_label,
            "quantity": None,
            "price_cents": None,
            "value_cents": value,
            "cost_basis_cents": value,
            "gain_cents": 0,
            "gain_pct": None,
            "source": "account",
            "is_account_value": True,
        })
    return out


def get_holding(household_id: int, holding_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM holdings WHERE household_id = ? AND id = ?", (household_id, holding_id))
    return dict(row) if row else None


def add_holding(household_id: int, account_id: int, symbol: str, quantity: float,
                cost_basis_cents: int, price_cents: int, name: str | None = None,
                kind: str = "stock") -> int:
    account = db.query_one("SELECT * FROM accounts WHERE household_id = ? AND id = ?", (household_id, account_id))
    if account is None:
        raise ValueError("Pick an account.")
    if not math.isfinite(float(quantity)):
        raise ValueError("That quantity is not a number.")
    security_id = ensure_security(household_id, symbol, name, kind)
    existing = db.query_one("SELECT id FROM holdings WHERE account_id = ? AND security_id = ?",
                            (account_id, security_id))
    now = db.utcnow()
    if existing:
        # Another purchase of the same security adds to the position.
        db.execute(
            """UPDATE holdings SET quantity = quantity + ?, cost_basis_cents = cost_basis_cents + ?,
                   price_cents = ?, priced_on = ?, updated_at = ? WHERE id = ?""",
            (float(quantity), int(cost_basis_cents), int(price_cents), db.local_today().isoformat(), now, existing["id"]),
        )
        holding_id = existing["id"]
    else:
        holding_id = db.execute(
            """INSERT INTO holdings(household_id, account_id, security_id, quantity, cost_basis_cents,
                   price_cents, priced_on, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (household_id, account_id, security_id, float(quantity), int(cost_basis_cents),
             int(price_cents), db.local_today().isoformat(), now, now),
        )
    sync_account_balance(household_id, account_id)
    return holding_id


def update_holding(household_id: int, holding_id: int, quantity: float | None = None,
                   price_cents: int | None = None, cost_basis_cents: int | None = None) -> None:
    row = get_holding(household_id, holding_id)
    if row is None:
        return
    sets, args = [], []
    if quantity is not None:
        if not math.isfinite(float(quantity)):
            raise ValueError("That quantity is not a number.")
        sets.append("quantity = ?")
        args.append(float(quantity))
    if price_cents is not None:
        sets.append("price_cents = ?")
        args.append(int(price_cents))
        sets.append("priced_on = ?")
        args.append(db.local_today().isoformat())
    if cost_basis_cents is not None:
        sets.append("cost_basis_cents = ?")
        args.append(int(cost_basis_cents))
    if not sets:
        return
    sets.append("updated_at = ?")
    args.append(db.utcnow())
    args.append(holding_id)
    db.execute(f"UPDATE holdings SET {', '.join(sets)} WHERE id = ?", tuple(args))
    sync_account_balance(household_id, row["account_id"])


def delete_holding(household_id: int, holding_id: int) -> None:
    row = get_holding(household_id, holding_id)
    if row is None:
        return
    db.execute("DELETE FROM holdings WHERE id = ?", (holding_id,))
    sync_account_balance(household_id, row["account_id"])


def sync_account_balance(household_id: int, account_id: int) -> None:
    """An account that holds securities takes its balance from them.

    A connected account is the exception: the institution reports cash and
    positions together, so a partial list of holdings must never overwrite that
    balance.

    Deleting the last position zeroes a hand-kept account. Leaving the old figure
    behind left money in net worth that no holding explains.
    """
    account = db.query_one(
        "SELECT plaid_item_id FROM accounts WHERE id = ? AND household_id = ?",
        (account_id, household_id),
    )
    if account is None or account["plaid_item_id"]:
        return
    total = db.query_one(
        """SELECT COALESCE(SUM(ROUND(quantity * price_cents)), 0) AS total
           FROM holdings WHERE household_id = ? AND account_id = ?""",
        (household_id, account_id),
    )["total"]
    db.execute("UPDATE accounts SET current_balance_cents = ?, updated_at = ? WHERE id = ?",
               (int(total), db.utcnow(), account_id))
    networth.recalc(household_id)


# ---------------------------------------------------------------- totals + allocation
def totals(rows: list[dict]) -> dict:
    counted = [r for r in rows if not r.get("informational")]
    value = sum(r["value_cents"] for r in counted)
    cost = sum(r["cost_basis_cents"] for r in counted)
    gain = value - cost
    # A balance-only account (no positions) is a long holding too: leaving it out made the
    # "Long X, short Y" hint add up to less than the net cost basis printed above it.
    long_cost = sum(r["cost_basis_cents"] for r in counted if (r.get("quantity") or 0) >= 0)
    short_cost = sum(r["cost_basis_cents"] for r in counted if (r.get("quantity") or 0) < 0)
    return {
        "value_cents": value,
        "cost_cents": cost,
        # A short position's basis is negative premium, so this card is a net figure.
        "long_cost_cents": long_cost,
        "short_cost_cents": short_cost,
        "has_shorts": bool(short_cost),
        "gain_cents": gain,
        "gain_pct": (gain / abs(cost) * 100) if cost else None,
    }


def allocation(rows: list[dict], key: str = "kind") -> list[dict]:
    counted = [r for r in rows if not r.get("informational")]
    total = sum(r["value_cents"] for r in counted) or 1
    buckets: dict[str, int] = {}
    for r in counted:
        label = KIND_LABELS.get(r[key], r[key]) if key == "kind" else str(r[key])
        buckets[label] = buckets.get(label, 0) + r["value_cents"]
    out = [{"label": k, "value_cents": v, "pct": v / total * 100} for k, v in buckets.items()]
    out.sort(key=lambda b: -b["value_cents"])
    return out


def investment_accounts(household_id: int) -> list[dict]:
    return [a for a in networth.list_accounts(household_id) if a["type"] in INVESTMENT_TYPES]


# ---------------------------------------------------------------- flows + XIRR
def add_flow(household_id: int, occurred_on: str, amount_cents: int,
             account_id: int | None = None, note: str | None = None) -> int:
    try:
        day = date.fromisoformat(occurred_on)
    except ValueError as exc:
        raise ValueError("Pick a real date.") from exc
    if day > db.local_today():
        raise ValueError("A contribution cannot be dated in the future.")
    if not int(amount_cents):
        raise ValueError("Enter an amount.")
    return db.execute(
        """INSERT INTO investment_flows(household_id, account_id, occurred_on, amount_cents, note, created_at)
           VALUES (?,?,?,?,?,?)""",
        (household_id, account_id, day.isoformat(), int(amount_cents), note, db.utcnow()),
    )


def list_flows(household_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        "SELECT * FROM investment_flows WHERE household_id = ? ORDER BY occurred_on DESC", (household_id,))]


def delete_flow(household_id: int, flow_id: int) -> None:
    db.execute("DELETE FROM investment_flows WHERE household_id = ? AND id = ?", (household_id, flow_id))


def xirr(flows: list[tuple[date, int]]) -> float | None:
    """Money-weighted annual return. Negative = contributed, positive = returned."""
    if len(flows) < 2:
        return None
    if not (any(f[1] < 0 for f in flows) and any(f[1] > 0 for f in flows)):
        return None
    base = min(f[0] for f in flows)

    def npv(rate: float) -> float:
        total = 0.0
        for day, amount in flows:
            years = (day - base).days / 365.0
            total += amount / ((1.0 + rate) ** years)
        return total

    lo, hi = -0.9999, 100.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo == 0:
        return lo
    if f_hi == 0:
        return hi
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 0.000001:
            return mid
        if f_lo * f_mid < 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    # Two hundred bisections on a bracketed root converge long before this; if it did
    # not, the answer would be a guess and a return is the last number to guess at.
    return (lo + hi) / 2 if abs(npv((lo + hi) / 2)) < 0.01 else None


def performance(household_id: int, rows: list[dict], today: date | None = None) -> dict:
    """XIRR over the portfolio the rest of the app shows.

    Same counted rows as `totals()`: a hand-typed position inside a connected
    account is there to watch, and it is not part of the money the return is about.
    A flow dated today (or later) is excluded — the terminal value is dated today, so
    a same-day contribution would read as a total loss.
    """
    today = today or db.local_today()
    counted = [r for r in rows if not r.get("informational")]
    value = sum(r["value_cents"] for r in counted)
    cost = sum(r["cost_basis_cents"] for r in counted)
    flows = list_flows(household_id)
    contributed = sum(f["amount_cents"] for f in flows)
    series: list[tuple[date, int]] = []
    used = 0
    for f in flows:
        try:
            day = date.fromisoformat(f["occurred_on"])
        except ValueError:
            continue
        if day >= today:
            continue
        # Contributing money is a negative cash flow; withdrawing is positive.
        series.append((day, -int(f["amount_cents"])))
        used += 1
    if series and value:
        series.append((today, value))
    return {
        "value_cents": value,
        "contributed_cents": contributed,
        "flows": len(flows),
        "flows_used": used,
        "xirr": xirr(series),
        "has_flows": bool(flows),
        "cost_cents": cost,
        # If contributions are far below cost, the flow history is incomplete and XIRR lies.
        "flows_cover_cost": bool(flows) and contributed >= abs(cost) * 0.9,
    }


# ---------------------------------------------------------------- options
def options(household_id: int, status: str | None = None) -> list[dict]:
    sql = "SELECT * FROM option_positions WHERE household_id = ?"
    args: list = [household_id]
    if status:
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY status, expiry_on"
    today = db.local_today()
    out = []
    for row in db.query_all(sql, tuple(args)):
        item = dict(row)
        contracts = int(item["contracts"] or 0)
        premium = int(item["premium_cents"] or 0)
        item["premium_total_cents"] = premium * contracts * 100
        item["premium_per_share_cents"] = premium
        # The only position this schema can describe: premium received, i.e. sold.
        # A sold call is covered by the shares, a sold put is secured by cash — so
        # only the put has collateral to show.
        item["position"] = "short"
        item["position_label"] = "Sold (short)"
        item["dte"] = (date.fromisoformat(item["expiry_on"]) - today).days
        if item["option_type"] == "put":
            item["breakeven_cents"] = item["strike_cents"] - premium
            item["collateral_cents"] = item["strike_cents"] * contracts * 100
            item["covered_by"] = "cash"
        else:
            item["breakeven_cents"] = item["strike_cents"] + premium
            item["collateral_cents"] = 0
            item["covered_by"] = "shares"
        out.append(item)
    return out


def option_summary(rows: list[dict]) -> dict:
    """Open sold options: premium collected, the obligation at cost, and collateral.

    An open short option is a liability. With no option price feed there is no mark,
    so the position is *not* carried in net worth; `obligation_cents` is what buying
    it back at the sale price would cost, which is the honest bound the page states.
    """
    open_rows = [r for r in rows if r["status"] == "open"]
    return {
        "open_count": len(open_rows),
        "premium_cents": sum(r["premium_total_cents"] for r in open_rows),
        "collateral_cents": sum(r["collateral_cents"] for r in open_rows),
        "obligation_cents": sum(r["premium_total_cents"] for r in open_rows),
        "in_net_worth": False,
        "nearest_dte": min((r["dte"] for r in open_rows), default=None),
    }


def add_option(household_id: int, underlying: str, option_type: str, strike_cents: int,
               expiry_on: str, contracts: int, premium_cents: int, opened_on: str,
               account_id: int | None = None, notes: str | None = None) -> int:
    if option_type not in ("call", "put"):
        raise ValueError("Pick call or put.")
    if contracts <= 0:
        raise ValueError("Contracts must be at least 1.")
    try:
        date.fromisoformat(expiry_on)
        date.fromisoformat(opened_on)
    except ValueError as exc:
        raise ValueError("Pick valid dates.") from exc
    now = db.utcnow()
    return db.execute(
        """INSERT INTO option_positions(household_id, account_id, underlying, option_type, strike_cents,
               expiry_on, contracts, premium_cents, opened_on, status, notes, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,'open',?,?,?)""",
        (household_id, account_id, underlying.strip().upper()[:10], option_type, int(strike_cents),
         expiry_on, int(contracts), int(premium_cents), opened_on, notes, now, now),
    )


def close_option(household_id: int, option_id: int, close_price_cents: int = 0,
                 status: str = "closed") -> None:
    db.execute(
        """UPDATE option_positions SET status = ?, closed_on = ?, close_price_cents = ?, updated_at = ?
           WHERE household_id = ? AND id = ?""",
        (status, db.local_today().isoformat(), int(close_price_cents), db.utcnow(), household_id, option_id),
    )
