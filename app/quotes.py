"""Ticker lookup and a current price for manually added holdings.

The form needs two facts before a holding can be saved: does this ticker exist,
and what is one unit worth today.

Yahoo's public quote endpoints answer ``429 Too Many Requests`` from this host —
the whole API surface, crumb handshake included — so the lookup goes through
Nasdaq's public quote API, which returns the same two facts. The interface below
is deliberately small so a different provider can be dropped in later.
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

# Nasdaq asset classes the add-holding form can describe.
ASSET_KINDS = {"STOCKS": "stock", "ETF": "etf"}
SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")

_search_cache: dict[str, tuple[float, list[dict]]] = {}
_quote_cache: dict[str, tuple[float, dict | None]] = {}


def _headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "application/json"}


def _text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def price_cents(value) -> int | None:
    """``"$1,234.50"`` -> ``123450``; ``None`` when there is no usable number."""
    cleaned = re.sub(r"[^0-9.\-]", "", str(value or ""))
    if not cleaned or cleaned in {"-", ".", "-."}:
        return None
    try:
        return int(round(float(cleaned) * 100))
    except ValueError:
        return None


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


def search(query: str, limit: int = 6) -> list[dict]:
    """Ticker suggestions for what the user has typed so far."""
    query = _text(query)
    if len(query) < 1:
        return []
    key = query.lower()
    cached = _search_cache.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    try:
        resp = httpx.get(SEARCH_URL, params={"search": query}, headers=_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        rows = _search_rows(resp.json(), limit)
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("symbol search failed for %r: %s", query, exc)
        return []
    _search_cache[key] = (time.time(), rows)
    return rows


def quote(symbol: str) -> dict | None:
    """The latest sale price for a ticker, or ``None`` when it is not listed."""
    symbol = _text(symbol).upper()
    if not SYMBOL_RE.match(symbol):
        return None
    cached = _quote_cache.get(symbol)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    found = None
    for asset_class, kind in (("stocks", "stock"), ("etf", "etf")):
        try:
            resp = httpx.get(
                QUOTE_URL.format(symbol=symbol),
                params={"assetclass": asset_class},
                headers=_headers(),
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            found = _quote_row(resp.json(), symbol, kind)
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("quote lookup failed for %s: %s", symbol, exc)
            found = None
        if found:
            break
    _quote_cache[symbol] = (time.time(), found)
    return found


def refresh_manual(household_id: int) -> dict:
    """Re-price every hand-entered holding from Nasdaq's live quote.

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
    priced, missed = [], []
    touched: set[int] = set()
    for row in rows:
        symbol = (row["symbol"] or "").upper()
        if not symbol or symbol.startswith("CUR:"):
            continue
        found = quote(symbol)
        cents = (found or {}).get("price_cents")
        if not cents:
            missed.append(symbol)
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
    return {"priced": priced, "missed": missed, "accounts": len(touched)}
