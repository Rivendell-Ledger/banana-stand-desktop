"""The Investments page's view-model: holdings groupings, the backtested benchmark
comparison and the allocation views.

Everything here is a rendering of numbers that already exist:

* the portfolio's own line is `performance.curve()` — the same backtest the Performance tab
  prints, anchored to the same total the Accounts page and Home show;
* benchmarks are the closes in `market_bars`, indexed to 100 at the window's first session;
* a holding's 3-month move and the header's day change are read from those same cached
  closes and left blank when a symbol has no history. Nothing is estimated to fill a gap.
"""
from __future__ import annotations

import bisect
import sys
import threading
from datetime import date, timedelta

from . import db, market, money, networth, performance, portfolio

# period key, label — the card's selector
PERIODS: tuple[tuple[str, str], ...] = (
    ("1m", "1M"), ("3m", "3M"), ("6m", "6M"), ("ytd", "YTD"), ("1y", "1Y"),
)
PERIOD_LABELS = dict(PERIODS)

# The chips. `symbol` is the series; `key` is what the URL carries.
BENCH_CHIPS: tuple[dict, ...] = (
    {"key": "portfolio", "symbol": None, "label": "Your portfolio", "detail": "today's holdings, priced backwards"},
    {"key": "spy", "symbol": "SPY", "label": "S&P 500", "detail": "SPY"},
    {"key": "stocks", "symbol": "^IXIC", "label": "US stocks", "detail": "Nasdaq Composite"},
    {"key": "bonds", "symbol": "BND", "label": "US bonds", "detail": "BND"},
)
BENCH_KEYS = [chip["key"] for chip in BENCH_CHIPS]
DEFAULT_BENCH = ("portfolio", "spy")

GROUPS = (("class", "By asset class"), ("account", "By account"), ("owner", "By owner"))
SORTS = (("symbol", "Security"), ("price", "Price"), ("quantity", "Quantity"),
         ("value", "Value"), ("weight", "Weight"), ("change", "Past 3 months"))


def period_key(value: str | None) -> str:
    value = (value or "").strip().lower()
    return value if value in PERIOD_LABELS else "3m"


def bench_keys(value: str | None) -> list[str]:
    if value is None:
        return list(DEFAULT_BENCH)
    picked = [part.strip().lower() for part in str(value).split(",") if part.strip()]
    return [key for key in BENCH_KEYS if key in picked]


# ---------------------------------------------------------------- history helpers
def _index_series(bars: dict[str, int], dates: list[str]) -> tuple[list[float], bool]:
    """Index one symbol to 100 at the first date it has a close for."""
    if not bars or not dates:
        return [], False
    ordered = sorted(bars)
    base = None
    for day in dates:
        i = bisect.bisect_right(ordered, day) - 1
        if i >= 0:
            base = bars[ordered[i]]
            break
    if not base:
        return [], False
    out: list[float] = []
    for day in dates:
        i = bisect.bisect_right(ordered, day) - 1
        out.append(bars[ordered[i]] / base * 100 if i >= 0 else 100.0)
    return out, True


def _pct_change(bars: dict[str, int], days: int, today: date) -> float | None:
    """Percent move over `days`, from the cached closes. None when there is no pair."""
    if not bars:
        return None
    ordered = sorted(bars)
    end = today.isoformat()
    cutoff = (today - timedelta(days=days)).isoformat()
    i_end = bisect.bisect_right(ordered, end) - 1
    i_start = bisect.bisect_right(ordered, cutoff) - 1
    if i_end < 0 or i_start < 0 or i_start >= i_end:
        return None
    start, finish = bars[ordered[i_start]], bars[ordered[i_end]]
    if not start:
        return None
    return (finish - start) / start * 100


def _day_move(bars: dict[str, int]) -> dict | None:
    """The last session's move, and the date it happened."""
    if not bars or len(bars) < 2:
        return None
    ordered = sorted(bars)
    prev, last = bars[ordered[-2]], bars[ordered[-1]]
    if not prev:
        return None
    return {"pct": round((last - prev) / prev * 100, 2), "as_of": ordered[-1]}


# ---------------------------------------------------------------- comparison card
def warm(hid: int, rows: list[dict]) -> None:
    """Refresh the price cache in the background; never make a page wait for it.

    The quotes job and the hourly market poll fill `market_bars`, but a household that
    never opens the Performance tab would see "no data" for ever. One daemon thread per
    page load is cheap because `market.ensure` skips every fresh symbol — a warm cache
    means no request at all.
    """
    symbols = sorted({(r.get("symbol") or "").upper() for r in rows
                      if r.get("symbol") and not str(r.get("symbol")).startswith("CUR:")
                      and not r.get("is_account_value")})
    wanted = [s for s in symbols if s] + [chip["symbol"] for chip in BENCH_CHIPS if chip["symbol"]]
    if not wanted:
        return
    if "pytest" in sys.modules:
        # A test suite must never touch a price source, and its assertions never depend on
        # a background fetch having landed.
        return

    def _work():
        try:
            market.ensure(wanted)
        except Exception:  # a price source hiccup is not a page error
            pass

    threading.Thread(target=_work, name="investing-warm", daemon=True).start()


def comparison(hid: int, period: str = "3m", chosen: list[str] | None = None,
               fetch: bool = False, rows_for_day: list[dict] | None = None) -> dict:
    """The 'Backtested performance' card: the portfolio against the benchmark chips.

    The portfolio line comes from `performance.curve` (the Performance tab's own backtest,
    anchored to the portfolio total). The benchmarks are indexed independently from
    `market_bars`, so a missing series is reported as "no data" instead of being drawn.
    """
    period = period_key(period)
    chosen = list(chosen) if chosen is not None else list(DEFAULT_BENCH)
    days = performance.days_for(period)
    symbols = [chip["symbol"] for chip in BENCH_CHIPS if chip["symbol"]]
    if fetch:
        try:
            market.ensure(symbols)
        except Exception:  # a price source hiccup must not break the page
            pass
    cached = market.cached_bars(symbols) if symbols else {}
    curve = performance.curve(hid, days=days, fetch=fetch)
    today = db.local_today()

    # The portfolio's own chip reports the same day move as the header pill: the priced
    # slice's last-session change, not a number invented for the card.
    day = day_change(rows_for_day) if rows_for_day is not None else {"pct": None}
    portfolio_day_pct = day.get("pct")
    chips = []
    for chip in BENCH_CHIPS:
        bars = cached.get(chip["symbol"] or "", {})
        move = _day_move(bars)
        chips.append({
            **chip,
            "on": chip["key"] in chosen,
            "period_pct": _pct_change(bars, days, today) if chip["symbol"] else (
                _period_pct_from_curve(curve)),
            "today_pct": move["pct"] if move else (
                None if chip["symbol"] else portfolio_day_pct),
            "today_as_of": move["as_of"] if move else "",
            "has_data": bool(bars) if chip["symbol"] else bool(curve),
            "stale": _is_stale(bars, today) if chip["symbol"] else False,
            "as_of": (sorted(bars)[-1] if bars else ""),
        })

    lines: list[dict] = []
    dates = (curve or {}).get("dates") or []
    if curve:
        base_line = curve["lines"][0]
        lines.append({"key": "portfolio", "label": "Your portfolio",
                      "values": [round(v, 2) for v in base_line["values"]]})
    for chip in BENCH_CHIPS:
        if not chip["symbol"] or chip["key"] not in chosen:
            continue
        series, ok = _index_series(cached.get(chip["symbol"] or "", {}), dates)
        if ok:
            lines.append({"key": chip["key"], "label": chip["label"], "values": series})

    card = {
        "period": period, "period_label": PERIOD_LABELS[period], "chips": chips,
        "lines": lines, "dates": dates, "available": bool(lines) and len(dates) > 1,
        "start": dates[0] if dates else "", "end": dates[-1] if dates else "",
        "as_of": (curve or {}).get("as_of", ""),
        "basis_note": (curve or {}).get("basis_note", ""),
        "value_cents": (curve or {}).get("value_cents", 0),
    }
    if not card["available"]:
        card["reason"] = ("Add a holding with price history before comparing the portfolio "
                          "to a benchmark." if not curve else
                          "No cached closes for the chosen benchmarks yet.")
        return card

    # Scale to one box for the shared scrub, exactly like the Performance tab.
    everything = [v for line in lines for v in line["values"]]
    lo, hi = min(everything), max(everything)
    pad = max(1.0, (hi - lo) * 0.06)
    lo, hi = lo - pad, hi + pad
    width, height = 1100, 260
    for line in lines:
        line["points"] = networth.line_points(line["values"], width, height, lo=lo, hi=hi)
        line["change_pct"] = round(line["values"][-1] - 100, 1)
        line["last"] = round(line["values"][-1], 1)
    card.update({
        "width": width, "height": height, "lo": round(lo, 1), "hi": round(hi, 1), "pad": 6.0,
        "ticks": [{"pct": round(i / 4 * 100, 1),
                   "label": f"{lo + (hi - lo) * i / 4:.0f}"} for i in range(5)],
        "pick": [{"key": line["key"], "label": line["label"],
                  "values": [round(v, 2) for v in line["values"]]} for line in lines],
    })
    return card


def _period_pct_from_curve(curve: dict | None) -> float | None:
    if not curve or not curve.get("lines"):
        return None
    return curve["lines"][0].get("change_pct")


def _is_stale(bars: dict[str, int], today: date, days: int = 5) -> bool:
    if not bars:
        return True
    try:
        last = date.fromisoformat(sorted(bars)[-1])
    except ValueError:
        return True
    return (today - last).days > days


# ---------------------------------------------------------------- holdings
def holdings_view(hid: int, rows: list[dict], *, group: str = "class", sort: str = "value",
                  direction: str = "desc") -> dict:
    """The holdings table: weights, the 3-month column, cost/gain and the groups."""
    total = portfolio.totals(rows)
    total_value = total["value_cents"] or 1
    symbols = sorted({(r.get("symbol") or "").upper() for r in rows
                      if r.get("symbol") and not str(r.get("symbol")).startswith("CUR:")
                      and not r.get("is_account_value")})
    cached = market.cached_bars(symbols) if symbols else {}
    today = db.local_today()
    members = networth.household_members(hid)
    ledger = networth.list_accounts(hid)
    owners = {a["id"]: networth.owner_label(a.get("owner_person"), members) for a in ledger}
    accounts = {a["id"]: a for a in ledger}

    decorated = []
    for row in rows:
        item = dict(row)
        value = int(item.get("value_cents") or 0)
        # A "tracking only" row sits in a connected account the broker already values, so
        # it has no weight: giving it one made the column add up to 115% on live data.
        item["weight_pct"] = (None if item.get("informational") or not total_value
                              else round(value / total_value * 100, 1))
        symbol = (item.get("symbol") or "").upper()
        bars = cached.get(symbol) or {}
        change = _pct_change(bars, 91, today) if bars else None
        item["change_3m_pct"] = round(change, 1) if change is not None else None
        item["price_as_of"] = sorted(bars)[-1] if bars else (item.get("priced_on") or "")
        item["day_pct"] = (_day_move(bars) or {}).get("pct") if bars else None
        item["owner_label"] = owners.get(item.get("account_id"), "Shared")
        item["account_label"] = networth.account_label(
            accounts.get(item.get("account_id"), {"name": item.get("account_name")}))
        item["sector"] = item.get("sector") or ""
        item["class_label"] = item.get("kind_label") or "Other"
        decorated.append(item)

    bucket_key = {"class": "class_label", "account": "account_label", "owner": "owner_label"}.get(group,
                                                                                                "class_label")
    buckets: dict[str, list[dict]] = {}
    for item in decorated:
        buckets.setdefault(str(item.get(bucket_key) or "Other"), []).append(item)

    def order(rows_in: list[dict]) -> list[dict]:
        reverse = direction == "desc"
        key = {
            "symbol": lambda r: str(r.get("symbol") or "").lower(),
            "price": lambda r: int(r.get("price_cents") or 0),
            "quantity": lambda r: float(r.get("quantity") or 0),
            "value": lambda r: int(r.get("value_cents") or 0),
            "weight": lambda r: float(r.get("weight_pct") or 0),
            "change": lambda r: (r.get("change_3m_pct") is None,
                                 r.get("change_3m_pct") or 0),
        }.get(sort, lambda r: int(r.get("value_cents") or 0))
        return sorted(rows_in, key=key, reverse=reverse)

    groups = []
    for name in sorted(buckets, key=lambda n: (n == "Other", n.lower())):
        items = order(buckets[name])
        groups.append({
            "name": name, "rows": items, "count": len(items),
            "value_cents": sum(int(r.get("value_cents") or 0) for r in items
                               if not r.get("informational")),
            "weight_pct": round(sum(float(r.get("weight_pct") or 0) for r in items), 1),
            "has_weight": any(r.get("weight_pct") is not None for r in items),
            "gain_cents": sum(int(r.get("gain_cents") or 0) for r in items
                              if not r.get("informational") and not r.get("is_account_value")),
        })
    return {
        "groups": groups, "totals": total, "count": len(decorated),
        "group": group, "sort": sort, "direction": direction,
        "unpriced": sum(1 for r in decorated if r.get("change_3m_pct") is None
                        and not r.get("is_account_value")),
    }


def day_change(rows: list[dict]) -> dict:
    """The header's day pill: the priced slice's last-session move, in dollars and percent.

    Only symbols with two cached closes vote, and `covered_cents` says how much of the
    portfolio that was — a pill computed from one of twenty holdings must not read as the
    whole portfolio's day.
    """
    symbols = sorted({(r.get("symbol") or "").upper() for r in rows
                      if r.get("symbol") and not str(r.get("symbol")).startswith("CUR:")
                      and not r.get("is_account_value") and not r.get("informational")})
    cached = market.cached_bars(symbols) if symbols else {}
    cents = 0
    covered = 0
    total = 0
    as_of = ""
    for row in rows:
        if row.get("informational"):
            continue
        value = int(row.get("value_cents") or 0)
        total += value
        symbol = (row.get("symbol") or "").upper()
        bars = cached.get(symbol) or {}
        move = _day_move(bars)
        if not move:
            continue
        cents += int(round(value * move["pct"] / 100))
        covered += value
        as_of = max(as_of, move["as_of"])
    pct = (cents / covered * 100) if covered else None
    return {"cents": cents, "pct": round(pct, 2) if pct is not None else None,
            "covered_cents": covered, "total_cents": total, "as_of": as_of,
            "complete": bool(total) and covered == total}


def allocation(rows: list[dict]) -> dict:
    """Two honest cuts: asset class (a holding's own kind) and sector (mostly unknown).

    Short positions are kept out of the ring. A negative slice is not drawable (a negative
    `stroke-dasharray` is invalid CSS, and Chrome paints a full ring instead), so the ring
    shows long value and the short total is stated underneath — the page's total above
    still includes it.
    """
    counted = [r for r in rows if not r.get("informational")]
    longs = [r for r in counted if int(r.get("value_cents") or 0) > 0]
    shorts_cents = sum(int(r.get("value_cents") or 0) for r in counted
                       if int(r.get("value_cents") or 0) < 0)
    total = sum(int(r.get("value_cents") or 0) for r in longs) or 1
    by_class: dict[str, int] = {}
    by_sector: dict[str, int] = {}
    for row in longs:
        value = int(row.get("value_cents") or 0)
        label = row.get("kind_label") or "Other"
        by_class[label] = by_class.get(label, 0) + value
        sector = (row.get("sector") or "").strip() or "Unclassified"
        by_sector[sector] = by_sector.get(sector, 0) + value

    def pack(buckets: dict[str, int]) -> list[dict]:
        ordered = sorted(buckets.items(), key=lambda kv: -kv[1])
        out = []
        start = 0.0
        for i, (label, value) in enumerate(ordered):
            share = value / total * 100
            out.append({
                "label": label, "value_cents": value, "pct": round(share, 1),
                "cls": (i % 8) + 1,
                # The donut's own geometry: r=15.915 makes the circumference 100, so a
                # share is its own dash length and the offset walks around the ring.
                "dash": round(share, 3), "rest": round(100 - share, 3),
                "offset": round(25 - start, 3),
            })
            start += share
        return out

    classes = pack(by_class)
    sectors = pack(by_sector)
    return {"classes": classes, "sectors": sectors, "total_cents": total,
            "long_cents": total, "shorts_cents": shorts_cents,
            "has_shorts": shorts_cents < 0,
            "classified": sum(1 for r in counted if (r.get("sector") or "").strip()),
            "unclassified": sum(1 for r in counted if not (r.get("sector") or "").strip()),
            "sector_known": any((r.get("sector") or "").strip() for r in counted)}


INVEST_TYPES = {"brokerage", "retirement", "hsa", "529", "crypto"}


def balance_note(hid: int, rows: list[dict]) -> dict | None:
    """Why the portfolio total can differ from the Accounts page's investment cards.

    Both numbers are right; they answer different questions. The portfolio is every
    account marked "add to portfolio" plus every position it holds; the cards are the
    accounts *typed* as investments. A checking account opted into the portfolio, or a
    brokerage left out of it, moves one and not the other — so the page says which.
    """
    accounts = networth.list_accounts(hid)
    counted = [a for a in accounts if a.get("include_in_net_worth")]
    cards_cents = sum(int(a.get("current_balance_cents") or 0) for a in counted
                      if a.get("type") in INVEST_TYPES)
    portfolio_cents = portfolio.totals(rows)["value_cents"]
    if cards_cents == portfolio_cents:
        return None
    outside = [a for a in counted if a.get("include_in_portfolio")
               and a.get("type") not in INVEST_TYPES]
    # An investment account with positions already contributes them (holdings ignore the
    # flag), so it is only "missing" when it has no position row to contribute at all.
    missing = [a for a in counted if a.get("type") in INVEST_TYPES
               and not a.get("include_in_portfolio")
               and not any(r.get("account_id") == a["id"] for r in rows)]
    return {
        "cards_cents": cards_cents, "portfolio_cents": portfolio_cents,
        "difference": portfolio_cents - cards_cents,
        "outside": outside, "missing": missing,
    }


def bitcoin_holdings(hid: int) -> dict:
    """The Bitcoin tab: the crypto accounts, in sats and dollars, from `units_sats`."""
    accounts = [a for a in networth.list_accounts(hid) if a.get("type") == "crypto"]
    total_sats = sum(int(a.get("units_sats") or 0) for a in accounts)
    total_cents = sum(int(a.get("current_balance_cents") or 0) for a in accounts)
    price = None
    if total_sats:
        price = int(round(total_cents / (total_sats / 100_000_000)))
    return {"accounts": accounts, "total_sats": total_sats, "total_cents": total_cents,
            "price_cents": price, "count": len(accounts)}


def csv_rows(rows: list[dict], view: dict) -> list[list[str]]:
    out = [["Security", "Name", "Asset class", "Account", "Owner", "Price", "Quantity",
            "Value", "Weight", "Past 3 months", "Cost basis", "Gain"]]
    for group in view["groups"]:
        for row in group["rows"]:
            price = row.get("price_cents")
            out.append([
                str(row.get("symbol") or ""),
                str(row.get("security_name") or ""),
                str(row.get("class_label") or ""),
                str(row.get("account_label") or ""),
                str(row.get("owner_label") or ""),
                money.format_money(int(price)).replace("−", "-") if price is not None else "",
                f"{float(row.get('quantity') or 0):.6g}" if row.get("quantity") is not None else "",
                money.format_money(int(row.get("value_cents") or 0)).replace("−", "-"),
                f"{row.get('weight_pct') or 0:.1f}%",
                f"{row.get('change_3m_pct'):+.1f}%" if row.get("change_3m_pct") is not None else "",
                money.format_money(int(row.get("cost_basis_cents") or 0)).replace("−", "-"),
                money.format_money(int(row.get("gain_cents") or 0), signed=True).replace("−", "-"),
            ])
    return out