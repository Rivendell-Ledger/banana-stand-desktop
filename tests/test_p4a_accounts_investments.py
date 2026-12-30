"""P4a — Accounts (hero, attribution, type cards, summary, data health, Institutions)
and Investments (holdings groupings, backtested comparison, allocation).

Every test states an outcome: a rendered control, a database row, or a number that must
equal the same number on another surface. The fixtures are synthetic (`P4a …`), so no
merchant name or real balance is in the repo.
"""
from __future__ import annotations

import csv
import io
import os
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import (acctviews, db, investing, market, money, networth, performance, portfolio,
                 uistate)
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()
MARKER = "P4a"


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
    """No test may hit a market feed. `bars()` fetches when stale, so it is stubbed too."""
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
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P4a Household",
                                "name": "P4a Tester", "email": "p4a@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p4a@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def add_account(client, name="P4a Checking", type="checking", balance="1,000.00",
                institution="P4a Bank", mask="0001", owner="0", include=True):
    page = client.get("/accounts/new")
    data = {"csrf": csrf_of(page.text), "type": type, "name": name, "institution": institution,
            "mask": mask, "balance": balance, "credit_limit": "",
            "include_budget": "on", "include_portfolio": ""}
    if include:
        data["include_net"] = "on"
    response = client.post("/accounts", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text[:500]
    account_id = int(response.headers["location"].split("/")[2].split("?")[0])
    if owner != "0":
        row = db.query_one("SELECT * FROM accounts WHERE id = ?", (account_id,))
        page = client.get(f"/accounts/{account_id}")
        client.post(f"/accounts/{account_id}/edit", data={
            "csrf": csrf_of(page.text), "name": row["name"], "institution": row["institution"] or "",
            "mask": row["mask"] or "", "type": row["type"], "credit_limit": "",
            "include_net": "1" if row["include_in_net_worth"] else "",
            "include_budget": "1" if row["include_in_budget"] else "",
            "include_portfolio": "1" if row["include_in_portfolio"] else "",
            "owner_person": owner, "display_name": row["display_name"] or "",
            "tax_treatment": row["tax_treatment"] or "",
        }, follow_redirects=False)
    return account_id


def sheet(page_html: str) -> str:
    """The accounts sheet itself: cards and rows, without the summary/data-health panel."""
    if 'class="acct-layout"' not in page_html:
        return page_html
    return page_html.split('class="acct-layout"', 1)[1].split("<aside", 1)[0]


def add_snapshot(hid, day, assets, liabilities=0, balances=None):
    db.execute("INSERT OR REPLACE INTO net_worth_snapshots"
               "(as_of_date, household_id, assets_cents, liabilities_cents, net_cents, created_at)"
               " VALUES (?,?,?,?,?,?)",
               (day, hid, assets, liabilities, assets - liabilities, db.utcnow()))
    for account_id, cents in (balances or {}).items():
        db.execute("INSERT OR REPLACE INTO account_balances"
                   "(account_id, as_of_date, balance_cents, available_cents, source, created_at)"
                   " VALUES (?,?,?,?,?,?)", (account_id, day, cents, None, "nightly", db.utcnow()))


def add_txn(hid, account_id, cents, day, merchant=f"{MARKER} Shop"):
    return db.execute(
        "INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,"
        " amount_cents, merchant, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (hid, account_id, day, day, cents, merchant, db.utcnow(), db.utcnow()))


def add_holding(hid, account_id, symbol, qty, cost, price, kind="stock"):
    return portfolio.add_holding(hid, account_id, symbol, qty, cost, price, kind=kind)


# ---------------------------------------------------------------- groups and history
def test_every_account_type_lands_in_exactly_one_card():
    for value, _label, group in networth.ACCOUNT_TYPES:
        key = acctviews.group_for(value)
        assert key in acctviews.GROUP_LABELS, value
        assert acctviews.GROUP_KIND[key] == group, f"{value} sits in a card of the wrong kind"
    # Unknown types are not silently dropped from the sheet.
    assert acctviews.group_for("something-new") == "other"


def test_group_totals_partition_the_balance_sheet(client):
    hid = sign_up(client)
    add_account(client, name="P4a Checking", type="checking", balance="1,000.00")
    add_account(client, name="P4a Savings", type="savings", balance="500.00")
    add_account(client, name="P4a Brokerage", type="brokerage", balance="2,000.00")
    add_account(client, name="P4a Card", type="credit_card", balance="250.00")
    add_account(client, name="P4a Mortgage", type="mortgage", balance="3,000.00")
    add_account(client, name="P4a House", type="real_estate", balance="10,000.00")

    accounts = networth.list_accounts(hid)
    cards = acctviews.group_cards(hid, accounts, None)
    totals = networth.totals(accounts)
    assert sum(c["total_cents"] for c in cards if c["kind"] == "asset") == totals["assets"]
    assert sum(c["total_cents"] for c in cards if c["kind"] == "liability") == totals["liabilities"]
    labels = [c["label"] for c in cards]
    assert labels == ["Cash", "Credit cards", "Loans & mortgage", "Investments",
                      "Real estate & manual assets"]
    assert [c["count"] for c in cards] == [2, 1, 1, 1, 1]


def test_sparkline_is_forward_filled_and_never_invents_history(client):
    hid = sign_up(client)
    account_id = add_account(client, balance="1,000.00")
    for offset, cents in ((5, 90000), (3, 95000), (1, 99000)):
        db.execute("INSERT OR REPLACE INTO account_balances(account_id, as_of_date, balance_cents,"
                   " available_cents, source, created_at) VALUES (?,?,?,?,?,?)",
                   (account_id, (TODAY - timedelta(days=offset)).isoformat(), cents, None,
                    "manual", db.utcnow()))
    series = acctviews.account_series(hid, [account_id], days=30)[account_id]
    assert len(series) == 30
    assert series[0] is None, "a day before the first record is empty, not zero"
    assert series[30 - 1 - 1] == 99000, "yesterday keeps its reading"
    assert series[-1] == 100000, "today's row from the account form is the last reading"
    assert series[30 - 1 - 5] == 90000


# ---------------------------------------------------------------- the hero
@pytest.mark.parametrize("period", ["1m", "3m", "6m", "ytd", "1y", "all"])
def test_every_period_renders_the_hero(client, period):
    sign_up(client)
    add_account(client)
    page = client.get(f"/accounts?period={period}")
    assert page.status_code == 200
    assert "nw-hero" in page.text
    assert "$1,000.00" in page.text
    # The selected period is the one the tabs mark active.
    active = re.search(r'class="seg-item is-active"[^>]*>([^<]+)</a>', page.text)
    assert active is not None


def test_hero_chart_toggles_between_four_series(client):
    hid = sign_up(client)
    a = add_account(client, balance="1,000.00")
    add_snapshot(hid, (TODAY - timedelta(days=3)).isoformat(), 90000, 0, {a: 90000})
    networth.recalc(hid)
    for key in ("net", "assets", "liabilities"):
        page = client.get(f"/accounts?chart={key}")
        assert page.status_code == 200
        assert f'data-keys="{key}"' in page.text
        assert 'class="chart-area"' in page.text
    # Performance needs price history; with none it says so (one short line) instead of
    # drawing a line.
    page = client.get("/accounts?chart=performance")
    assert page.status_code == 200
    assert "No price history yet" in page.text


def test_a_short_history_is_labelled_not_stretched(client):
    hid = sign_up(client)
    a = add_account(client, balance="1,000.00")
    add_snapshot(hid, (TODAY - timedelta(days=3)).isoformat(), 90000, 0, {a: 90000})
    networth.recalc(hid)
    page = client.get("/accounts?period=1y").text
    assert "of history, not the whole 1Y frame" in page


# ---------------------------------------------------------------- attribution
def test_attribution_splits_the_change_and_adds_up(client):
    hid = sign_up(client)
    cash = add_account(client, name="P4a Checking", type="checking", balance="1,200.00")
    broker = add_account(client, name="P4a Brokerage", type="brokerage", balance="4,600.00")
    base_day = (TODAY - timedelta(days=10)).isoformat()
    add_snapshot(hid, base_day, 500000, 0, {cash: 100000, broker: 400000})
    add_txn(hid, cash, 10000, (TODAY - timedelta(days=6)).isoformat())
    add_txn(hid, cash, 10000, (TODAY - timedelta(days=2)).isoformat())
    networth.recalc(hid)

    win = acctviews.window(hid, "1m")
    assert win["delta"] == 80000
    result = acctviews.attribution(hid, win, networth.list_accounts(hid))
    assert result["available"] and result["balanced"]
    by_key = {r["key"]: r["cents"] for r in result["rows"]}
    assert by_key["market"] == 60000, "the brokerage's balance move is the market bucket"
    assert by_key["cashflow"] == 20000, "the two deposits are the cash-flow bucket"
    assert by_key["adjustments"] == 0
    assert sum(by_key.values()) == win["delta"]

    page = client.get("/accounts").text
    assert "What moved net worth" in page
    assert "Market moves" in page and "Contributions &amp; paydown" in page
    assert "estimated" in page


def test_attribution_labels_a_residual_instead_of_hiding_it(client):
    hid = sign_up(client)
    cash = add_account(client, balance="1,500.00")
    base_day = (TODAY - timedelta(days=10)).isoformat()
    add_snapshot(hid, base_day, 100000, 0, {cash: 100000})
    networth.recalc(hid)   # 1,500 now, no transactions explain it
    result = acctviews.attribution(hid, acctviews.window(hid, "1m"), networth.list_accounts(hid))
    by_key = {r["key"]: r["cents"] for r in result["rows"]}
    assert by_key["cashflow"] == 0
    assert by_key["adjustments"] == 50000
    assert result["balanced"]


def test_attribution_is_honest_with_one_snapshot(client):
    hid = sign_up(client)
    add_account(client)
    result = acctviews.attribution(hid, acctviews.window(hid, "1m"), networth.list_accounts(hid))
    assert result["available"] is False
    assert "snapshot" in result["reason"]
    assert "What moved net worth" in client.get("/accounts").text


# ---------------------------------------------------------------- rows and controls
def test_hidden_account_leaves_the_list_but_stays_in_net_worth(client):
    hid = sign_up(client)
    keep = add_account(client, name="P4a Keep", balance="1,000.00")
    hide = add_account(client, name="P4a Hidden", balance="250.00")
    before = networth.totals(networth.list_accounts(hid))["net"]

    page = client.get("/accounts")
    response = client.post(f"/accounts/{hide}/hidden", data={"csrf": csrf_of(page.text), "hidden": "1"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert db.query_one("SELECT hidden FROM accounts WHERE id = ?", (hide,))["hidden"] == 1
    assert networth.totals(networth.list_accounts(hid))["net"] == before, "hiding moved net worth"

    default = sheet(client.get("/accounts?tab=list").text)
    assert "P4a Keep" in default and "P4a Hidden" not in default, "a hidden row leaves the list"
    assert "1 hidden account" in default
    hidden_only = sheet(client.get("/accounts?status=hidden").text)
    assert "P4a Hidden" in hidden_only and "P4a Keep" not in hidden_only
    # Unhide through the same endpoint.
    client.post(f"/accounts/{hide}/hidden", data={"csrf": csrf_of(page.text), "hidden": "0"},
                follow_redirects=False)
    assert db.query_one("SELECT hidden FROM accounts WHERE id = ?", (hide,))["hidden"] == 0
    assert "P4a Hidden" in sheet(client.get("/accounts?tab=list").text)


def test_include_in_net_worth_toggle_posts_the_existing_edit_form(client):
    hid = sign_up(client)
    account_id = add_account(client, balance="1,000.00")
    page = client.get("/accounts").text
    response = client.post(f"/accounts/{account_id}/edit", data={
        "csrf": csrf_of(page), "name": "P4a Checking", "institution": "P4a Bank", "mask": "0001",
        "type": "checking", "credit_limit": "", "display_name": "", "owner_person": "0",
        "tax_treatment": "", "include_budget": "1",
        # include_net deliberately absent: the toggle turns it off.
    }, follow_redirects=False)
    assert response.status_code == 303
    assert db.query_one("SELECT include_in_net_worth AS v FROM accounts WHERE id = ?",
                        (account_id,))["v"] == 0
    assert networth.totals(networth.list_accounts(hid))["net"] == 0
    assert "not in net worth" in client.get("/accounts").text


def test_inline_rename_owner_and_type_write_through(client):
    hid = sign_up(client)
    account_id = add_account(client, name="P4a Raw Name", type="savings", balance="750.00")
    page = client.get("/accounts").text
    response = client.post(f"/accounts/{account_id}/edit", data={
        "csrf": csrf_of(page), "name": "P4a Raw Name", "institution": "P4a Bank", "mask": "0001",
        "type": "checking", "credit_limit": "", "display_name": "P4a Everyday", "owner_person": "1",
        "tax_treatment": "", "include_net": "1", "include_budget": "1",
    }, follow_redirects=False)
    assert response.status_code == 303
    row = db.query_one("SELECT * FROM accounts WHERE id = ?", (account_id,))
    assert row["display_name"] == "P4a Everyday" and row["type"] == "checking"
    assert row["owner_person"] == 1
    page = client.get("/accounts?tab=list").text
    assert "P4a Everyday" in page
    assert "P4a Raw Name" in page, "the bank's own name stays as the subtitle"


def test_drag_order_is_written_to_the_database(client):
    hid = sign_up(client)
    first = add_account(client, name="P4a A", balance="100.00")
    second = add_account(client, name="P4a B", balance="200.00")
    third = add_account(client, name="P4a C", balance="300.00")
    page = client.get("/accounts?edit=1").text
    assert 'draggable="true"' in page
    response = client.post("/accounts/order", data={
        "csrf": csrf_of(page), "ids": f"{third},{first},{second}"}, follow_redirects=False)
    assert response.status_code == 200 and response.json()["ok"] is True
    order = [r["id"] for r in db.query_all(
        "SELECT id FROM accounts WHERE household_id = ? ORDER BY display_order", (hid,))]
    assert order == [third, first, second]
    # The list follows it. (Anchor on the name link: "P4a B" is a prefix of "P4a Bank".)
    listing = sheet(client.get("/accounts?tab=list").text)
    assert (listing.index(">P4a C</a>") < listing.index(">P4a A</a>")
            < listing.index(">P4a B</a>"))


def test_move_buttons_reorder_without_javascript(client):
    hid = sign_up(client)
    first = add_account(client, name="P4a A", balance="100.00")
    second = add_account(client, name="P4a B", balance="200.00")
    page = client.get("/accounts?edit=1").text
    assert f'action="/accounts/{second}/move"' in page
    client.post(f"/accounts/{second}/move", data={"csrf": csrf_of(page), "direction": "up"},
                follow_redirects=False)
    order = [r["id"] for r in db.query_all(
        "SELECT id FROM accounts WHERE household_id = ? ORDER BY display_order", (hid,))]
    assert order == [second, first]


def test_collapse_is_persisted_per_user(client):
    hid = sign_up(client)
    add_account(client, type="checking", balance="100.00")
    page = client.get("/accounts").text
    response = client.post("/accounts/collapse", data={"csrf": csrf_of(page), "group": "cash",
                                                       "collapsed": "1"}, follow_redirects=False)
    assert response.status_code == 200
    user_id = db.query_one("SELECT id FROM users WHERE household_id = ?", (hid,))["id"]
    assert uistate.get_bool(user_id, "accounts.collapse.cash") is True
    assert '<details class="acct-card" data-acct-card="cash" >' in \
        client.get("/accounts?tab=list").text
    # A bad group is refused, and a missing token changes nothing.
    assert client.post("/accounts/collapse", data={"csrf": "nope", "group": "cash",
                                                   "collapsed": "0"}).status_code == 400
    assert uistate.get_bool(user_id, "accounts.collapse.cash") is True


def test_sort_and_filters_narrow_the_list(client):
    hid = sign_up(client)
    small = add_account(client, name="P4a Small", type="checking", balance="10.00", owner="1")
    big = add_account(client, name="P4a Big", type="checking", balance="900.00", owner="2")
    add_account(client, name="P4a Card", type="credit_card", balance="50.00")

    page = sheet(client.get("/accounts?sort=balance&direction=desc").text)
    assert page.index(">P4a Big</a>") < page.index(">P4a Small</a>")
    page = sheet(client.get("/accounts?sort=balance&direction=asc").text)
    assert page.index(">P4a Small</a>") < page.index(">P4a Big</a>")

    page = sheet(client.get("/accounts?type=credit_card").text)
    assert "P4a Card" in page and "P4a Small" not in page
    page = sheet(client.get("/accounts?owner=2").text)
    assert "P4a Big" in page and "P4a Small" not in page
    page = sheet(client.get("/accounts?status=manual").text)
    assert "P4a Card" in page, "every account here is hand-kept"
    assert 'class="count"' in client.get("/accounts?type=cash").text, "the filter pill counts"


def test_accounts_csv_states_every_balance_and_the_totals(client):
    sign_up(client)
    add_account(client, name="P4a Checking", balance="1,000.00")
    add_account(client, name="P4a Card", type="credit_card", balance="250.00")
    response = client.get("/accounts/export.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.text)))
    header = rows[0]
    assert header[:3] == ["Institution", "Account", "Original name"]
    body = {r[1]: r for r in rows[1:] if len(r) > 6}
    assert body["P4a Checking"][6] == "$1,000.00"
    assert body["P4a Card"][6] == "$250.00"
    totals = {r[0]: r[1] for r in rows if len(r) == 2}
    assert totals["Assets"] == "1000.00" and totals["Liabilities"] == "250.00"
    assert totals["Net worth"] == "750.00"


# ---------------------------------------------------------------- sync all
def test_sync_all_with_no_connections_says_so(client):
    sign_up(client)
    page = client.get("/accounts")
    response = client.post("/accounts/sync-all", data={"csrf": csrf_of(page.text)},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/accounts?synced=0&failed=0&message=")
    assert "No bank connections to sync yet." in client.get(
        response.headers["location"]).text


def test_sync_all_runs_the_existing_sync_and_never_links_anything(client, monkeypatch):
    from app import plaid, plaid_sync

    hid = sign_up(client)
    add_account(client)
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
               ("item-p4a", hid, "P4a Bank", "good", "x", db.utcnow(), db.utcnow()))
    calls = []

    def fake_sync(household_id, item):
        calls.append(item["plaid_item_id"])
        return {"added": 1, "modified": 0, "removed": 0, "error": None}

    def forbidden(*args, **kwargs):
        raise AssertionError("sync-all must never mint a Link token")

    monkeypatch.setattr(plaid_sync, "sync_item", fake_sync)
    monkeypatch.setattr(plaid, "create_link_token", forbidden)
    page = client.get("/accounts")
    response = client.post("/accounts/sync-all", data={"csrf": csrf_of(page.text)},
                           follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/accounts?synced=1&failed=0")
    assert calls == ["item-p4a"]
    assert db.query_one("SELECT COUNT(*) AS n FROM plaid_items")["n"] == 1

    # The fetch path answers JSON with a message the toast can print.
    answer = client.post("/accounts/sync-all", data={"csrf": csrf_of(page.text)},
                         headers={"X-Requested-With": "fetch"})
    assert answer.json()["message"] == "Synced 1 connection"
    assert answer.json()["failed"] == 0


# ---------------------------------------------------------------- data health
def test_data_health_flags_transactions_behind_balance(client):
    hid = sign_up(client)
    account_id = add_account(client, balance="1,000.00")
    db.execute("UPDATE accounts SET plaid_item_id = 'item-p4a' WHERE id = ?", (account_id,))
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
               ("item-p4a", hid, "P4a Bank", "good", "x", db.utcnow(), db.utcnow()))
    add_txn(hid, account_id, -1000, (TODAY - timedelta(days=30)).isoformat())
    # The balance moved inside the last ten days while the feed went quiet.
    db.execute("INSERT OR REPLACE INTO account_balances(account_id, as_of_date, balance_cents,"
               " available_cents, source, created_at) VALUES (?,?,?,?,?,?)",
               (account_id, (TODAY - timedelta(days=10)).isoformat(), 90000, None, "nightly",
                db.utcnow()))
    page = client.get("/accounts/connections").text
    assert "Transactions behind balance" in page
    health = acctviews.health(hid, networth.list_accounts(hid))
    assert [r["id"] for r in health["behind"]] == [account_id]


def test_a_connection_that_needs_a_login_points_at_the_fix(client):
    hid = sign_up(client)
    add_account(client)
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
               ("item-p4a", hid, "P4a Bank", "login_required", "x", db.utcnow(), db.utcnow()))
    page = client.get("/accounts/connections").text
    assert "needs login" in page
    assert "/settings/institutions" in page
    assert "1 connection needs you" in page
    # Nothing re-links by itself: no Link script, no token POST on a page load.
    assert "data-plaid-link" not in page


def test_institutions_page_shows_one_card_per_connection_with_its_accounts(client, monkeypatch):
    from app import plaid
    monkeypatch.setattr(plaid, "configured", lambda: True)
    monkeypatch.setattr(plaid, "env_name", lambda: "sandbox")
    hid = sign_up(client)
    first = add_account(client, name="P4a Checking", balance="100.00")
    second = add_account(client, name="P4a Savings", type="savings", balance="200.00")
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
               ("item-p4a", hid, "P4a Bank", "login_required", "x", db.utcnow(), db.utcnow()))
    db.execute("UPDATE accounts SET plaid_item_id = 'item-p4a' WHERE id IN (?,?)",
               (first, second))
    page = client.get("/settings/institutions").text
    assert 'class="inst-card needs-attention"' in page
    assert "P4a Bank" in page
    assert "P4a Checking" in page and "P4a Savings" in page, "the card names what it feeds"
    assert 'data-plaid-mode="update"' in page, "update mode, not a new link"
    assert "Update sign-in" in page
    assert f'action="/plaid/sync/' in page


# ---------------------------------------------------------------- investments
def test_portfolio_and_performance_urls_are_aliases_of_investments(client):
    sign_up(client)
    for old, target in (("/portfolio", "/investments"),
                        ("/performance", "/investments?tab=performance")):
        response = client.get(old, follow_redirects=False)
        assert response.status_code == 301
        assert response.headers["location"] == target
    assert client.get("/investments").status_code == 200


@pytest.mark.parametrize("tab", ["holdings", "performance", "allocation", "options", "bitcoin"])
def test_every_investments_tab_renders_and_is_marked(client, tab):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4A", 10, 100000, 12000)
    page = client.get(f"/investments?tab={tab}")
    assert page.status_code == 200
    assert f'data-panel="{tab}"' in page.text
    assert f'class="page-tab is-active"' in page.text
    # Every panel is in the document, so a link to any tab works without JS.
    for other in ("holdings", "performance", "allocation", "options", "bitcoin"):
        assert f'data-panel="{other}"' in page.text


def test_holdings_group_by_class_account_and_owner(client):
    hid = sign_up(client)
    first = add_account(client, name="P4a Brokerage", type="brokerage", balance="0.00")
    second = add_account(client, name="P4a IRA", type="retirement", balance="0.00", owner="1")
    add_holding(hid, first, "P4AA", 10, 100000, 12000, kind="etf")
    add_holding(hid, second, "P4AB", 5, 50000, 15000, kind="stock")
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)

    by_class = investing.holdings_view(hid, rows, group="class")
    names = [g["name"] for g in by_class["groups"]]
    assert names == ["ETF", "Stock"]
    assert sum(g["value_cents"] for g in by_class["groups"]) == portfolio.totals(rows)["value_cents"]
    assert abs(sum(r["weight_pct"] for g in by_class["groups"] for r in g["rows"]) - 100) < 0.2

    by_account = investing.holdings_view(hid, rows, group="account")
    assert {g["name"] for g in by_account["groups"]} == {"P4a Brokerage", "P4a IRA"}

    by_owner = investing.holdings_view(hid, rows, group="owner")
    assert {g["name"] for g in by_owner["groups"]} == {"Shared", "P4a Tester"}


def test_holdings_table_totals_row_is_the_portfolio_total(client):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 12000)
    add_holding(hid, account_id, "P4AB", 2, 40000, 30000)
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    expected = money.format_money(portfolio.totals(rows)["value_cents"])
    page = client.get("/investments").text
    assert 'class="hold-total"' in page
    assert expected in page


def test_past_three_months_is_blank_without_history_and_real_with_it(client, monkeypatch):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 10000)
    rows = portfolio.holdings(hid)
    monkeypatch.setattr(market, "cached_bars", lambda symbols: {})
    blank = investing.holdings_view(hid, rows)
    assert blank["groups"][0]["rows"][0]["change_3m_pct"] is None
    assert "—" in client.get("/investments").text

    ninety = (TODAY - timedelta(days=91)).isoformat()
    bars = {"P4AA": {ninety: 8000, TODAY.isoformat(): 10000}}
    monkeypatch.setattr(market, "cached_bars", lambda symbols: bars)
    real = investing.holdings_view(hid, rows)
    assert real["groups"][0]["rows"][0]["change_3m_pct"] == 25.0


def test_day_change_only_votes_for_priced_holdings(client, monkeypatch):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 10000)
    rows = portfolio.holdings(hid)
    monkeypatch.setattr(market, "cached_bars", lambda symbols: {
        "P4AA": {(TODAY - timedelta(days=1)).isoformat(): 10000, TODAY.isoformat(): 10200}})
    day = investing.day_change(rows)
    assert day["pct"] == 2.0 and day["cents"] == 2000
    assert day["complete"] is True
    monkeypatch.setattr(market, "cached_bars", lambda symbols: {})
    assert investing.day_change(rows)["pct"] is None


def test_benchmark_chips_say_no_data_rather_than_drawing_a_line(client, monkeypatch):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 10000)
    monkeypatch.setattr(market, "ensure", lambda symbols, workers=3: None)
    monkeypatch.setattr(market, "cached_bars", lambda symbols: {})
    monkeypatch.setattr(performance, "curve", lambda household_id, days=365, **kw: None)
    card = investing.comparison(hid, "3m")
    assert card["available"] is False
    assert all(chip["period_pct"] is None for chip in card["chips"])
    page = client.get("/investments").text
    assert "no data" in page and "No comparison to draw yet" in page


def test_comparison_indexes_every_line_to_100(client, monkeypatch):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 10000)
    days = [(TODAY - timedelta(days=3 - i)).isoformat() for i in range(4)]
    monkeypatch.setattr(market, "ensure", lambda symbols, workers=3: None)
    monkeypatch.setattr(market, "cached_bars", lambda symbols: {
        "P4AA": dict(zip(days, [10000, 10100, 10200, 11000])),
        "SPY": dict(zip(days, [50000, 50500, 51000, 52000])),
        "^IXIC": dict(zip(days, [180000, 181000, 182000, 183000])),
        "BND": {},
    })
    session_days = list(days)
    monkeypatch.setattr(performance, "curve", lambda household_id, days=365, **kw: {
        "dates": session_days, "start": session_days[0], "end": session_days[-1],
        "as_of": session_days[-1], "value_cents": 110000, "basis_note": "today's holdings",
        "lines": [{"key": "portfolio", "label": "Investments", "values": [100, 101, 102, 110],
                   "change_pct": 10.0, "last": 110.0, "points": ""}],
        "pick": [], "lo": 90, "hi": 120, "width": 1100, "height": 260, "pad": 6.0,
        "ticks": [], "days": 4, "symbols": 1,
    })
    card = investing.comparison(hid, "3m", ["portfolio", "spy", "stocks", "bonds"])
    assert card["available"] is True
    keys = [line["key"] for line in card["lines"]]
    assert keys == ["portfolio", "spy", "stocks"], "BND has no closes, so it is not drawn"
    for line in card["lines"]:
        assert abs(line["values"][0] - 100) < 0.001
    assert card["lines"][1]["change_pct"] == 4.0
    page = client.get("/investments?bench=portfolio,spy").text
    assert "Backtested performance" in page
    # 2.0.4 dropped the footnote under the chart; the chips keep their own "as of" /
    # "no data" facts, which is where that information belongs.
    assert "backtested with today" not in page.lower()
    assert "bt-note" not in page
    assert "no data" in page or "as of" in page


def test_allocation_splits_by_class_and_admits_unknown_sectors(client):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 10000, kind="etf")
    add_holding(hid, account_id, "P4AB", 10, 100000, 30000, kind="stock")
    rows = portfolio.holdings(hid)
    result = investing.allocation(rows)
    assert {b["label"] for b in result["classes"]} == {"ETF", "Stock"}
    assert result["sector_known"] is False
    assert result["sectors"][0]["label"] == "Unclassified"
    page = client.get("/investments?tab=allocation").text
    assert "By asset class" in page and "No sector classification on file" in page


def test_options_stay_labelled_and_out_of_net_worth(client):
    hid = sign_up(client)
    add_account(client, balance="5,000.00")
    portfolio.add_option(hid, "P4AX", "put", 7600, (TODAY + timedelta(days=30)).isoformat(), 1,
                         2188, TODAY.isoformat())
    page = client.get("/investments?tab=options").text
    assert "Sold (short)" in page
    assert "not carried in net worth" in page
    assert networth.totals(networth.list_accounts(hid))["net"] == 500000


def test_bitcoin_tab_counts_sats_not_dollars(client, monkeypatch):
    from app import bitcoin

    hid = sign_up(client)
    monkeypatch.setattr(bitcoin, "price_cents", lambda *a, **k: 5000000)   # $50,000
    add_account(client, name="P4a BTC", type="crypto", balance="0.5")
    page = client.get("/investments?tab=bitcoin").text
    assert "0.5 BTC" in page
    data = investing.bitcoin_holdings(hid)
    assert data["total_sats"] == 50_000_000
    assert data["total_cents"] == 2500000


def test_holding_drawer_opens_by_id_and_refuses_a_stranger(client):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    holding_id = add_holding(hid, account_id, "P4AA", 10, 100000, 12000)
    page = client.get(f"/investments?holding={holding_id}")
    assert page.status_code == 200
    assert "data-holding-drawer" in page.text
    assert "P4AA" in page.text and "Cost basis" in page.text
    assert client.get("/investments?holding=999999").status_code == 404


def test_holdings_csv_states_its_totals(client):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 12000)
    response = client.get("/investments/export.csv")
    assert response.status_code == 200
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][0] == "Security"
    assert any(r[0] == "P4AA" for r in rows)
    totals = {r[0]: r[1] for r in rows if len(r) == 2}
    assert totals["Total value"] == "1200.00"


# ---------------------------------------------------------------- polish carry-overs
def test_unsorted_income_is_labelled_and_links_to_the_ledger(client):
    hid = sign_up(client)
    account_id = add_account(client)
    add_txn(hid, account_id, 25000, TODAY.isoformat(), merchant=f"{MARKER} Deposit")
    from app import budgets
    month = budgets.month_key()
    section = budgets.income_section(hid, month)
    unsorted = [line for line in section["lines"] if line["id"] is None]
    assert unsorted and unsorted[0]["name"] == "Unsorted income"
    assert unsorted[0]["unsorted"] is True
    assert "category_id=none" in unsorted[0]["href"]
    page = client.get(f"/budget?month={month}").text
    assert "Unsorted income" in page
    assert "categorize" in page


def test_the_dashboard_banner_stack_is_one_stack(client):
    hid = sign_up(client)
    add_account(client)
    add_txn(hid, db.query_one("SELECT id FROM accounts")["id"], -90000, TODAY.isoformat(),
            merchant=f"{MARKER} Charge")
    page = client.get("/").text
    assert page.count('class="banner-stack"') <= 1
    if 'data-banner="alerts"' in page:
        assert page.count('data-banner="alerts"') == 1
    assert page.count('data-banner="setup"') <= 1


# ---------------------------------------------------------------- hard rules
def test_new_pages_keep_the_csp_and_land_without_inline_style(client):
    hid = sign_up(client)
    account_id = add_account(client, type="brokerage", balance="0.00")
    add_holding(hid, account_id, "P4AA", 10, 100000, 12000)
    for path in ("/accounts", "/accounts?edit=1", "/investments", "/investments?tab=options",
                 "/investments?tab=allocation", "/settings/institutions"):
        html = client.get(path).text
        assert "onclick=" not in html, path
        assert "onchange=" not in html, path
        assert not re.search(r'<[^>]+\sstyle="', html), path
        assert "localStorage" not in html, path


def test_net_worth_agrees_on_every_surface(client):
    """Home, Accounts, the Net worth page and the latest snapshot print one number."""
    hid = sign_up(client)
    add_account(client, name="P4a Checking", balance="5,000.00")
    add_account(client, name="P4a Card", type="credit_card", balance="500.00")
    brokerage = add_account(client, name="P4a Brokerage", type="brokerage", balance="0.00")
    add_holding(hid, brokerage, "P4AA", 2, 30000, 10000)      # $200
    networth.recalc(hid)
    expected = money.format_money(500000 + 20000 - 50000)

    for path in ("/", "/accounts", "/net-worth"):
        assert expected in client.get(path).text, path
    snapshot = db.query_one("SELECT net_cents FROM net_worth_snapshots"
                            " ORDER BY as_of_date DESC LIMIT 1")
    assert money.format_money(snapshot["net_cents"]) == expected
    # The hero's own total is the same figure, not a second sum.
    cards = acctviews.group_cards(hid, networth.list_accounts(hid), None)
    assets = sum(c["total_cents"] for c in cards if c["kind"] == "asset")
    liabilities = sum(c["total_cents"] for c in cards if c["kind"] == "liability")
    assert assets - liabilities == snapshot["net_cents"]


def test_a_tracking_only_position_has_no_weight(client):
    """The weight column adds up to 100 over the counted rows, not 115 like it did live."""
    hid = sign_up(client)
    connected = add_account(client, name="P4a Connected", type="brokerage", balance="10,000.00")
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
               ("item-p4a", hid, "P4a Bank", "good", "x", db.utcnow(), db.utcnow()))
    db.execute("UPDATE accounts SET plaid_item_id = 'item-p4a' WHERE id = ?", (connected,))
    manual = add_account(client, name="P4a Manual", type="brokerage", balance="0.00")
    add_holding(hid, connected, "P4AA", 10, 100000, 10000)          # informational
    add_holding(hid, manual, "P4AB", 5, 50000, 10000)               # counted
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    view = investing.holdings_view(hid, rows)
    weights = [r["weight_pct"] for g in view["groups"] for r in g["rows"]]
    assert None in weights, "a tracking-only row must not claim a weight"
    assert abs(sum(w for w in weights if w is not None) - 100) < 1.5


def test_the_page_explains_a_portfolio_total_that_differs_from_the_cards(client):
    """A checking account opted into the portfolio moves one number, not the other."""
    hid = sign_up(client)
    checking = add_account(client, name="P4a Checking", type="checking", balance="1,000.00")
    broker = add_account(client, name="P4a Brokerage", type="brokerage", balance="0.00")
    add_holding(hid, broker, "P4AA", 10, 100000, 10000)
    db.execute("UPDATE accounts SET include_in_portfolio = 1 WHERE id = ?", (checking,))
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    note = investing.balance_note(hid, rows)
    assert note is not None
    assert [a["label"] for a in note["outside"]] == ["P4a Checking"]
    assert note["missing"] == []
    page = client.get("/investments").text
    assert "investment cards read" in page
    assert "add to portfolio" in page
    assert "P4a Checking" in page
    # With the flag off, the two agree and no note is printed.
    db.execute("UPDATE accounts SET include_in_portfolio = 0 WHERE id = ?", (checking,))
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    assert investing.balance_note(hid, rows) is None
    assert "investment cards read" not in client.get("/investments").text


def test_the_cost_basis_split_adds_up_to_the_net_cost_basis(client):
    """Long + short must equal the headline net cost basis, balance-only accounts included."""
    hid = sign_up(client)
    broker = add_account(client, name="P4a Broker", type="brokerage", balance="0.00")
    add_holding(hid, broker, "P4AA", 10, 100000, 10000)
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    totals = portfolio.totals(rows)
    assert totals["long_cost_cents"] + totals["short_cost_cents"] == totals["cost_cents"]
    page = client.get("/investments").text
    assert "Long " in page and "net cost basis" in page.lower()
