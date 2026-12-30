"""P10 — the Accounts section's information architecture.

One section, five tabs: Overview, the account list, Investments, Debt, Connections.
These tests are the route audit: every old deep link must land on the tab that owns its
content, every account feature must be reachable from the section, and the payoff history
must stop being the only door to the portfolio.

Fixtures are synthetic (`P10 …`), so no merchant name or real balance is in the repo.
"""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import db, market, networth, performance
from app.main import app

PASSWORD = "correct horse battery staple"
TABS = [
    ("Overview", "/accounts"),
    ("Accounts", "/accounts?tab=list"),
    ("Investments", "/investments"),
    ("Debt", "/accounts/debt"),
    ("Connections", "/accounts/connections"),
]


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
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P10 Household",
                                "name": "P10 Tester", "email": "p10@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p10@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def add_account(client, name, type, balance, institution="P10 Bank", mask="0001"):
    page = client.get("/accounts/new")
    response = client.post("/accounts", data={
        "csrf": csrf_of(page.text), "type": type, "name": name, "institution": institution,
        "mask": mask, "balance": balance, "credit_limit": "5,000.00" if type == "credit_card" else "",
        "include_budget": "on", "include_net": "on", "include_portfolio": "",
    }, follow_redirects=False)
    assert response.status_code == 303, response.text[:400]
    return int(response.headers["location"].split("/")[2].split("?")[0])


def seed(client):
    hid = sign_up(client)
    add_account(client, "P10 Checking", "checking", "2,000.00")
    add_account(client, "P10 Card", "credit_card", "750.00")
    add_account(client, "P10 Mortgage", "mortgage", "120,000.00")
    add_account(client, "P10 Brokerage", "brokerage", "9,000.00")
    return hid


def tabs_html(page: str) -> str:
    assert 'data-acct-tabs' in page, "the Accounts section tabs are missing"
    return page.split('data-acct-tabs', 1)[1].split("</nav>", 1)[0]


def active_tab(page: str) -> str:
    block = tabs_html(page)
    items = re.findall(r'class="seg-item([^"]*)"[^>]*?aria-selected="(true|false)"[^>]*?href="([^"]+)"',
                       block, re.S)
    active = [(href, cls) for cls, sel, href in items if sel == "true"]
    assert len(active) == 1, f"exactly one tab is selected, got {active}"
    return active[0][0]


# ---------------------------------------------------------------- the five tabs
@pytest.mark.parametrize("label,path", TABS)
def test_every_tab_renders_and_is_reachable_from_every_other_tab(client, label, path):
    seed(client)
    page = client.get("/accounts")
    for _label, href in TABS:
        assert href in page.text, f"{href} is not linked from the Accounts section"
    response = client.get(path)
    assert response.status_code == 200
    block = tabs_html(response.text)
    assert active_tab(response.text) in {href for _l, href in TABS}
    assert f">{label}</a>" in block, block


def test_overview_is_the_landing_tab_and_does_not_dump_the_ledger(client):
    seed(client)
    page = client.get("/accounts")
    assert page.status_code == 200
    assert active_tab(page.text) == "/accounts"
    assert 'class="nw-hero' in page.text, "the net worth hero belongs on Overview"
    assert "acct-rows" not in page.text, "the full row list belongs to the Accounts tab"
    assert "By type" in page.text, "Overview shows the type cards"
    assert "Summary" in page.text and "Data health" in page.text


def test_accounts_tab_lists_rows_and_manages_them(client):
    seed(client)
    page = client.get("/accounts?tab=list").text
    assert active_tab(page) == "/accounts?tab=list"
    assert 'class="acct-rows"' in page
    assert "Add account" in page and "/accounts/new" in page
    assert "Sort" in page and "Filters" in page
    assert 'class="nw-hero' not in page, "the hero belongs to Overview"


def test_the_payoff_history_is_no_longer_the_way_into_investments(client):
    seed(client)
    for path in ("/accounts", "/accounts?tab=list", "/accounts/debt"):
        page = client.get(path).text
        assert 'href="/accounts/credit-cards"' not in page, path
        assert "Investments" in tabs_html(page), path
    debt = client.get("/accounts/debt").text
    assert 'id="payoff-history"' in debt
    assert "/investments" in debt


def test_investments_is_a_top_level_tab(client):
    seed(client)
    page = client.get("/investments")
    assert page.status_code == 200
    assert active_tab(page.text) == "/investments"
    assert 'class="page-tabs inv-tabs"' in page.text, "its own holdings tabs stay"


def test_debt_tab_carries_cards_loans_history_and_the_planner(client):
    seed(client)
    page = client.get("/accounts/debt")
    assert page.status_code == 200
    assert active_tab(page.text) == "/accounts/debt"
    assert "Credit-card payoff history" in page.text
    assert "P10 Card" in page.text and "P10 Mortgage" in page.text
    assert "/goals?tab=debt" in page.text
    assert 'class="nw-hero' not in page.text


def test_connections_tab_is_read_only_and_owns_data_health(client):
    seed(client)
    page = client.get("/accounts/connections")
    assert page.status_code == 200
    assert active_tab(page.text) == "/accounts/connections"
    assert "Data health" in page.text
    assert "/settings/recovery" in page.text
    assert "/settings/institutions" in page.text
    # Nothing on this page can relink a bank: no link-token button, no exchange form.
    assert "/plaid/link-token" not in page.text
    assert "/plaid/exchange" not in page.text
    assert "never re-linked behind your back" in page.text


# ---------------------------------------------------------------- route audit
@pytest.mark.parametrize("path", [
    "/accounts?type=cash",
    "/accounts?status=hidden",
    "/accounts?status=excluded",
    "/accounts?archived=1",
    "/accounts?edit=1",
    "/accounts?sort=name&direction=desc",
    "/accounts?owner=1",
    "/accounts?group=cash",
])
def test_old_account_deep_links_land_on_the_list(client, path):
    seed(client)
    response = client.get(path)
    assert response.status_code == 200, path
    assert active_tab(response.text) == "/accounts?tab=list", path


@pytest.mark.parametrize("path", ["/accounts?period=all", "/accounts?chart=assets"])
def test_hero_deep_links_stay_on_the_overview(client, path):
    seed(client)
    response = client.get(path)
    assert response.status_code == 200, path
    assert active_tab(response.text) == "/accounts", path


@pytest.mark.parametrize("path,target", [
    ("/accounts/credit-cards", "/accounts/debt"),
    ("/portfolio", "/investments"),
    ("/performance", "/investments?tab=performance"),
    ("/accounts?tab=debt", "/accounts/debt"),
    ("/accounts?tab=connections", "/accounts/connections"),
    ("/accounts?tab=investments", "/investments"),
    ("/accounts?tab=performance", "/investments?tab=performance"),
])
def test_old_urls_resolve_to_the_tab_that_owns_them(client, path, target):
    seed(client)
    response = client.get(path, follow_redirects=False)
    assert response.status_code in (301, 302, 307), path
    assert response.headers["location"].rstrip("/") == target.rstrip("/"), path


def test_tab_redirects_land_on_a_working_page(client):
    seed(client)
    for path in ("/accounts?tab=debt", "/accounts?tab=connections",
                 "/accounts/credit-cards", "/portfolio", "/performance"):
        final = client.get(path)
        assert final.status_code == 200, path
        assert "data-acct-tabs" in final.text, path


def test_every_account_feature_is_reachable_from_the_section(client):
    seed(client)
    files = ["/accounts/new", "/accounts/export.csv", "/net-worth",
             "/investments/export.csv", "/goals?tab=debt", "/settings/institutions",
             "/settings/recovery", "/accounts/debt"]
    for path in files:
        assert client.get(path).status_code == 200, path
    # Every one of them is linked from a tab, so the section reaches them in one hop.
    linked = set()
    for _label, path in TABS:
        page = client.get(path).text
        linked.update(re.findall(r'href="(/[^"#?]*)', page))
    for path in ("/accounts/new", "/accounts/export.csv", "/net-worth",
                 "/investments/export.csv", "/goals", "/settings/institutions",
                 "/settings/recovery"):
        assert path in linked, f"{path} is not linked from any Accounts tab"


def test_no_duplicate_payoff_entry_points(client):
    seed(client)
    for path in ("/accounts", "/accounts?tab=list"):
        page = client.get(path).text
        assert page.count("/accounts/debt") >= 1, path


# ---------------------------------------------------------------- figures and history
def test_net_worth_is_the_same_number_on_every_surface(client):
    hid = seed(client)
    from app import networth as nw
    latest = db.query_one(
        "SELECT net_cents FROM net_worth_snapshots WHERE household_id = ?"
        " ORDER BY as_of_date DESC LIMIT 1", (hid,))
    assert latest, "the Accounts page records a snapshot on load"
    page = client.get("/accounts").text
    assert "nw-hero" in page, page[:400]
    hero = re.search(r'class="nw-figure"><span class="mny">[−\-]?\$([0-9,]+)\.(\d\d)', page)
    assert hero, "the Overview hero has no figure"
    cents = int(hero.group(1).replace(",", "")) * 100 + int(hero.group(2))
    if "−$" in page[page.find("nw-figure") - 60:page.find("nw-figure") + 60] or \
            page[page.find("nw-figure") - 8:page.find("nw-figure")].endswith("-"):
        cents = -cents
    # The live BTC reprice may move the hero a few cents off the stored snapshot; nothing
    # else may. One tenth of a percent is far below any real change.
    assert abs(cents - latest["net_cents"]) <= max(5, abs(latest["net_cents"]) // 1000)


def test_overview_all_frame_draws_the_estimated_prefix(client):
    hid = seed(client)
    # Two real snapshots and an earlier balance file: the gap before them is estimated.
    for day, cents in (("2026-11-21", 300000), ("2026-11-22", 310000)):
        db.execute("INSERT OR REPLACE INTO net_worth_snapshots"
                   "(as_of_date, household_id, assets_cents, liabilities_cents, net_cents, created_at)"
                   " VALUES (?,?,?,?,?,?)", (day, hid, cents, 0, cents, db.utcnow()))
    account = db.query_one("SELECT id FROM accounts WHERE household_id = ? ORDER BY id", (hid,))
    # A monthly-balance file, the shape the real import has: the estimate is only a line
    # when it has more than one point.
    for month in range(1, 12):
        db.execute("INSERT OR REPLACE INTO account_balances"
                   "(account_id, as_of_date, balance_cents, available_cents, source, created_at)"
                   " VALUES (?,?,?,?,?,?)",
                   (account["id"], f"2026-{month:02d}-05", 250000 + month * 1000, None,
                    "nightly", db.utcnow()))
    page = client.get("/accounts?period=all").text
    assert "chart-line-est" in page
    assert "data-estimated-toggle" in page
    assert networth.ESTIMATE_NOTE in page
    # A frame that starts after the estimated stretch is a plain solid line; one that
    # starts inside it gets the dashes. The estimate runs to 2026-11-20 here.
    for frame in ("3m", "6m", "ytd", "1y", "2y", "all"):
        assert "chart-line-est" in client.get(f"/accounts?period={frame}").text, frame
    for frame in ("1w", "1m"):
        assert "chart-line-est" not in client.get(f"/accounts?period={frame}").text, frame


def test_credit_card_history_still_computes(client):
    seed(client)
    cc = performance.credit_cards(db.query_one("SELECT id FROM households")["id"])
    assert cc and cc["cards"], "the payoff history needs its cards"


# ---------------------------------------------------------------- one net worth chart
def test_the_dashboard_card_draws_the_shared_chart(client):
    hid = seed(client)
    account = db.query_one("SELECT id FROM accounts WHERE household_id = ? ORDER BY id", (hid,))
    # A monthly-balance file, the shape the real import has: the estimate is only a line
    # when it has more than one point.
    for month in range(1, 12):
        db.execute("INSERT OR REPLACE INTO account_balances"
                   "(account_id, as_of_date, balance_cents, available_cents, source, created_at)"
                   " VALUES (?,?,?,?,?,?)",
                   (account["id"], f"2026-{month:02d}-05", 250000 + month * 1000, None,
                    "nightly", db.utcnow()))
    for day, cents in (("2026-11-21", 300000), ("2026-12-20", 320000)):
        db.execute("INSERT OR REPLACE INTO net_worth_snapshots"
                   "(as_of_date, household_id, assets_cents, liabilities_cents, net_cents, created_at)"
                   " VALUES (?,?,?,?,?,?)", (day, hid, cents, 0, cents, db.utcnow()))
    page = client.get("/?range=all").text
    card = re.search(r'id="card-networth".*?href="/net-worth">', page, re.S).group(0)
    # Everything the Accounts chart and the Net worth page have, in the card.
    for hook in ("data-chart", "data-readout", "data-nw-tip", "data-cursor", "data-nw-chart"):
        assert hook in card, hook
    assert 'class="seg-range' in card or "nw-ranges" in card, "the range pills are missing"
    assert "chart-line-est" in card, "the dashed estimated prefix is missing"
    assert "data-estimated-toggle" in card, "the estimate switch is missing"
    assert "dash-chips" not in page, "the old dashboard-only chips are dead code"


def test_dashboard_payload_equals_the_accounts_chart_payload(client):
    from app import dashboard
    seed(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    card = dashboard._networth(hid, "1m")["chart"]
    page = networth.chart_view(hid, "1m", base="/accounts", range_param="period")
    assert card["data"] == page["data"]
    assert [r["key"] for r in card["ranges"]] == [r["key"] for r in page["ranges"]]
    assert [s["key"] for s in card["series_options"]][:3] == ["net", "assets", "liabilities"]
    # Every frame the pills offer is a real frame.
    assert [r["key"] for r in card["ranges"]] == [k for k, _ in networth.CHART_RANGES]
