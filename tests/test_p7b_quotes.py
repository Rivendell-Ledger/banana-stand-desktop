"""P7b — the quote chain: Nasdaq, then Yahoo, then Stooq, per symbol.

Recorded payloads live in `tests/fixtures/quotes/` (see the README there). Every
test stubs httpx, so no suite ever reaches a price source.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, db, portfolio, quotes
from app.main import _date_label, app

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "quotes")
PASSWORD = "correct horse battery staple"


def fixture(name: str):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh) if name.endswith(".json") else fh.read()


def chart_payload(price, symbol="MGK", kind="ETF"):
    return {"chart": {"result": [{"meta": {"symbol": symbol, "regularMarketPrice": price,
                                          "instrumentType": kind,
                                          "longName": f"{symbol} fund"}}], "error": None}}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {"content-type": "application/json"}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad status", request=None, response=None)


def route(**overrides):
    """A fake `httpx.get` keyed by a substring of the URL.

    ``overrides`` maps a URL fragment to either a FakeResponse or an exception
    class to raise. Anything unmatched is a connection refusal, so a test that
    forgets a provider fails loudly instead of silently hitting the network.
    """
    calls: list[str] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(url)
        for fragment, answer in overrides.items():
            if fragment in url:
                if isinstance(answer, type) and issubclass(answer, BaseException):
                    raise answer(f"stubbed {fragment}")
                return answer
        raise httpx.ConnectError("no route to provider")

    fake_get.calls = calls
    return fake_get


@pytest.fixture(autouse=True)
def clean_db():
    db.reset_connections()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db.config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    db.migrate()
    quotes._quote_cache.clear()
    quotes._search_cache.clear()
    yield
    quotes._quote_cache.clear()
    quotes._search_cache.clear()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


def sign_up(client, household="P7b Household"):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": household,
                                "name": "P7b Tester", "email": "p7b@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p7b@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def seed_holding(hid, symbol="MGK", price_cents=10_000, qty=10, priced_on=None, kind="etf"):
    account_id = db.execute(
        "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (hid, "P7b Brokerage", "brokerage", price_cents * qty, 1, db.utcnow(), db.utcnow()),
    )
    security_id = db.execute(
        "INSERT INTO securities(household_id, symbol, name, kind, created_at) VALUES (?,?,?,?,?)",
        (hid, symbol, f"{symbol} fund", kind, db.utcnow()),
    )
    holding_id = db.execute(
        "INSERT INTO holdings(household_id, account_id, security_id, quantity, cost_basis_cents,"
        " price_cents, priced_on, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (hid, account_id, security_id, qty, price_cents * qty, price_cents, priced_on,
         "manual", db.utcnow(), db.utcnow()),
    )
    return account_id, holding_id


# ---------------------------------------------------------------- recorded payloads
def test_recorded_nasdaq_payload_parses_into_cents():
    row = quotes._quote_row(fixture("nasdaq_quote_MGK.json"), "MGK", "etf")
    assert row == {"symbol": "MGK", "name": "Vanguard Mega Cap Growth ETF",
                   "price_cents": 8456, "kind": "etf"}


def test_recorded_yahoo_chart_payload_parses_into_cents():
    row = quotes._yahoo_quote_row(fixture("yahoo_chart_MGK.json"), "MGK")
    assert row["symbol"] == "MGK"
    assert row["kind"] == "etf"
    assert isinstance(row["price_cents"], int)
    assert row["price_cents"] > 0
    assert row["name"]


def test_recorded_yahoo_search_rows_skip_foreign_listings():
    rows = quotes._yahoo_search_rows(fixture("yahoo_search_MGK.json"), 3)
    assert rows and rows[0]["symbol"] == "MGK"
    assert all("." not in r["symbol"] for r in rows)
    assert rows[0]["kind"] == "etf"


def test_recorded_stooq_csv_parses_and_a_refusal_page_does_not():
    row = quotes._stooq_quote_row(fixture("stooq_MGK.csv"), "MGK")
    assert row == {"symbol": "MGK", "name": "", "price_cents": 8455, "kind": "stock"}
    assert quotes._stooq_quote_row("<html><body>no such page</body></html>", "MGK") is None


# ---------------------------------------------------------------- the chain
def test_nasdaq_answers_first_and_yahoo_is_never_asked(monkeypatch):
    fake = route(**{"api.nasdaq.com/api/quote": FakeResponse(payload=fixture("nasdaq_quote_MGK.json"))})
    monkeypatch.setattr(quotes.httpx, "get", fake)

    found = quotes.quote("MGK")

    assert found["price_cents"] == 8456
    assert found["provider"] == "nasdaq"
    assert not any("yahoo" in url for url in fake.calls)


def test_yahoo_answers_when_nasdaq_refuses(monkeypatch):
    fake = route(**{"api.nasdaq.com": httpx.ConnectError,
                    "query1.finance.yahoo.com/v8/finance/chart": FakeResponse(payload=chart_payload(84.55))})
    monkeypatch.setattr(quotes.httpx, "get", fake)

    found = quotes.quote("MGK")

    assert found == {"symbol": "MGK", "name": "MGK fund", "price_cents": 8455,
                     "kind": "etf", "provider": "yahoo"}


def test_a_dead_provider_is_skipped_for_the_rest_of_the_run(monkeypatch):
    fake = route(**{"api.nasdaq.com": httpx.ConnectError,
                    "query1.finance.yahoo.com/v8/finance/chart": FakeResponse(payload=chart_payload(84.55))})
    monkeypatch.setattr(quotes.httpx, "get", fake)
    run = quotes.Run()

    quotes.quote("MGK", run=run)
    quotes.quote("VO", run=run)

    assert run.down == {"nasdaq"}
    assert sum("api.nasdaq.com" in url for url in fake.calls) == 1, "nasdaq was retried after failing"


def test_stooq_is_the_last_resort(monkeypatch):
    fake = route(**{"api.nasdaq.com": httpx.ConnectError,
                    "query1.finance.yahoo.com": httpx.ConnectError,
                    "stooq.com": FakeResponse(text=fixture("stooq_MGK.csv"),
                                              headers={"content-type": "text/csv"})})
    monkeypatch.setattr(quotes.httpx, "get", fake)

    found = quotes.quote("MGK")

    assert found["provider"] == "stooq"
    assert found["price_cents"] == 8455


def test_stooq_refusing_with_html_marks_it_down_not_the_ticker_missing(monkeypatch):
    fake = route(**{"api.nasdaq.com": httpx.ConnectError,
                    "query1.finance.yahoo.com": httpx.ConnectError,
                    "stooq.com": FakeResponse(text="<html>no</html>",
                                              headers={"content-type": "text/html"})})
    monkeypatch.setattr(quotes.httpx, "get", fake)
    run = quotes.Run()

    assert quotes.quote("MGK", run=run) is None
    assert run.down == {"nasdaq", "yahoo", "stooq"}


def test_a_404_is_not_a_dead_provider(monkeypatch):
    """An unknown ticker at one provider must not silence it for the next symbol."""
    fake = route(**{"api.nasdaq.com": FakeResponse(status_code=404),
                    "query1.finance.yahoo.com/v8/finance/chart": FakeResponse(payload=chart_payload(12.0))})
    monkeypatch.setattr(quotes.httpx, "get", fake)
    run = quotes.Run()

    quotes.quote("NOPE", run=run)
    quotes.quote("MGK", run=run)

    assert run.down == set()
    # Nasdaq is asked once per asset class (stocks, then etf) for each symbol.
    assert sum("api.nasdaq.com" in url for url in fake.calls) == 4


def test_no_provider_answering_reports_the_symbol_missed(monkeypatch):
    monkeypatch.setattr(quotes.httpx, "get", route())
    hid = db.execute("INSERT INTO households(name, created_at) VALUES (?,?)",
                     ("P7b Household", db.utcnow()))
    seed_holding(hid, "MGK", 10_000)

    result = quotes.refresh_manual(hid)

    assert result["priced"] == []
    assert result["missed"] == ["MGK"]
    assert result["providers_down"] == ["nasdaq", "stooq", "yahoo"]


def test_search_falls_through_to_yahoo(monkeypatch):
    fake = route(**{"api.nasdaq.com/api/autocomplete": httpx.ConnectError,
                    "query1.finance.yahoo.com/v1/finance/search": FakeResponse(
                        payload=fixture("yahoo_search_MGK.json"))})
    monkeypatch.setattr(quotes.httpx, "get", fake)

    rows = quotes.search("MGK", 3)

    assert rows[0]["symbol"] == "MGK"
    assert rows[0]["kind"] == "etf"


# ---------------------------------------------------------------- validation
def test_price_must_be_a_positive_integer_number_of_cents():
    assert quotes.price_cents("$84.55") == 8455
    assert quotes.price_cents(84.555) == 8456
    assert quotes.price_cents("0") is None
    assert quotes.price_cents("$0.00") is None
    assert quotes.price_cents("-3.20") is None
    assert quotes.price_cents("N/A") is None


def test_a_move_beyond_40_percent_is_suspicious():
    assert quotes.suspicious(10_500, 10_000) is False
    assert quotes.suspicious(13_999, 10_000) is False
    assert quotes.suspicious(14_001, 10_000) is True
    assert quotes.suspicious(5_900, 10_000) is True
    # A first price (nothing stored) is always allowed; a zero or negative one never is.
    assert quotes.suspicious(4_200, 0) is False
    assert quotes.suspicious(0, 10_000) is True


def test_a_normal_reprice_stores_integer_cents_and_restamps_the_day(monkeypatch):
    monkeypatch.setattr(quotes.httpx, "get", route(**{
        "api.nasdaq.com": httpx.ConnectError,
        "query1.finance.yahoo.com/v8/finance/chart": FakeResponse(payload=chart_payload(105.0)),
    }))
    hid = db.execute("INSERT INTO households(name, created_at) VALUES (?,?)",
                     ("P7b Household", db.utcnow()))
    account_id, holding_id = seed_holding(hid, "MGK", 10_000, qty=10,
                                          priced_on=(date.today() - timedelta(days=9)).isoformat())

    result = quotes.refresh_manual(hid)

    row = db.query_one("SELECT price_cents, priced_on FROM holdings WHERE id = ?", (holding_id,))
    assert row["price_cents"] == 10_500
    assert row["priced_on"] == db.local_today().isoformat()
    assert result["priced"] == [("MGK", 10_500)]
    # The account balance follows the position, or Portfolio and Accounts disagree.
    assert db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?",
                        (account_id,))["current_balance_cents"] == 105_000


def test_a_wild_print_is_flagged_and_not_applied(monkeypatch):
    monkeypatch.setattr(quotes.httpx, "get", route(**{
        "query1.finance.yahoo.com/v8/finance/chart": FakeResponse(payload=chart_payload(4.0)),
    }))
    hid = db.execute("INSERT INTO households(name, created_at) VALUES (?,?)",
                     ("P7b Household", db.utcnow()))
    old_day = (date.today() - timedelta(days=6)).isoformat()
    account_id, holding_id = seed_holding(hid, "MGK", 10_000, qty=10, priced_on=old_day)

    result = quotes.refresh_manual(hid)

    row = db.query_one("SELECT price_cents, priced_on FROM holdings WHERE id = ?", (holding_id,))
    assert row["price_cents"] == 10_000, "a suspect print overwrote the stored price"
    assert row["priced_on"] == old_day
    assert result["priced"] == []
    assert result["flagged"] == [("MGK", 400, 10_000)]
    assert db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?",
                        (account_id,))["current_balance_cents"] == 100_000


# ---------------------------------------------------------------- the stale marker
def test_a_price_older_than_three_days_is_marked_stale():
    hid = db.execute("INSERT INTO households(name, created_at) VALUES (?,?)",
                     ("P7b Household", db.utcnow()))
    fresh = (db.local_today() - timedelta(days=2)).isoformat()
    old = (db.local_today() - timedelta(days=5)).isoformat()
    seed_holding(hid, "MGK", 10_000, priced_on=fresh)
    account_id, _ = seed_holding(hid, "VO", 8_000, priced_on=old)

    rows = {r["symbol"]: r for r in portfolio.holdings(hid)}

    assert rows["MGK"]["price_stale"] is False
    assert rows["MGK"]["price_age_days"] == 2
    assert rows["VO"]["price_stale"] is True
    assert rows["VO"]["price_age_days"] == 5


def test_the_holdings_table_prints_the_stale_chip(client):
    sign_up(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    old = (db.local_today() - timedelta(days=5)).isoformat()
    seed_holding(hid, "MGK", 10_000, priced_on=old)
    seed_holding(hid, "VO", 8_000, priced_on=db.local_today().isoformat())

    page = client.get("/investments?tab=holdings").text

    assert page.count("stale since") == 1, "exactly the old row carries the marker"
    label = re.search(r"stale since ([^<]+)<", page)
    assert label and label.group(1).strip() == _date_label(old)
