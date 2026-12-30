"""P12 — the Performance series draws on every surface that offers the pill.

The Dashboard's net worth card, the Accounts Overview and the Net worth page are one
component (`networth.chart_view` + `_nw_chart.html`). 2.0.3 unified them but only the
Accounts view passed the price curve in, so the other two offered a Performance pill that
could only ever draw an empty box. These tests pin the one path: the chart asks for its own
line, and no surface can hand it nothing.

Fixtures are synthetic (`P12 …`); price sources are stubbed, never called.
"""
from __future__ import annotations

import os
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import dashboard, db, market, networth, performance, portfolio
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()
SYMBOL = "P12A"
EMPTY = "No price history yet"


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


@pytest.fixture(autouse=True)
def clean_db():
    db.reset_connections()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db.config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    db.migrate()
    yield


@pytest.fixture(autouse=True)
def no_price_source(monkeypatch):
    """No test may hit a market feed: a stale `bars()` calls the provider."""
    monkeypatch.setattr(market, "ensure", lambda symbols, workers=3: None)
    monkeypatch.setattr(market, "bars", lambda symbol: {})
    monkeypatch.setattr(market, "cached_bars",
                        lambda symbols: {s: {} for s in ([symbols] if isinstance(symbols, str)
                                                         else list(symbols))})
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def sign_up(client):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P12 Household",
                                "name": "P12 Tester", "email": "p12@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p12@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def add_account(client, name, type, balance, institution="P12 Bank"):
    page = client.get("/accounts/new")
    response = client.post("/accounts", data={
        "csrf": csrf_of(page.text), "type": type, "name": name, "institution": institution,
        "mask": "0001", "balance": balance, "credit_limit": "",
        "include_budget": "on", "include_net": "on", "include_portfolio": "",
    }, follow_redirects=False)
    assert response.status_code == 303, response.text[:400]
    return int(response.headers["location"].split("/")[2].split("?")[0])


def add_snapshot(hid, day, cents):
    db.execute("INSERT OR REPLACE INTO net_worth_snapshots"
               "(as_of_date, household_id, assets_cents, liabilities_cents, net_cents,"
               " created_at) VALUES (?,?,?,?,?,?)",
               (day, hid, cents, 0, cents, db.utcnow()))


def seed_household(client):
    """A brokerage holding, two snapshots and 45 days of cached closes for it."""
    hid = sign_up(client)
    account_id = add_account(client, "P12 Brokerage", "brokerage", "0.00")
    portfolio.add_holding(hid, account_id, SYMBOL, 10, 10000, 10000)
    for offset in (20, 10):
        add_snapshot(hid, (TODAY - timedelta(days=offset)).isoformat(), 100000)
    networth.recalc(hid)
    return hid


def seed_closes(monkeypatch):
    """Cached closes — enough for every range from 1W up.

    `cached_bars` is the cold-path read (`fetch=False`) and `bars` is what a fetching
    surface sees when the cache is already fresh; both answer from the same seed so a
    test proves the data, not the fetch.
    """
    days = [(TODAY - timedelta(days=45 - i)).isoformat() for i in range(46)]
    stock = {day: 10000 + (i % 7) * 25 for i, day in enumerate(days)}
    index = {day: 500000 + (i % 5) * 900 for i, day in enumerate(days)}
    books = {SYMBOL: stock, "^GSPC": index, "^IXIC": index}
    monkeypatch.setattr(market, "cached_bars", lambda symbols: {
        s: books.get(s, {}) for s in ([symbols] if isinstance(symbols, str) else list(symbols))})
    monkeypatch.setattr(market, "bars", lambda symbol: dict(books.get(symbol, {})))


# ---------------------------------------------------------------- the chart owns the fetch
def test_chart_view_fetches_the_performance_line_itself(client, monkeypatch):
    hid = seed_household(client)
    seed_closes(monkeypatch)
    view = networth.chart_view(hid, "1m", series="performance", perf_fetch=False)
    assert view["has_data"] is True
    assert view["unit"] == "pct"
    assert view["points"], "a payload with data must carry a drawn polyline"
    assert len(view["data"]["series"]) == 1
    assert view["data"]["series"][0]["key"] == "performance"
    # No caller passes `perf` any more; passing one still wins (the helper is the fallback).
    supplied = {"dates": ["2026-01-01", "2026-01-02"], "lines": [{"values": [100.0, 101.0]}]}
    explicit = networth.chart_view(hid, "1m", series="performance", perf=supplied,
                                   perf_fetch=False)
    assert explicit["data"]["labels"] == ["2026-01-01", "2026-01-02"]


def test_days_for_speaks_the_chart_range_vocabulary():
    """1W and 2Y used to fall through to the 3M default, so the pill drew the wrong window."""
    assert performance.days_for("1w") == 7
    assert performance.days_for("1m") == 30
    assert performance.days_for("3m") == 91
    assert performance.days_for("6m") == 182
    assert performance.days_for("1y") == 365
    assert performance.days_for("2y") == 730
    assert performance.days_for("all") == 3650
    assert performance.days_for("ytd") > 1
    # The Investments page's own keys still work.
    assert performance.days_for("30d") == 30
    assert performance.days_for("3y") == 1095
    for key, _label in networth.CHART_RANGES:
        assert performance.days_for(key) >= 7, key


# ---------------------------------------------------------------- the three surfaces
def test_dashboard_card_draws_the_performance_line(client, monkeypatch):
    seed_household(client)
    seed_closes(monkeypatch)
    page = client.get("/?range=1m&series=performance")
    assert page.status_code == 200
    card = re.search(r'id="card-networth".*?href="/net-worth">', page.text, re.S).group(0)
    assert 'data-keys="performance"' in card
    assert 'data-unit="pct"' in card
    assert 'class="chart-line"' in card, "the card must draw a line, not an empty box"
    assert "<polyline" in card
    assert EMPTY not in card


def test_net_worth_page_draws_the_performance_line(client, monkeypatch):
    seed_household(client)
    seed_closes(monkeypatch)
    page = client.get("/net-worth?series=performance&range=1m")
    assert page.status_code == 200
    assert 'data-keys="performance"' in page.text
    assert 'class="chart-line"' in page.text
    assert "<polyline" in page.text
    assert EMPTY not in page.text


def test_all_three_surfaces_have_data_for_the_performance_series(client, monkeypatch):
    """One path: a surface cannot offer the pill and have nothing behind it."""
    hid = seed_household(client)
    seed_closes(monkeypatch)
    card = dashboard._networth(hid, "1m", "performance")["chart"]
    page = networth.chart_view(hid, "1m", series="performance", perf_fetch=False)
    overview = networth.chart_view(hid, "1m", series="performance", base="/accounts",
                                   range_param="period", perf_fetch=True)
    for name, view in (("dashboard", card), ("net worth", page), ("accounts", overview)):
        assert view["series"] == "performance", name
        assert view["has_data"] is True, f"{name} offered the pill with no data"
    assert card["data"]["labels"] == page["data"]["labels"] == overview["data"]["labels"]
    # The rendered surfaces agree too, not just the module.
    for path in ("/?range=1m&series=performance", "/net-worth?series=performance&range=1m",
                 "/accounts?chart=performance&period=1m"):
        assert 'class="chart-line"' in client.get(path).text, path
        assert EMPTY not in client.get(path).text, path


def test_every_range_draws_on_the_card_and_the_page(client, monkeypatch):
    hid = seed_household(client)
    seed_closes(monkeypatch)
    for key, _label in networth.CHART_RANGES:
        view = dashboard._networth(hid, key, "performance")["chart"]
        assert view["has_data"] is True, key
        page = client.get(f"/net-worth?series=performance&range={key}")
        assert page.status_code == 200, key
        assert 'class="chart-line"' in page.text, key


# ---------------------------------------------------------------- cold cache
def test_cold_cache_says_so_shortly_and_never_500s(client):
    """No cached closes: the pill is still offered, the note is one short line."""
    seed_household(client)  # the autouse fixture serves empty cache
    assert performance.curve(db.query_one("SELECT id FROM households")["id"], days=30,
                             fetch=False) is None
    for path in ("/?range=1m&series=performance", "/net-worth?series=performance&range=1m",
                 "/accounts?chart=performance&period=1m"):
        page = client.get(path)
        assert page.status_code == 200, path
        assert EMPTY in page.text, path
        assert "cached in the background" not in page.text, "the old paragraph is back"


def test_a_failing_price_source_is_logged_not_raised(client, monkeypatch):
    hid = seed_household(client)
    def boom(*args, **kwargs):
        raise RuntimeError("quote source down")
    monkeypatch.setattr(performance, "curve", boom)
    assert networth.performance_curve(hid, "1m", fetch=False) is None
    page = client.get("/?range=1m&series=performance")
    assert page.status_code == 200
    assert EMPTY in page.text
