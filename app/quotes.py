"""Ticker lookup and a current price for manually added holdings.

The form needs two facts before a holding can be saved: does this ticker exist,
and what is one unit worth today.

One vendor is not a source, it is a single point of failure: Nasdaq's public quote
API began refusing this host outright (no route, HTTP/2 INTERNAL_ERROR), which
silently froze four hand-kept ETFs at their last price and made every ticker
suggestion empty. So the lookup walks a **chain** of free, key-less providers and
keeps the first usable answer *per symbol*:

1. **Nasdaq** (`api.nasdaq.com`) — the original source, richest payload.
2. **Yahoo** (`query1.finance.yahoo.com/v8/finance/chart`) — the chart endpoint,
   not the retired v7 quote API (which answers 401) and not the crumb handshake.
3. **Stooq** (`stooq.com/q/l/`, CSV) — last resort; from some hosts it answers a
   placeholder HTML page, which is treated as "provider down", not "no ticker".

A provider that fails at the transport level is skipped for the rest of the run,
so a dead host costs one timeout per refresh instead of one per position. A 404 is
*not* a failure — it means that provider does not list the symbol.

Validation lives here too: a price must be a positive integer number of cents, and
a reprice more than 40% away from the price already stored is flagged and **not
applied** (see `refresh_manual`). A bad print is worse than a stale one.
"""
from __future__ import annotations

import logging
import re
import time

import httpx

from . import db

logger = logging.getLogger("banana.quotes")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)
TIMEOUT = 6.0
CACHE_SECONDS = 300
SEARCH_URL = "https://api.nasdaq.com/api/autocomplete/slookup/10"
QUOTE_URL = "https://api.nasdaq.com/api/quote/{symbol}/info"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_SEARCH_URL = "https://query1.finance.yahoo.com/v1/finance/search"
STOOQ_URL = "https://stooq.com/q/l/"

# Order matters: the first provider that answers wins for that symbol.
PROVIDERS = ("nasdaq", "yahoo", "stooq")

# A price older than this is called out on the holding itself.
STALE_PRICE_DAYS = 3
# A reprice further than this from the stored price is a suspect print, not a move.
MAX_MOVE_PCT = 40.0

# Nasdaq asset classes the add-holding form can describe.
ASSET_KINDS = {"STOCKS": "stock", "ETF": "etf"}
YAHOO_KINDS = {"EQUITY": "stock", "ETF": "etf", "MUTUALFUND": "fund"}
SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")

_search_cache: dict[str, tuple[float, list[dict]]] = {}
_quote_cache: dict[str, tuple[float, dict | None]] = {}


class ProviderDown(Exception):
    """This provider cannot answer from here right now (transport, not a 404)."""


class Run:
    """Per-refresh state: which providers have already failed in this pass."""

    def __init__(self) -> None:
        self.down: set[str] = set()


def _headers(accept: str = "application/json") -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": accept}


def _text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def price_cents(value) -> int | None:
    """``"$1,234.50"`` -> ``123450``; ``None`` when there is no usable number."""
    cleaned = re.sub(r"[^0-9.\-]", "", str(value or ""))
    if not cleaned or cleaned in {"-", ".", "-."}:
        return None
    try:
        cents = int(round(float(cleaned) * 100))
    except ValueError:
        return None
    return cents if cents > 0 else None


# ---------------------------------------------------------------- nasdaq
def _search_rows(payload: dict, limit: int) -> list[dict]:
    rows = []
    seen = set()
    for row in payload.get("data") or []:
        symbol = _text(row.get("symbol")).upper()
        kind = ASSET_KINDS.get(_text(row.get("asset")).upper())
        if not symbol or symbol in seen or not kind:
            continue
        seen.add(symbol)
        rows.append({"symbol": symbol, "name": _text(row.get("name")), "kind": kind})
        if len(rows) >= limit:
            break
    return rows


def _quote_row(payload: dict, symbol: str, kind: str) -> dict | None:
    data = payload.get("data") or {}
    primary = data.get("primaryData") or {}
    cents = price_cents(primary.get("lastSalePrice"))
    if not data or cents is None:
        return None
    return {
        "symbol": _text(data.get("symbol") or symbol).upper(),
        "name": _text(data.get("companyName")),
        "price_cents": cents,
        "kind": kind,
    }


def _nasdaq_search(query: str, limit: int) -> list[dict]:
    resp = httpx.get(SEARCH_URL, params={"search": query}, headers=_headers(), timeout=TIMEOUT)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return _search_rows(resp.json(), limit)


def _nasdaq_quote(symbol: str) -> dict | None:
    for asset_class, kind in (("stocks", "stock"), ("etf", "etf")):
        resp = httpx.get(
            QUOTE_URL.format(symbol=symbol),
            params={"assetclass": asset_class},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        if resp.status_code == 404:
            continue
        resp.raise_for_status()
        found = _quote_row(resp.json(), symbol, kind)
        if found:
            return found
    return None


# ---------------------------------------------------------------- yahoo
def _yahoo_quote_row(payload: dict, symbol: str) -> dict | None:
    """Chart v8: ``meta.regularMarketPrice`` plus the instrument's own label."""
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        return None
    meta = results[0].get("meta") or {}
    cents = price_cents(meta.get("regularMarketPrice"))
    if cents is None:
        return None
    kind = YAHOO_KINDS.get(_text(meta.get("instrumentType")).upper(), "stock")
    name = _text(meta.get("longName") or meta.get("shortName"))
    return {
        "symbol": _text(meta.get("symbol") or symbol).upper(),
        "name": name,
        "price_cents": cents,
        "kind": kind,
    }


def _yahoo_search_rows(payload: dict, limit: int) -> list[dict]:
    rows = []
    seen = set()
    for row in payload.get("quotes") or []:
        if row.get("isYahooFinance") is False:
            continue
        symbol = _text(row.get("symbol")).upper()
        kind = YAHOO_KINDS.get(_text(row.get("quoteType")).upper())
        # "MGK.MX" is a foreign listing of the same fund; the form buys the US line.
        if not symbol or "." in symbol or symbol in seen or not kind:
            continue
        seen.add(symbol)
        rows.append({
            "symbol": symbol,
            "name": _text(row.get("longname") or row.get("shortname")),
            "kind": kind,
        })
        if len(rows) >= limit:
            break
    return rows


def _yahoo_quote(symbol: str) -> dict | None:
    resp = httpx.get(
        YAHOO_CHART_URL.format(symbol=symbol),
        params={"interval": "1d", "range": "1d"},
        headers=_headers(),
        timeout=TIMEOUT,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return _yahoo_quote_row(resp.json(), symbol)


def _yahoo_search(query: str, limit: int) -> list[dict]:
    resp = httpx.get(
        YAHOO_SEARCH_URL,
        params={"q": query, "quotesCount": max(limit, 6), "newsCount": 0},
        headers=_headers(),
        timeout=TIMEOUT,
    )
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return _yahoo_search_rows(resp.json(), limit)


# ---------------------------------------------------------------- stooq
def _stooq_quote_row(text: str, symbol: str) -> dict | None:
    """Stooq's CSV: ``Symbol,Date,Time,Open,High,Low,Close,Volume``."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if len(lines) < 2 or not lines[0].lower().startswith("symbol"):
        # A refusal page (HTML) and an empty answer look the same here: both mean
        # this provider gave us nothing we can parse.
        return None
    header = [h.strip().lower() for h in lines[0].split(",")]
    if "close" not in header:
        return None
    cells = [c.strip() for c in lines[1].split(",")]
    row = dict(zip(header, cells))
    cents = price_cents(row.get("close"))
    if cents is None:
        return None
    return {"symbol": symbol.upper(), "name": "", "price_cents": cents, "kind": "stock"}


def _stooq_quote(symbol: str) -> dict | None:
    resp = httpx.get(
        STOOQ_URL,
        params={"s": f"{symbol.lower()}.us", "f": "sd2t2ohlcv", "e": "csv"},
        headers=_headers("text/csv"),
        timeout=TIMEOUT,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    row = _stooq_quote_row(resp.text, symbol)
    if row is None and "csv" not in (resp.headers.get("content-type") or "").lower():
        raise ProviderDown("stooq returned no CSV")
    return row


_QUOTE_PROVIDERS = {
    "nasdaq": _nasdaq_quote,
    "yahoo": _yahoo_quote,
    "stooq": _stooq_quote,
}
_SEARCH_PROVIDERS = {
    "nasdaq": _nasdaq_search,
    "yahoo": _yahoo_search,
}


def search(query: str, limit: int = 6) -> list[dict]:
    """Ticker suggestions for what the user has typed so far."""
    query = _text(query)
    if len(query) < 1:
        return []
    key = query.lower()
    cached = _search_cache.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    rows: list[dict] = []
    for provider in PROVIDERS:
        lookup = _SEARCH_PROVIDERS.get(provider)
        if lookup is None:
            continue
        try:
            rows = lookup(query, limit)
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("symbol search failed via %s for %r: %s", provider, query, exc)
            rows = []
        if rows:
            break
    if not rows:
        # Do not cache an empty answer for five minutes: a provider blip would
        # leave the form saying "no such ticker" long after it recovered.
        return []
    _search_cache[key] = (time.time(), rows)
    return rows


def quote(symbol: str, run: Run | None = None) -> dict | None:
    """The latest sale price for a ticker, or ``None`` when no provider lists it.

    ``run`` carries the providers that already failed during this refresh; it is
    optional, so a single lookup from the form behaves exactly like a batch one.
    """
    symbol = _text(symbol).upper()
    if not SYMBOL_RE.match(symbol):
        return None
    cached = _quote_cache.get(symbol)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    found = _quote_chain(symbol, run)
    _quote_cache[symbol] = (time.time(), found)
    return found


def _quote_chain(symbol: str, run: Run | None = None) -> dict | None:
    for provider in PROVIDERS:
        if run is not None and provider in run.down:
            continue
        try:
            found = _QUOTE_PROVIDERS[provider](symbol)
        except ProviderDown as exc:
            logger.info("quote provider %s is down: %s", provider, exc)
            if run is not None:
                run.down.add(provider)
            continue
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("quote lookup failed for %s via %s: %s", symbol, provider, exc)
            if run is not None:
                run.down.add(provider)
            continue
        if found and found.get("price_cents"):
            found["provider"] = provider
            return found
    return None


def suspicious(cents: int | None, last_cents: int | None) -> bool:
    """True when a new price is so far from the stored one that it must not apply.

    A vendor quoting a different share class, a split-adjusted print against an
    unadjusted one, or a mangled decimal all show up as a jump no market makes in a
    day. The stored price is kept and the row is flagged for a human instead.
    """
    if not cents or cents <= 0:
        return True
    if not last_cents or last_cents <= 0:
        return False
    return abs(cents - last_cents) > abs(last_cents) * (MAX_MOVE_PCT / 100.0)


def refresh_manual(household_id: int) -> dict:
    """Re-price every hand-entered holding from the live quote chain.

    A manual row only moves when someone types a price into it, so a brokerage whose
    Plaid Item stops reporting leaves its positions frozen at whatever day they were
    keyed in. Repricing them from the vendor quote feed keeps the row honest and, as a
    side effect, shows how far the institution's balance has drifted from the market.

    A reprice that does not reach the account balance splits the two pages: Portfolio
    would show the new price while Accounts and net worth kept the old one. Every
    manual account touched is re-derived and the snapshot recalculated.
    """
    rows = db.query_all(
        """SELECT h.id, h.account_id, h.quantity, h.price_cents, s.symbol
           FROM holdings h JOIN securities s ON s.id = h.security_id
           JOIN accounts a ON a.id = h.account_id
           WHERE h.household_id = ? AND a.archived_at IS NULL AND h.source != 'plaid'""",
        (household_id,),
    )
    today = db.local_today().isoformat()
    priced, missed, flagged = [], [], []
    touched: set[int] = set()
    run = Run()
    for row in rows:
        symbol = (row["symbol"] or "").upper()
        if not symbol or symbol.startswith("CUR:"):
            continue
        found = quote(symbol, run=run)
        cents = (found or {}).get("price_cents")
        if not cents:
            missed.append(symbol)
            continue
        last = int(row["price_cents"] or 0)
        if suspicious(int(cents), last):
            flagged.append((symbol, int(cents), last))
            continue
        db.execute(
            "UPDATE holdings SET price_cents = ?, priced_on = ?, updated_at = ? WHERE id = ?",
            (int(cents), today, db.utcnow(), row["id"]),
        )
        priced.append((symbol, int(cents)))
        touched.add(int(row["account_id"]))
    if touched:
        from . import portfolio          # portfolio imports networth, not quotes
        for account_id in sorted(touched):
            portfolio.sync_account_balance(household_id, account_id)
    return {"priced": priced, "missed": missed, "flagged": flagged,
            "accounts": len(touched), "providers_down": sorted(run.down)}
