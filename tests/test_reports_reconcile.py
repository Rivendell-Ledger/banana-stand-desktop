"""Reports and budgets reconcile: one canonical spend/income definition (batch 2).

The month seeded here is deliberately nasty — a refund, a split, a pending
charge, a transfer pair, an excluded row, an archived category, a category
hidden from the budget, spend filed straight on a parent and an uncategorised
charge. Every surface must still print the same two numbers: income and spend.
"""
from __future__ import annotations

import csv
import io
import os
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import budgets, categories, db, money, recurring, reports, spend, txns
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()
M = budgets.month_key()
PREV = budgets.shift_month(M, -1)

MONEY = re.compile(r"[−+-]?\$[\d,]+\.\d{2}")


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


def to_cents(text: str) -> int:
    negative = text.startswith("−") or text.startswith("-")
    digits = text.replace("−", "").replace("-", "").replace("$", "").replace(",", "")
    value = int(round(float(digits) * 100))
    return -value if negative else value


def money_after(html: str, marker: str, window: int = 260):
    idx = html.find(marker)
    if idx < 0:
        return None
    hit = MONEY.search(html[idx: idx + window])
    return to_cents(hit.group(0)) if hit else None


def add_txn(hid, account, cents, day, merchant="Test", category_id=None,
            pending=0, transfer=0, excluded=0):
    return db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,
               raw_merchant, category_id, is_pending, is_transfer, excluded, category_source,
               created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,'import',?,?)""",
        (hid, account, day, cents, merchant, merchant, category_id, pending, transfer,
         excluded, db.utcnow(), db.utcnow()),
    )


def seed_month(client, month=M):
    """A household with every edge case the aggregates have to agree on."""
    sign_up(client)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "checking",
                                   "name": "Checking", "institution": "Chase", "mask": "4821",
                                   "balance": "5000.00", "credit_limit": "",
                                   "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    hid = db.query_one("SELECT id FROM households")["id"]
    account = db.query_one("SELECT id FROM accounts")["id"]
    categories.ensure_taxonomy(hid)
    income = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Income'",
                          (hid,))["id"]
    transfer = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Transfer'",
                            (hid,))["id"]

    food = categories.create(hid, "Food", kind="expense")
    groceries = categories.create(hid, "Groceries", kind="expense", parent_id=food)
    dining = categories.create(hid, "Dining", kind="expense", parent_id=food)
    subs = categories.create(hid, "Subscriptions", kind="expense")
    old = categories.create(hid, "Old Category", kind="expense")
    categories.set_budget_hidden(hid, subs, True)
    categories.archive(hid, old)

    add_txn(hid, account, 500000, f"{month}-01", "Payroll", income)
    add_txn(hid, account, -10000, f"{month}-02", "Grocer", groceries)
    add_txn(hid, account, 2000, f"{month}-03", "RefundCo", groceries)      # refund
    parent = add_txn(hid, account, -6000, f"{month}-04", "SplitShop", None)
    db.execute("INSERT INTO transaction_splits(transaction_id, category_id, amount_cents)"
               " VALUES (?,?,?)", (parent, groceries, -4000))
    db.execute("INSERT INTO transaction_splits(transaction_id, category_id, amount_cents)"
               " VALUES (?,?,?)", (parent, dining, -2000))
    add_txn(hid, account, -1500, f"{month}-05", "PendingCo", groceries, pending=1)
    add_txn(hid, account, -50000, f"{month}-06", "Transfer out", transfer, transfer=1)
    add_txn(hid, account, 50000, f"{month}-07", "Transfer in", transfer, transfer=1)
    add_txn(hid, account, -2500, f"{month}-08", "ExcludedCo", groceries, excluded=1)
    add_txn(hid, account, -1200, f"{month}-09", "OldMerchant", old)
    add_txn(hid, account, -800, f"{month}-10", "SubsCo", subs)
    add_txn(hid, account, -700, f"{month}-11", "DirectToParent", food)
    add_txn(hid, account, -300, f"{month}-12", "NoCategory", None)
    # next month, to prove the window is a calendar month and not "everything"
    add_txn(hid, account, -9999, f"{budgets.shift_month(month, 1)}-01", "NextMonth", groceries)
    return hid, account, {"groceries": groceries, "dining": dining, "food": food,
                          "subs": subs, "old": old, "income": income}


def expected_numbers():
    # 10000 groceries - 2000 refund + 6000 split + 1200 old + 800 hidden
    # + 700 parent + 300 uncategorised
    return {"income": 500000, "expense": 17000, "net": 483000}


# ------------------------------------------------------------------ the core test
@pytest.mark.parametrize("dimension", ["category", "merchant"])
def test_every_surface_prints_the_same_totals(client, dimension):
    hid, account, ids = seed_month(client)
    want = expected_numbers()
    start, end = budgets.month_bounds(M)

    summary = reports.month_summary(hid, M, group=dimension)
    assert (summary["income_cents"], summary["expense_cents"]) == (want["income"], want["expense"])
    assert summary["pie_total_cents"] == want["expense"], "rows must add up to the header"
    assert sum(r["spent_cents"] for r in summary["rows"]) == want["expense"]

    grid = budgets.grid(hid, M)
    assert grid["all_spent_cents"] == want["expense"]
    assert grid["spent_cents"] + grid["other_cents"] == grid["all_spent_cents"]

    ledger = txns.summary(hid, {"from": start, "to": end})
    assert ledger["in"] == want["income"]
    assert ledger["out"] == -want["expense"]

    produced = reports.export_rows(hid, start, end)
    assert sum(r["amount_cents"] for r in produced) == want["net"]

    # ...and the rendered pages agree with the functions.
    html = client.get(f"/reports?month={M}&group={dimension}").text
    totals = html.split('class="totals report-totals"', 1)[1][:1200]
    # The P3 tiles carry Monarch's labels; the three numbers are the same three.
    assert money_after(totals, "Total income") == want["income"]
    assert money_after(totals, "Total expenses") == want["expense"]
    assert money_after(totals, "Net income") == want["net"]

    bhtml = client.get(f"/budget?month={M}").text
    assert money_after(bhtml, "data-budget-spent") == want["expense"]
    assert money_after(bhtml, "data-budget-safe") is not None

    home = client.get("/").text
    assert money_after(home, "This month") == want["expense"]


def test_budget_rows_plus_other_add_up_to_the_header(client):
    hid, _account, _ids = seed_month(client)
    grid = budgets.grid(hid, M)
    assert grid["other_cents"] == 1800      # parent-direct + hidden + uncategorised
    assert sum(r["spent_cents"] for r in grid["rows"]) == grid["spent_cents"]
    html = client.get(f"/budget?month={M}").text
    assert "Not in this table" in html
    assert "data-budget-spent" in html


def test_a_refund_nets_and_is_not_income(client):
    hid, _account, ids = seed_month(client)
    summary = reports.month_summary(hid, M)
    assert summary["income_cents"] == 500000, "the refund is not a paycheck"
    row = next(r for r in summary["rows"] if r["id"] == ids["groceries"])
    assert row["spent_cents"] == 12000          # 10,000 - 2,000 refund + 4,000 split line


def test_archived_category_keeps_its_real_name_and_its_spend(client):
    hid, _account, ids = seed_month(client)
    summary = reports.month_summary(hid, M)
    names = {r["name"]: r["spent_cents"] for r in summary["rows"]}
    assert names["Old Category"] == 1200
    assert "Unknown" not in names
    grid = budgets.grid(hid, M)
    assert any(r["id"] == ids["old"] and r["archived"] for r in grid["rows"])


def test_a_split_parent_that_kept_a_category_is_not_counted_twice(client):
    hid, account, ids = seed_month(client)
    # Make the malformed state by hand: parent keeps its category and has a line.
    txn = db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,
               category_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)""",
        (hid, account, f"{M}-13", -5000, "StaleParent", ids["groceries"], db.utcnow(), db.utcnow()),
    )
    db.execute("INSERT INTO transaction_splits(transaction_id, category_id, amount_cents) VALUES (?,?,?)",
               (txn, ids["groceries"], -5000))
    summary = reports.month_summary(hid, M)
    assert summary["expense_cents"] == 22000        # counted once, not 27,000
    assert summary["pie_total_cents"] == 22000


def test_csv_is_the_report_and_states_its_own_totals(client):
    hid, _account, ids = seed_month(client)
    start, end = budgets.month_bounds(M)
    response = client.get(f"/reports/export.csv?month={M}")
    rows = list(csv.reader(io.StringIO(response.text)))
    header, body = rows[0], rows[1:]
    assert header[:8] == ["Date", "Merchant", "Amount", "Category", "Account", "Notes", "Type", "Split"]
    data = [r for r in body if r and r[0] and r[0][0].isdigit()]
    totals = [r for r in body if r and r[0] in ("Income", "Expenses", "Totals")]
    assert sum(int(round(float(r[2]) * 100)) for r in data) == expected_numbers()["net"]
    assert totals[-1][0] == "Totals"
    assert int(round(float(totals[-1][2]) * 100)) == expected_numbers()["net"]
    # the split transaction exports as two lines, each with its own category
    split_lines = [r for r in data if r[7] == "split"]
    assert len(split_lines) == 2
    assert {r[3] for r in split_lines} == {"Groceries", "Dining"}
    # transfers, pending and excluded rows never reach the file
    merchants = {r[1] for r in data}
    assert not merchants & {"Transfer out", "Transfer in", "PendingCo", "ExcludedCo"}


def test_previous_month_reconciles_too(client):
    hid, _account, _ids = seed_month(client, month=PREV)
    start, end = budgets.month_bounds(PREV)
    summary = reports.month_summary(hid, PREV)
    grid = budgets.grid(hid, PREV)
    ledger = txns.summary(hid, {"from": start, "to": end})
    rows = reports.export_rows(hid, start, end)
    assert summary["expense_cents"] == grid["all_spent_cents"] == -ledger["out"]
    assert summary["income_cents"] == ledger["in"]
    assert sum(r["amount_cents"] for r in rows) == summary["net_cents"]
    assert reports.month_summary(hid, PREV, group="merchant")["pie_total_cents"] == summary["expense_cents"]


# ------------------------------------------------------------------ month params
@pytest.mark.parametrize("bad", ["2026-13", "abc", "99-99", "2026-00", "-1", "../../etc", "2026-1"])
def test_invalid_month_never_500s(client, bad):
    sign_up(client)
    for path in (f"/budget?month={bad}", f"/reports?month={bad}",
                 f"/reports/export.csv?month={bad}"):
        assert client.get(path).status_code in (200, 303), path


def test_get_budget_never_writes(client):
    hid, _account, ids = seed_month(client)
    before = db.query_one("SELECT COUNT(*) AS n FROM budgets")["n"]
    assert client.get(f"/budget?month={budgets.shift_month(M, 4)}").status_code == 200
    assert db.query_one("SELECT COUNT(*) AS n FROM budgets")["n"] == before


# ------------------------------------------------------------------ money parsing
@pytest.mark.parametrize("text,cents", [
    ("$1,234.56", 123456),
    ("1,234.5", 123450),
    ("(12.30)", -1230),
    ("12.30-", -1230),
    ("\u2212$5.00", -500),
    ("-12.30", -1230),
    ("1 234.56", 123456),
    ("0", 0),
    ("1,234,567.89", 123456789),
])
def test_parse_money_accepts(text, cents):
    assert money.parse_money(text) == cents


@pytest.mark.parametrize("text", ["", None, "abc", "1.234", "1,2,3", "12,34.00", ".50", "$"])
def test_parse_money_rejects(text):
    assert money.parse_money(text) is None


def test_money_input_formats_from_integers():
    assert money.money_input(123456) == "1234.56"
    assert money.money_input(-500) == "-5.00"
    assert money.money_input(0) == ""
    assert money.money_input(None) == ""
    assert money.format_money(123456789012) == "$1,234,567,890.12"


def test_a_typo_in_one_budget_cell_deletes_nothing(client):
    hid, _account, ids = seed_month(client)
    budgets.set_budget(hid, M, ids["groceries"], 20000)
    page = client.get(f"/budget?month={M}")
    r = client.post("/budget/save", data={"csrf": csrf_of(page.text), "month": M,
                                          f"cat_{ids['groceries']}": "12oops"},
                    follow_redirects=False)
    assert r.status_code == 303 and "error=amount" in r.headers["location"]
    row = db.query_one("SELECT budget_cents FROM budgets WHERE category_id = ?", (ids["groceries"],))
    assert row["budget_cents"] == 20000, "the envelope survives a typo"


def test_budget_refuses_another_households_category(client):
    hid, _account, _ids = seed_month(client)
    db.execute("INSERT INTO households(name, created_at) VALUES (?,?)",
               ("Other house", db.utcnow()))
    other_hid = db.query_one("SELECT MAX(id) AS id FROM households")["id"]
    other = categories.create(other_hid, "Theirs", kind="expense")
    with pytest.raises(ValueError):
        budgets.set_budget(hid, M, other, 100)
    assert db.query_one("SELECT COUNT(*) AS n FROM budgets WHERE category_id = ?",
                        (other,))["n"] == 0


# ------------------------------------------------------------------ safe to spend
def test_safe_to_spend_counts_only_liquid_cash_and_signed_deficit(client):
    hid, _account, ids = seed_month(client)
    # A brokerage and a card: neither is cash.
    db.execute("INSERT INTO accounts(household_id, name, type, current_balance_cents,"
               " include_in_budget, include_in_net_worth, is_manual, created_at, updated_at)"
               " VALUES (?,?,?,?,1,1,1,?,?)",
               (hid, "Brokerage", "brokerage", 900000, db.utcnow(), db.utcnow()))
    db.execute("INSERT INTO accounts(household_id, name, type, current_balance_cents,"
               " include_in_budget, include_in_net_worth, is_manual, created_at, updated_at)"
               " VALUES (?,?,?,?,1,1,1,?,?)",
               (hid, "Card", "credit_card", 200000, db.utcnow(), db.utcnow()))
    cash = spend.cash_on_hand(hid)
    assert cash["liquid_cents"] == 500000
    assert cash["owed_cents"] == 200000
    assert cash["cash_cents"] == 300000

    budgets.set_budget(hid, M, ids["groceries"], 400000)
    safe = budgets.safe_to_spend(hid, M)
    assert safe["safe_cents"] < 0, "a deficit is reported, not clamped"
    assert safe["is_deficit"] is True
    assert "Safe to spend" in client.get(f"/budget?month={M}").text


def test_a_bill_already_posted_is_not_subtracted_twice(client):
    hid, account, ids = seed_month(client)
    due = TODAY
    rid = recurring.create(hid, "Rent", 50000, "monthly", due.isoformat(),
                           category_id=ids["groceries"])
    unpaid = budgets.safe_to_spend(hid, M)["bills_uncovered_cents"]
    assert unpaid == 50000, "a due-today bill that has not posted still counts"
    add_txn(hid, account, -50000, due.isoformat(), "Rent Paid", ids["groceries"])
    assert budgets.safe_to_spend(hid, M)["bills_uncovered_cents"] == 0
    assert recurring.get(hid, rid)["name"] == "Rent"


# ------------------------------------------------------------------ forecast
def test_forecast_opens_from_liquid_cash_only(client):
    hid, _account, _ids = seed_month(client)
    db.execute("INSERT INTO accounts(household_id, name, type, current_balance_cents,"
               " include_in_budget, include_in_net_worth, is_manual, created_at, updated_at)"
               " VALUES (?,?,?,?,1,1,1,?,?)",
               (hid, "BTC", "crypto", 5000000, db.utcnow(), db.utcnow()))
    from app import forecast
    assert forecast.forecast(hid, 30)["opening_cents"] == 500000


def test_forecast_does_not_double_count_a_bill_paid_on_its_due_date(client):
    hid, account, ids = seed_month(client)
    due = TODAY
    recurring.create(hid, "Rent", 50000, "monthly", due.isoformat(), category_id=ids["groceries"])
    add_txn(hid, account, -50000, due.isoformat(), "Rent Paid", ids["groceries"])
    from app import forecast
    fc = forecast.forecast(hid, 30, today=due)
    assert [e for e in fc["events"] if e["name"] == "Rent"] == []


# ------------------------------------------------------------------ budget extras
def test_expected_income_counts_confirmed_rows_only(client):
    hid, _account, _ids = seed_month(client)
    recurring.create(hid, "Day job", 100000, "monthly", f"{M}-15", kind="income")
    suggested = recurring.create(hid, "Maybe", 30000, "monthly", f"{M}-20", kind="income")
    db.execute("UPDATE recurring SET status = 'ignored' WHERE id = ?", (suggested,))
    assert recurring.income_for_month(hid, M) == 100000


def test_left_to_budget_subtracts_carry_and_is_a_dash_before_history(client):
    hid, _account, ids = seed_month(client)
    before = budgets.shift_month(M, -3)
    assert budgets.grid(hid, before)["left_to_budget_cents"] is None

    budgets.set_budget(hid, PREV, ids["groceries"], 10000, rollover=True)
    budgets.set_budget(hid, M, ids["groceries"], 10000, rollover=True)
    budgets.set_income(hid, M, 500000)
    grid = budgets.grid(hid, M)
    assert grid["carry_cents"] != 0
    assert grid["left_to_budget_cents"] == 500000 - grid["budgeted_cents"] - grid["carry_cents"]


def test_empty_month_renders_dashes_not_zero_percent(client):
    sign_up(client)
    empty = budgets.shift_month(M, -20)
    html = client.get(f"/reports?month={empty}").text
    totals = html.split('class="totals report-totals"', 1)[1][:1200]
    assert "0%" not in totals.split("Savings rate", 1)[1][:80]
    assert "—" in totals.split("Savings rate", 1)[1][:80]
    facts = html.split("Average transaction", 1)[1][:160]
    assert "—" in facts


def test_auto_budget_coverage_uses_the_household_clock(client, monkeypatch):
    """Late on the last evening of a month (ET) that month is not "whole" yet."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    hid, account, ids = seed_month(client)
    monkeypatch.setattr(db, "local_now",
                        lambda: datetime(2026, 12, 31, 23, 30, tzinfo=ZoneInfo("America/New_York")))
    whole, partial = budgets._coverage(hid, "2027-01", 1)
    assert whole == [] and partial == [], "December is still in progress"


# ------------------------------------------------------------------ goals + alerts
def test_goal_contribution_refuses_negative_and_future_dates(client):
    from app import goals
    sign_up(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    gid = goals.create(hid, "Trip", 100000, f"{M}-28")
    with pytest.raises(ValueError):
        goals.contribute(hid, gid, -500)
    with pytest.raises(ValueError):
        goals.contribute(hid, gid, 500, (TODAY + timedelta(days=3)).isoformat())
    assert goals.contribute(hid, gid, 500)["saved_cents"] == 500


def test_large_transaction_alert_window_is_seven_days(client):
    from app import alerts
    sign_up(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    account = db.query_one("SELECT id FROM accounts")["id"] if db.query_one(
        "SELECT id FROM accounts") else None
    if account is None:
        db.execute("INSERT INTO accounts(household_id, name, type, current_balance_cents,"
                   " include_in_budget, include_in_net_worth, is_manual, created_at, updated_at)"
                   " VALUES (?,?,?,?,1,1,1,?,?)",
                   (hid, "Checking", "checking", 0, db.utcnow(), db.utcnow()))
        account = db.query_one("SELECT id FROM accounts")["id"]
    inside = TODAY - timedelta(days=6)
    outside = TODAY - timedelta(days=7)
    add_txn(hid, account, -60000, inside.isoformat(), "Inside")
    add_txn(hid, account, -60000, outside.isoformat(), "Outside")
    found = [a["title"] for a in alerts.evaluate(hid, TODAY) if a["kind"] == "large_txn"]
    assert any("Inside" in t for t in found)
    assert not any("Outside" in t for t in found)


# ------------------------------------------------------------------ P3: every page
def test_every_p3_surface_prints_the_same_totals(client):
    """Dashboard, ledger, Budget, Cash Flow, Reports and the Sankey — one month, one number.

    The seeded month is the same nasty one every other test in this file uses: a refund, a
    split, a transfer pair, a pending charge, an excluded row, an archived category, a
    budget-hidden category, spend on a parent and an uncategorised charge. If any P3 page
    grows its own idea of income or spend, this is where it shows.
    """
    from app import cashflow

    hid, account, ids = seed_month(client)
    want = expected_numbers()
    start, end = budgets.month_bounds(M)

    # --- the functions first
    totals = spend.totals(hid, start, end)
    assert (totals["income_cents"], totals["expense_cents"]) == (want["income"], want["expense"])
    grid = budgets.grid(hid, M)
    assert grid["all_spent_cents"] == want["expense"]
    assert grid["actual_income_cents"] == want["income"]
    assert sum(r["spent_cents"] for r in grid["rows"]) + grid["other_cents"] == want["expense"], \
        "the budget's rows plus what it cannot hold are the header"

    series = cashflow.series(hid, "monthly", int(M[:4]), M)
    assert series["totals"]["income_cents"] == want["income"]
    assert series["totals"]["expense_cents"] == want["expense"]
    assert series["totals"]["net_cents"] == want["net"]

    view = reports.view_rows(hid, {"month": M, "tab": "cashflow"})
    assert view["totals"]["income_cents"] == want["income"]
    assert view["totals"]["expense_cents"] == want["expense"]
    flow = view["sankey"]
    assert flow["income_cents"] == want["income"]
    assert flow["expense_cents"] == want["expense"]
    assert flow["left_cents"] == flow["right_cents"], "the Sankey balances"
    assert flow["left_cents"] == max(want["income"], want["expense"])

    ledger = txns.summary(hid, {"from": start, "to": end})
    assert ledger["in"] == want["income"] and ledger["out"] == -want["expense"]

    # --- then the pages as rendered
    cf_html = client.get(f"/cash-flow?granularity=monthly&year={M[:4]}&period={M}").text
    tiles = cf_html.split("cf-tiles", 1)[1][:1600]
    assert money_after(tiles, "Income") == want["income"]
    assert money_after(tiles, "Expenses") == want["expense"]
    assert money_after(tiles, "Total savings") == want["net"]

    r_html = client.get(f"/reports?month={M}").text
    r_tiles = r_html.split('class="totals report-totals"', 1)[1][:1200]
    assert money_after(r_tiles, "Total income") == want["income"]
    assert money_after(r_tiles, "Total expenses") == want["expense"]
    assert money_after(r_tiles, "Net income") == want["net"]

    b_html = client.get(f"/budget?month={M}").text
    assert money_after(b_html, "data-budget-spent") == want["expense"]
    assert money_after(b_html, "data-budget-actual-income") == want["income"], \
        "the Income section prints the same income as the Reports tiles"

    home = client.get("/").text
    assert money_after(home, "This month") == want["expense"]

    # The ledger's summary panel is a separate surface with the same money.
    from app import txledger
    panel = txledger.panel(hid, {"from": start, "to": end})
    assert panel["income_cents"] == want["income"]
    assert panel["spend_cents"] == want["expense"]


def test_p3_pages_reconcile_on_a_boundary_dated_month(client):
    """A charge authorised in the previous month belongs to that month on every page."""
    from app import cashflow

    hid, account, ids = seed_month(client)
    db.execute("UPDATE transactions SET authorized_on = ? WHERE merchant = 'Grocer'",
               (f"{PREV}-28",))
    start, end = budgets.month_bounds(M)
    totals = spend.totals(hid, start, end)
    assert cashflow.series(hid, "monthly", int(M[:4]), M)["totals"]["expense_cents"] == \
        totals["expense_cents"]
    view = reports.view_rows(hid, {"month": M})
    assert view["totals"]["expense_cents"] == totals["expense_cents"]
    assert budgets.grid(hid, M)["all_spent_cents"] == totals["expense_cents"]
    html = client.get(f"/reports?month={M}").text
    tiles = html.split('class="totals report-totals"', 1)[1][:1200]
    assert money_after(tiles, "Total expenses") == totals["expense_cents"]


# ---------------------------------------------------------------- net worth, every surface
def test_net_worth_is_one_number_on_home_accounts_net_worth_and_the_snapshot(client):
    """The $ figure on Home, the Accounts hero, the Net worth page and the latest snapshot.

    P4a rebuilt the Accounts page around a hero and type cards. A hero is the easiest place
    in an app to grow a second definition of net worth: this pins all four surfaces, plus
    the cards, to one integer.
    """
    from app import acctviews, networth, portfolio

    sign_up(client)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "checking",
                                   "name": "Checking", "institution": "Chase", "mask": "4821",
                                   "balance": "5,000.00", "credit_limit": "",
                                   "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "credit_card",
                                   "name": "Card", "institution": "Chase", "mask": "1111",
                                   "balance": "1,200.00", "credit_limit": "10,000.00",
                                   "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    hid = db.query_one("SELECT id FROM households")["id"]
    brokerage = networth.list_accounts(hid)[0]["id"]
    db.execute("UPDATE accounts SET type = 'brokerage' WHERE id = ?", (brokerage,))
    portfolio.add_holding(hid, brokerage, "RECON", 2, 800000, 100000)     # $2,000 at $1,000
    # A house and a loan, so both sides of the sheet are represented.
    for kind, name, cents in (("real_estate", "Home", 40000000), ("mortgage", "Mortgage", 25000000)):
        page = client.get("/accounts/new")
        client.post("/accounts", data={"csrf": csrf_of(page.text), "type": kind, "name": name,
                                       "institution": "", "mask": "", "balance": f"{cents / 100:.2f}",
                                       "credit_limit": "", "include_net": "on",
                                       "include_budget": ""}, follow_redirects=False)
    networth.recalc(hid)

    accounts = networth.list_accounts(hid)
    want = networth.totals(accounts)
    expected = money.format_money(want["net"])

    for path in ("/", "/accounts", "/net-worth"):
        html = client.get(path).text
        assert expected in html, path
    latest = db.query_one("SELECT net_cents FROM net_worth_snapshots"
                          " ORDER BY as_of_date DESC LIMIT 1")["net_cents"]
    assert latest == want["net"]

    # The cards are the sheet: assets add up to the hero's assets, liabilities to its debts.
    cards = acctviews.group_cards(hid, accounts, None)
    assert sum(c["total_cents"] for c in cards if c["kind"] == "asset") == want["assets"]
    assert sum(c["total_cents"] for c in cards if c["kind"] == "liability") == want["liabilities"]
    # And the summary panel's two bars are the same two numbers.
    panel = acctviews.summary(accounts, cards)
    assert panel["asset_total"] == want["assets"] and panel["liability_total"] == want["liabilities"]


def test_accounts_investment_groups_equal_the_portfolio_total(client):
    """The Investments page's total is the Accounts page's investment cards, same inclusion."""
    from app import acctviews, networth, portfolio

    sign_up(client)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "brokerage",
                                   "name": "Brokerage", "institution": "Fidelity", "mask": "2222",
                                   "balance": "0.00", "credit_limit": "", "include_net": "on",
                                   "include_budget": "", "include_portfolio": "on"},
                follow_redirects=False)
    hid = db.query_one("SELECT id FROM households")["id"]
    account_id = db.query_one("SELECT id FROM accounts")["id"]
    portfolio.add_holding(hid, account_id, "RECON", 3, 250000, 100000)     # $3,000
    accounts = networth.list_accounts(hid)
    cards = acctviews.group_cards(hid, accounts, None)
    invested = sum(c["total_cents"] for c in cards if c["key"] in
                   ("investments", "retirement", "crypto"))

    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    assert portfolio.totals(rows)["value_cents"] == invested
    assert money.format_money(invested) in client.get("/investments").text
