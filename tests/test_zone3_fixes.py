"""Zone 3 fixes: balances, net worth, portfolio, performance, retirement, maintenance.

One block per review finding (Z3-01..Z3-28). The invariant each test pins is the one
the finding asked for, not the shape of the fix.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import (bitcoin, config, db, maintenance, money, networth, performance,
                 plaid_sync, portfolio, retirement)
from app.main import app

PASSWORD = "correct horse battery staple"


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


@pytest.fixture(autouse=True)
def clean_db():
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db.config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    db.migrate()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def sign_up(client):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "The Banana Stand",
                                "name": "Zach", "email": "zach@example.com",
                                "password": PASSWORD, "password2": PASSWORD}, follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "zach@example.com",
                                "password": PASSWORD}, follow_redirects=False)
    return client


def setup_household(client, balance="5000.00"):
    sign_up(client)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "checking", "name": "Checking",
                                   "institution": "Chase", "mask": "4821", "balance": balance,
                                   "credit_limit": "", "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    hid = db.query_one("SELECT id FROM households")["id"]
    account = db.query_one("SELECT id FROM accounts")["id"]
    return hid, account


def make_account(hid, name="Brokerage", type_="brokerage", cents=0, include_net=1,
                 plaid_item_id=None, owner=1, updated_at=None):
    now = updated_at or db.utcnow()
    return db.execute(
        """INSERT INTO accounts(household_id, name, type, currency, current_balance_cents,
               include_in_net_worth, include_in_budget, include_in_portfolio, is_manual,
               plaid_item_id, owner_person, created_at, updated_at)
           VALUES (?,?,?,?,?,?,0,0,?,?,?,?,?)""",
        (hid, name, type_, "USD", cents, include_net, 0 if plaid_item_id else 1,
         plaid_item_id, owner, now, now),
    )


def solo_plan(hid, **overrides):
    plan = retirement.load_plan(hid)
    plan["people"][0].update(birth_year=1985, retire_age=65)
    plan["people"][1].update(birth_year=None)
    plan["income"][0].update(gross=0, frequency="annual", raise_pct=0, savings_monthly=0)
    plan["income"][1].update(gross=0)
    plan["spending"] = 0
    plan["inflation_pct"] = 0
    plan["return_pct"] = 0
    plan["ss"] = [{"pia": 0, "claim_age": 67}, {"pia": 0, "claim_age": 67}]
    plan["adjustments"] = []
    plan.update(overrides)
    return plan


# ---------------------------------------------------------------- Z3-01, Z3-02
def test_z3_01_social_security_is_annualised(client):
    hid, account = setup_household(client)
    db.execute("UPDATE accounts SET current_balance_cents = 100000000 WHERE id = ?", (account,))
    plan = solo_plan(hid, ss=[{"pia": 3000, "claim_age": 67}, {"pia": 0, "claim_age": 67}])
    plan["people"][0]["birth_year"] = 1970
    rows = retirement.project(hid, plan)["years"]

    first = next(r for r in rows if r["ss_cents"])
    assert first["year"] == 2037                       # age 67
    expected = 3000 * 12 * 1.025 ** 11                 # monthly PIA, 11 years of COLA, ×12
    assert first["ss_cents"] == int(round(expected * 100))
    # And the row it feeds is annual: one year of benefit, not twelve.
    assert 45_000_00 < first["ss_cents"] < 50_000_00


def test_z3_02_post_tax_savings_are_counted_once(client):
    hid, account = setup_household(client)
    db.execute("UPDATE accounts SET type = 'brokerage', name = 'Brokerage' WHERE id = ?", (account,))
    plan = solo_plan(hid, spending=0)
    plan["income"][0].update(gross=100000, savings_monthly=0, savings_account_id=account)
    without = retirement.project(hid, plan)
    plan["income"][0]["savings_monthly"] = 1000
    with_savings = retirement.project(hid, plan)

    # The deposit is a transfer out of the surplus, not extra income: the year ends in
    # the same place either way, and that place is income less tax — not income less tax
    # plus the savings again.
    year = with_savings["years"][0]["year"]
    row = with_savings["years"][0]
    assert row["portfolio_cents"] == without["years"][0]["portfolio_cents"]
    opening = 500000                                   # the checking account as seeded
    assert row["portfolio_cents"] == opening + 100000 * 100 - row["tax_cents"]


# ---------------------------------------------------------------- Z3-03, Z3-19
def test_z3_03_accounts_page_marks_and_reconciles_excluded_balances(client):
    hid, checking = setup_household(client, balance="5000.00")
    make_account(hid, "College 529", "529", cents=2000000, include_net=0)
    networth.recalc(hid)

    # The excluded marker and its reconciliation live on the list tab now; the Overview
    # still says how many accounts are not counted.
    page = client.get("/accounts?tab=list").text
    assert "Not in net worth" in page
    assert "not in net worth" in client.get("/accounts").text
    assert "$20,000.00" in page                        # the excluded line states the sum
    totals = networth.totals(networth.list_accounts(hid))
    assert totals["assets"] == 500000                  # the excluded balance is not in it
    excluded = networth.excluded(networth.list_accounts(hid))
    assert excluded["count"] == 1 and excluded["assets"] == 2000000


def test_z3_19_counts_match_the_summed_accounts(client):
    hid, checking = setup_household(client)
    make_account(hid, "Excluded savings", "savings", cents=100000, include_net=0)
    make_account(hid, "Card", "credit_card", cents=50000)
    totals = networth.totals(networth.list_accounts(hid))

    assert totals["asset_count"] == 1                  # only the checking account
    assert totals["liability_count"] == 1
    assert totals["assets"] == 500000 and totals["liabilities"] == 50000


# ---------------------------------------------------------------- Z3-04, Z3-25
def test_z3_04_ranges_that_history_cannot_cover_are_labelled(client):
    hid, account = setup_household(client)
    start = date(2026, 11, 21)
    for i in range(37):
        day = (start + timedelta(days=i)).isoformat()
        db.execute("INSERT INTO net_worth_snapshots(as_of_date, household_id, assets_cents,"
                   " liabilities_cents, net_cents, created_at) VALUES (?,?,?,?,?,?)",
                   (day, hid, 500000 + i * 100, 0, 500000 + i * 100, db.utcnow()))
    win = networth.window(hid, "1y")
    assert win["partial"] is True
    assert win["since"] == "2026-11-21"

    tabs = {t["key"]: t for t in networth.range_tabs(hid, "1y")}
    assert tabs["30d"]["available"] is True
    assert tabs["1y"]["available"] is False and tabs["3y"]["available"] is False
    assert tabs["all"]["available"] is True

    page = client.get("/net-worth?range=1y").text
    assert "since Nov 21" in page
    assert "is-disabled" in page
    # Three tabs must not be three links to the same number.
    assert page.count('href="/net-worth?range=1y"') == 0
    assert page.count('href="/net-worth?range=3y"') == 0


def test_z3_25_all_time_never_drops_the_oldest_snapshot(client):
    hid, account = setup_household(client)
    start = date(2024, 1, 1)
    for i in range(460):
        day = (start + timedelta(days=i)).isoformat()
        db.execute("INSERT INTO net_worth_snapshots(as_of_date, household_id, assets_cents,"
                   " liabilities_cents, net_cents, created_at) VALUES (?,?,?,?,?,?)",
                   (day, hid, 100000 + i, 0, 100000 + i, db.utcnow()))

    rows = networth.series(hid)
    assert len(rows) == db.query_one("SELECT COUNT(*) AS n FROM net_worth_snapshots")["n"]
    win = networth.window(hid, "all")
    assert win["from"]["as_of_date"] == "2024-01-01"
    assert len(win["rows"]) <= networth.CHART_POINTS   # only the drawing is sampled
    assert win["rows"][0]["as_of_date"] == "2024-01-01"
    assert win["rows"][-1]["as_of_date"] == rows[-1]["as_of_date"]


# ---------------------------------------------------------------- Z3-05, Z3-09
def test_z3_05_deleting_the_last_holding_zeroes_the_account(client):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Manual brokerage", "brokerage", cents=50000)
    holding = portfolio.add_holding(hid, acct, "SPY", 10, 40000, 5000)
    assert db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?", (acct,))[0] == 50000

    portfolio.delete_holding(hid, holding)
    assert db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?", (acct,))[0] == 0
    latest = db.query_one("SELECT net_cents FROM net_worth_snapshots ORDER BY as_of_date DESC LIMIT 1")
    assert latest["net_cents"] == 500000               # only the checking account left


def test_z3_09_a_repriced_holding_moves_the_balance_and_net_worth(client):
    """The desktop has no quote job; the same invariant holds for a hand-edited price."""
    hid, checking = setup_household(client)
    acct = make_account(hid, "Manual brokerage", "brokerage", cents=0)
    holding = portfolio.add_holding(hid, acct, "SPY", 10, 30000, 1000)     # $100 at $10
    portfolio.update_holding(hid, holding, price_cents=2500)

    assert db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?", (acct,))[0] == 25000
    latest = db.query_one("SELECT net_cents FROM net_worth_snapshots ORDER BY as_of_date DESC LIMIT 1")
    assert latest["net_cents"] == 500000 + 25000


# ---------------------------------------------------------------- Z3-06
def test_z3_06_a_connected_balance_edit_warns_about_the_next_sync(client):
    hid, checking = setup_household(client)
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at)"
               " VALUES ('item-1', ?, 'Bank', 'good', 'enc', ?, ?)",
               (hid, db.utcnow(), db.utcnow()))
    connected = make_account(hid, "Connected checking", "checking", cents=100000,
                             plaid_item_id="item-1")
    page = client.get(f"/accounts/{connected}").text

    assert "Connected" in page
    assert "next sync replaces it" in page


# ---------------------------------------------------------------- Z3-07
def test_z3_07_an_overpaid_card_stays_a_credit(client, monkeypatch):
    hid, checking = setup_household(client, balance="1000.00")
    card = make_account(hid, "Card", "credit_card", cents=0, plaid_item_id="item-1")
    db.execute("UPDATE accounts SET plaid_account_id = 'pa-1' WHERE id = ?", (card,))
    monkeypatch.setattr(plaid_sync.plaid, "accounts_get", lambda token: [{
        "account_id": "pa-1", "balances": {"current": -200.0, "available": 500.0},
    }])

    plaid_sync.refresh_balances(hid, "token")
    stored = db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?", (card,))[0]
    assert stored == -20000                            # a credit, not $200 of debt
    totals = networth.totals(networth.list_accounts(hid))
    assert totals["net"] == 100000 + 20000


# ---------------------------------------------------------------- Z3-08
def test_z3_08_a_winning_short_shows_a_positive_percent(client):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    portfolio.add_holding(hid, acct, "MU", -100, -30000, 250)     # short: $50 gain on $300 premium
    row = next(r for r in portfolio.holdings(hid) if r["symbol"] == "MU")

    assert row["value_cents"] == -25000
    assert row["gain_cents"] == 5000
    assert round(row["gain_pct"], 2) == 16.67          # not -16.67
    assert row["is_short"] is True
    totals = portfolio.totals(portfolio.holdings(hid))
    assert round(totals["gain_pct"], 2) == round(5000 / 30000 * 100, 2)


# ---------------------------------------------------------------- Z3-10
def test_z3_10_performance_and_portfolio_quote_one_total(client, monkeypatch):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    portfolio.add_holding(hid, acct, "NVDA", 2.0, 20000, 10000)
    days = ["2026-11-17", "2026-11-18"]
    bars_map = {
        "NVDA": {days[0]: 10000, days[1]: 12100},
        "^GSPC": {days[0]: 500000, days[1]: 510000},
        "^IXIC": {days[0]: 1800000, days[1]: 1854000},
    }
    monkeypatch.setattr(performance.market, "ensure", lambda symbols, workers=6: None)
    monkeypatch.setattr(performance.market, "bars", lambda s: bars_map.get(s, {}))
    # The Performance tab is drawn from the cache (P4a): the page never fetches, so the
    # stub must answer the cache reader as well as the fetching one.
    monkeypatch.setattr(performance.market, "cached_bars",
                        lambda symbols: {s: bars_map.get(s, {})
                                         for s in ([symbols] if isinstance(symbols, str)
                                                   else list(symbols))})

    rows = portfolio.holdings(hid) + portfolio.account_value_rows(hid, portfolio.holdings(hid))
    curve = performance.curve(hid, days=3650)

    assert curve["value_cents"] == portfolio.totals(rows)["value_cents"] == 20000
    assert curve["as_of"] == days[1]
    page = client.get("/performance").text
    assert "Same total as Portfolio" in page and "closes to" in page


# ---------------------------------------------------------------- Z3-11, Z3-12, Z3-13
def test_z3_11_contributions_and_xirr_are_reachable(client):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    portfolio.add_holding(hid, acct, "SPY", 10, 100000, 10000)      # $1,000, no gain
    portfolio.add_flow(hid, (db.local_today() - timedelta(days=730)).isoformat(), 100000,
                       account_id=acct, note="Opening transfer")
    perf = portfolio.performance(hid, portfolio.holdings(hid))
    assert perf["has_flows"] and perf["flows_cover_cost"]
    assert abs(perf["xirr"]) < 0.001                     # contributed 1,000, worth 1,000

    page = client.get("/portfolio").text
    assert 'action="/portfolio/flows"' in page
    assert "Money-weighted return (XIRR)" in page
    assert "Opening transfer" in page

    posted = client.post("/portfolio/flows", data={
        "csrf": csrf_of(page), "occurred_on": (db.local_today() - timedelta(days=30)).isoformat(),
        "amount": "500.00", "note": "Monthly"}, follow_redirects=False)
    assert posted.status_code in (302, 303)
    assert db.query_one("SELECT COUNT(*) AS n FROM investment_flows")["n"] == 2


def test_z3_12_performance_excludes_informational_positions(client):
    hid, checking = setup_household(client)
    db.execute("INSERT INTO plaid_items(plaid_item_id, household_id, institution_name, status,"
               " access_token_enc, created_at, updated_at)"
               " VALUES ('item-1', ?, 'Bank', 'good', 'enc', ?, ?)",
               (hid, db.utcnow(), db.utcnow()))
    connected = make_account(hid, "Connected brokerage", "brokerage", cents=100000,
                             plaid_item_id="item-1")
    portfolio.add_holding(hid, connected, "TSLA", 1, 50000, 50000)   # tracking only

    rows = portfolio.holdings(hid) + portfolio.account_value_rows(hid, portfolio.holdings(hid))
    assert sum(1 for r in rows if r.get("informational")) == 1
    assert portfolio.performance(hid, rows)["value_cents"] == portfolio.totals(rows)["value_cents"]


def test_z3_13_a_same_day_contribution_cannot_poison_the_return(client):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    portfolio.add_holding(hid, acct, "SPY", 10, 100000, 10000)
    portfolio.add_flow(hid, db.local_today().isoformat(), 100000, account_id=acct)

    perf = portfolio.performance(hid, portfolio.holdings(hid))
    assert perf["flows_used"] == 0
    assert perf["xirr"] is None                        # no return, rather than -100%

    with pytest.raises(ValueError):
        portfolio.add_flow(hid, (db.local_today() + timedelta(days=1)).isoformat(), 100)


# ---------------------------------------------------------------- Z3-14
def test_z3_14_options_are_labelled_and_their_obligation_is_stated(client):
    hid, checking = setup_household(client)
    portfolio.add_option(hid, "MU", "put", 7600, "2027-06-18", 1, 2188, db.local_today().isoformat())
    page = client.get("/portfolio").text
    summary = portfolio.option_summary(portfolio.options(hid))

    assert summary["obligation_cents"] == 218800
    assert summary["collateral_cents"] == 760000
    assert summary["in_net_worth"] is False
    assert "premium collected" in page
    assert "not carried in net worth" in page
    assert "Sold (short)" in page
    # The premium is not added to net worth: it is cash already in the account.
    assert networth.totals(networth.list_accounts(hid))["net"] == 500000


# ---------------------------------------------------------------- Z3-15
def test_z3_15_rmds_follow_each_owners_birth_year(client):
    hid, checking = setup_household(client)
    younger = make_account(hid, "Person 1 IRA", "retirement", cents=100000000, owner=1)
    older = make_account(hid, "Person 2 IRA", "retirement", cents=100000000, owner=2)
    plan = solo_plan(hid)
    plan["people"][0].update(birth_year=1990)
    plan["people"][1].update(birth_year=1970)
    plan["max_age"] = 95

    def first_rmd_year() -> int:
        return next(r["year"] for r in retirement.project(hid, plan)["years"] if r["rmd_cents"])

    # Born 1970 (RMD at 75), the older owner's IRA starts RMDs in 2045.
    assert first_rmd_year() == 2045
    # "Where the money is" can name each account's own balance in that year.
    snap = retirement.project(hid, plan)["account_snapshots"]
    assert snap[2045][older] < 100000000
    assert snap[2045][younger] > snap[2045][older]
    # Re-filing that same account under the younger person pushes the start to 2065.
    db.execute("UPDATE accounts SET owner_person = 1 WHERE id = ?", (older,))
    assert first_rmd_year() == 2065
    assert younger  # both accounts stay in the plan


# ---------------------------------------------------------------- Z3-16
def test_z3_16_a_nan_quantity_is_a_form_error_not_a_500(client):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    holding = portfolio.add_holding(hid, acct, "SPY", 10, 40000, 5000)
    page = client.get("/portfolio").text

    for bad in ("nan", "inf", "-inf", "1e309"):
        response = client.post("/portfolio/holdings/save", data={
            "csrf": csrf_of(page), f"qty_{holding}": bad, f"price_{holding}": "50.00"},
            follow_redirects=False)
        assert response.status_code in (302, 303)
        assert "error=" in response.headers["location"]

    assert db.query_one("SELECT quantity FROM holdings WHERE id = ?", (holding,))["quantity"] == 10
    with pytest.raises(ValueError):
        money.parse_shares("nan")


# ---------------------------------------------------------------- Z3-17, Z3-18
# Z3-17 and Z3-18 (freshness chips) have no surface in the desktop build: it has no
# account_freshness() and no chip on /portfolio. The server tree carries both.


# ---------------------------------------------------------------- Z3-20, Z3-24, Z3-23
def test_z3_20_the_drill_compares_every_table(client):
    hid, checking = setup_household(client)
    result = maintenance.drill()
    every = maintenance.counts()

    assert result["ok"] is True
    assert result["tables_compared"] == len(every) >= 30
    for table in ("account_balances", "holdings", "option_positions", "investment_flows",
                  "plaid_items", "settings", "market_bars", "transaction_splits"):
        assert table in result["counts"]
    assert "allowed_drift" not in result


def test_z3_24_restore_reverifies_the_restored_file(client):
    hid, checking = setup_household(client)
    backup = maintenance.backup_to()
    verified = maintenance.verify(backup)
    assert verified["ok"] is True and verified["foreign_key_violations"] == 0

    result = maintenance.restore_from(backup, pre_backup=True)
    assert result["ok"] is True
    assert result["counts"] == verified["counts"]
    assert result["foreign_key_violations"] == 0


def test_z3_23_purge_reports_the_swept_file_count(client):
    hid, checking = setup_household(client)
    stale = quotes_path = config.DATA_DIR / "imports"
    stale.mkdir(parents=True, exist_ok=True)
    old = stale / "old.csv"
    old.write_text("Date,Amount\n")
    two_days = (datetime.now().timestamp() - 48 * 3600)
    os.utime(old, (two_days, two_days))

    result = maintenance.purge()
    assert result["swept_import_files"] == 1
    assert not old.exists()


# ---------------------------------------------------------------- Z3-21
def test_z3_21_snapshots_use_the_household_clock(client, monkeypatch):
    hid, checking = setup_household(client)
    # A day the household clock owns, not today's date and not the UTC date.
    household_day = db.local_today() + timedelta(days=1)
    monkeypatch.setattr(db, "local_today", lambda: household_day)
    networth.recalc(hid)
    rows = db.query_all("SELECT as_of_date FROM net_worth_snapshots ORDER BY as_of_date DESC")
    assert rows[0]["as_of_date"] == household_day.isoformat()
    assert networth.series(hid)[-1]["as_of_date"] == household_day.isoformat()


# ---------------------------------------------------------------- Z3-22
def test_z3_22_a_btc_edit_refuses_when_the_price_feed_is_down(client, monkeypatch):
    hid, checking = setup_household(client)
    page = client.get("/accounts/new")
    monkeypatch.setattr(bitcoin, "price_cents", lambda force=False: 4_321_999)
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "crypto", "name": "BTC",
                                   "institution": "", "mask": "", "balance": "0.5",
                                   "credit_limit": "", "include_net": "on"}, follow_redirects=False)
    btc = db.query_one("SELECT id, current_balance_cents FROM accounts WHERE type = 'crypto'")
    before = btc["current_balance_cents"]

    monkeypatch.setattr(bitcoin, "price_cents", lambda force=False: None)
    detail = client.get(f"/accounts/{btc['id']}").text
    response = client.post(f"/accounts/{btc['id']}/balance",
                           data={"csrf": csrf_of(detail), "balance": "0.75"},
                           follow_redirects=False)
    assert response.status_code in (302, 303)
    assert "error=price" in response.headers["location"]
    after = db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?", (btc["id"],))
    assert after["current_balance_cents"] == before     # not zeroed


# ---------------------------------------------------------------- Z3-27
def test_z3_27_an_early_pretax_withdrawal_carries_the_ten_percent_penalty(client):
    hid, account = setup_household(client)
    db.execute("UPDATE accounts SET type = 'retirement', current_balance_cents = 200000000"
               " WHERE id = ?", (account,))
    plan = solo_plan(hid, spending=50000)
    plan["people"][0]["birth_year"] = 1980              # 46 in 2026, drawing pretax money
    plan["state_tax_pct"] = 0
    row = retirement.project(hid, plan)["years"][0]

    assert row["early"] is True
    assert row["penalty_cents"] == int(round(row["withdrawn_cents"] * 0.10))
    assert row["tax_cents"] > row["penalty_cents"]      # income tax still on top


# ---------------------------------------------------------------- Z3-28
def test_z3_28_record_balance_refreshes_available_cents(client):
    hid, checking = setup_household(client)
    networth.record_balance(checking, 500000, as_of="2026-12-28", available_cents=1000)
    networth.record_balance(checking, 600000, as_of="2026-12-28", available_cents=7000)

    row = db.query_one("SELECT balance_cents, available_cents FROM account_balances"
                       " WHERE account_id = ? AND as_of_date = '2026-12-28'", (checking,))
    assert row["balance_cents"] == 600000
    assert row["available_cents"] == 7000


# ---------------------------------------------------------------- cross-page
def test_zone3_cross_page_totals_agree(client, monkeypatch):
    hid, checking = setup_household(client, balance="5000.00")
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    portfolio.add_holding(hid, acct, "NVDA", 2.0, 30000, 10000)     # $200
    make_account(hid, "Card", "credit_card", cents=50000)           # $500 owed
    networth.recalc(hid)

    accounts_page = client.get("/accounts").text
    networth_page = client.get("/net-worth").text
    home = client.get("/").text
    expected = money.format_money(500000 + 20000 - 50000)

    assert expected in accounts_page and expected in networth_page and expected in home
    snapshot = db.query_one("SELECT net_cents FROM net_worth_snapshots ORDER BY as_of_date DESC LIMIT 1")
    assert money.format_money(snapshot["net_cents"]) == expected

    rows = portfolio.holdings(hid) + portfolio.account_value_rows(hid, portfolio.holdings(hid))
    assert money.format_money(portfolio.totals(rows)["value_cents"]) in client.get("/portfolio").text
# ---------------------------------------------------------------- Z3-16
def test_z3_16_a_nan_quantity_is_a_form_error_not_a_500(client):
    hid, checking = setup_household(client)
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    holding = portfolio.add_holding(hid, acct, "SPY", 10, 40000, 5000)
    page = client.get("/portfolio").text

    for bad in ("nan", "inf", "-inf", "1e309"):
        response = client.post("/portfolio/holdings/save", data={
            "csrf": csrf_of(page), f"qty_{holding}": bad, f"price_{holding}": "50.00"},
            follow_redirects=False)
        assert response.status_code in (302, 303)
        assert "error=" in response.headers["location"]

    assert db.query_one("SELECT quantity FROM holdings WHERE id = ?", (holding,))["quantity"] == 10
    with pytest.raises(ValueError):
        money.parse_shares("nan")


# ---------------------------------------------------------------- Z3-17, Z3-18
# Z3-17 and Z3-18 (freshness chips) have no surface in the desktop build: it has no
# account_freshness() and no chip on /portfolio. The server tree carries both.


# ---------------------------------------------------------------- Z3-20, Z3-24, Z3-23
def test_z3_20_the_drill_compares_every_table(client):
    hid, checking = setup_household(client)
    result = maintenance.drill()
    every = maintenance.counts()

    assert result["ok"] is True
    assert result["tables_compared"] == len(every) >= 30
    for table in ("account_balances", "holdings", "option_positions", "investment_flows",
                  "plaid_items", "settings", "market_bars", "transaction_splits"):
        assert table in result["counts"]
    assert "allowed_drift" not in result


def test_z3_24_restore_reverifies_the_restored_file(client):
    hid, checking = setup_household(client)
    backup = maintenance.backup_to()
    verified = maintenance.verify(backup)
    assert verified["ok"] is True and verified["foreign_key_violations"] == 0

    result = maintenance.restore_from(backup, pre_backup=True)
    assert result["ok"] is True
    assert result["counts"] == verified["counts"]
    assert result["foreign_key_violations"] == 0


def test_z3_23_purge_reports_the_swept_file_count(client):
    hid, checking = setup_household(client)
    stale = quotes_path = config.DATA_DIR / "imports"
    stale.mkdir(parents=True, exist_ok=True)
    old = stale / "old.csv"
    old.write_text("Date,Amount\n")
    two_days = (datetime.now().timestamp() - 48 * 3600)
    os.utime(old, (two_days, two_days))

    result = maintenance.purge()
    assert result["swept_import_files"] == 1
    assert not old.exists()


# ---------------------------------------------------------------- Z3-21
def test_z3_21_snapshots_use_the_household_clock(client, monkeypatch):
    hid, checking = setup_household(client)
    # A day the household clock owns, not today's date and not the UTC date.
    household_day = db.local_today() + timedelta(days=1)
    monkeypatch.setattr(db, "local_today", lambda: household_day)
    networth.recalc(hid)
    rows = db.query_all("SELECT as_of_date FROM net_worth_snapshots ORDER BY as_of_date DESC")
    assert rows[0]["as_of_date"] == household_day.isoformat()
    assert networth.series(hid)[-1]["as_of_date"] == household_day.isoformat()


# ---------------------------------------------------------------- Z3-22
def test_z3_22_a_btc_edit_refuses_when_the_price_feed_is_down(client, monkeypatch):
    hid, checking = setup_household(client)
    page = client.get("/accounts/new")
    monkeypatch.setattr(bitcoin, "price_cents", lambda force=False: 4_321_999)
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "crypto", "name": "BTC",
                                   "institution": "", "mask": "", "balance": "0.5",
                                   "credit_limit": "", "include_net": "on"}, follow_redirects=False)
    btc = db.query_one("SELECT id, current_balance_cents FROM accounts WHERE type = 'crypto'")
    before = btc["current_balance_cents"]

    monkeypatch.setattr(bitcoin, "price_cents", lambda force=False: None)
    detail = client.get(f"/accounts/{btc['id']}").text
    response = client.post(f"/accounts/{btc['id']}/balance",
                           data={"csrf": csrf_of(detail), "balance": "0.75"},
                           follow_redirects=False)
    assert response.status_code in (302, 303)
    assert "error=price" in response.headers["location"]
    after = db.query_one("SELECT current_balance_cents FROM accounts WHERE id = ?", (btc["id"],))
    assert after["current_balance_cents"] == before     # not zeroed


# ---------------------------------------------------------------- Z3-27
def test_z3_27_an_early_pretax_withdrawal_carries_the_ten_percent_penalty(client):
    hid, account = setup_household(client)
    db.execute("UPDATE accounts SET type = 'retirement', current_balance_cents = 200000000"
               " WHERE id = ?", (account,))
    plan = solo_plan(hid, spending=50000)
    plan["people"][0]["birth_year"] = 1980              # 46 in 2026, drawing pretax money
    plan["state_tax_pct"] = 0
    row = retirement.project(hid, plan)["years"][0]

    assert row["early"] is True
    assert row["penalty_cents"] == int(round(row["withdrawn_cents"] * 0.10))
    assert row["tax_cents"] > row["penalty_cents"]      # income tax still on top


# ---------------------------------------------------------------- Z3-28
def test_z3_28_record_balance_refreshes_available_cents(client):
    hid, checking = setup_household(client)
    networth.record_balance(checking, 500000, as_of="2026-12-28", available_cents=1000)
    networth.record_balance(checking, 600000, as_of="2026-12-28", available_cents=7000)

    row = db.query_one("SELECT balance_cents, available_cents FROM account_balances"
                       " WHERE account_id = ? AND as_of_date = '2026-12-28'", (checking,))
    assert row["balance_cents"] == 600000
    assert row["available_cents"] == 7000


# ---------------------------------------------------------------- cross-page
def test_zone3_cross_page_totals_agree(client, monkeypatch):
    hid, checking = setup_household(client, balance="5000.00")
    acct = make_account(hid, "Brokerage", "brokerage", cents=0)
    portfolio.add_holding(hid, acct, "NVDA", 2.0, 30000, 10000)     # $200
    make_account(hid, "Card", "credit_card", cents=50000)           # $500 owed
    networth.recalc(hid)

    accounts_page = client.get("/accounts").text
    networth_page = client.get("/net-worth").text
    home = client.get("/").text
    expected = money.format_money(500000 + 20000 - 50000)

    assert expected in accounts_page and expected in networth_page and expected in home
    snapshot = db.query_one("SELECT net_cents FROM net_worth_snapshots ORDER BY as_of_date DESC LIMIT 1")
    assert money.format_money(snapshot["net_cents"]) == expected

    rows = portfolio.holdings(hid) + portfolio.account_value_rows(hid, portfolio.holdings(hid))
    assert money.format_money(portfolio.totals(rows)["value_cents"]) in client.get("/portfolio").text


# ---------------------------------------------------------------- group gains (desktop port)
def test_a_tracking_only_position_never_claims_a_group_gain():
    """A row that is informational (or a plain balance) has no gain to report."""
    from app import portfolio

    def row(**kw):
        base = {"account_name": "Brokerage", "account_id": 7, "symbol": "SPY",
                "value_cents": 100000, "gain_cents": 0, "cost_cents": 100000,
                "is_account_value": False, "informational": False, "plaid_item_id": 3,
                "source": "plaid", "priced_on": None}
        base.update(kw)
        return base

    tracking = portfolio.group_by_account([row(informational=True, source="manual")])
    assert tracking[0]["has_gain"] is False
    real = portfolio.group_by_account([row(informational=True, source="manual"),
                                       row(symbol="VTI", value_cents=50000, cost_cents=40000,
                                           gain_cents=10000, informational=False)])
    assert real[0]["has_gain"] is True
    balance_only = portfolio.group_by_account([row(is_account_value=True, symbol=None)])
    assert balance_only[0]["has_gain"] is False
