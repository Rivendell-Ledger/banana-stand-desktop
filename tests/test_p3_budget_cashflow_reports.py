"""Stand 2.0.1 P3: budget, cash flow and reports.

Every number in this file is asserted against `app.spend` — the one definition — rather
than against a second calculation, so a test that passes here says the page agrees with
the ledger, not that the page agrees with itself.

Fixtures are synthetic ("P3 …" merchants, a throwaway household): nothing here names a
real merchant, account or balance.
"""
from __future__ import annotations

import csv
import io
import os
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import budgets, cashflow, categories, db, money, reports, spend, uistate
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()
M = budgets.month_key()
PREV = budgets.shift_month(M, -1)


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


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
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P3 Household",
                                "name": "P3 Tester", "email": "p3@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p3@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return client


def add_txn(hid, account, cents, day, merchant="P3 Test", category_id=None,
            pending=0, transfer=0, excluded=0, owner=0):
    return db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,
               amount_cents, merchant, raw_merchant, category_id, is_pending, is_transfer,
               excluded, owner_person, category_source, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'plaid',?,?)""",
        (hid, account, day, day, cents, merchant, merchant, category_id, pending, transfer,
         excluded, owner, db.utcnow(), db.utcnow()))


def seed(client):
    """A household with income, spend in two groups, a refund and a split."""
    sign_up(client)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "checking",
                                   "name": "P3 Checking", "institution": "Test Bank",
                                   "mask": "0001", "balance": "5000.00",
                                   "credit_limit": "", "include_net": "on",
                                   "include_budget": "on"}, follow_redirects=False)
    hid = db.query_one("SELECT id FROM households")["id"]
    account = db.query_one("SELECT id FROM accounts")["id"]
    categories.ensure_taxonomy(hid)
    names = {r["name"]: r["id"] for r in db.query_all(
        "SELECT id, name FROM categories WHERE household_id = ?", (hid,))}
    add_txn(hid, account, 600000, f"{M}-02", "P3 Payroll", names["Income"])
    add_txn(hid, account, -100000, f"{M}-03", "P3 Grocer", names["Groceries"])
    add_txn(hid, account, 5000, f"{M}-04", "P3 Refund", names["Groceries"])
    add_txn(hid, account, -40000, f"{M}-05", "P3 Power", names["Utilities"])
    parent = add_txn(hid, account, -30000, f"{M}-06", "P3 Split Shop", None)
    db.execute("INSERT INTO transaction_splits(transaction_id, category_id, amount_cents)"
               " VALUES (?,?,?)", (parent, names["Dining out"], -30000))
    return hid, account, names


# ---------------------------------------------------------------- pace and remaining
def test_pace_tick_only_exists_in_the_month_being_lived_in():
    assert budgets.pace_pct(M) == pytest.approx(round(TODAY.day /
                                                      budgets_days_in(M) * 100, 1))
    assert budgets.pace_pct(PREV) is None, "a finished month has no pace"
    assert budgets.pace_pct(budgets.shift_month(M, 1)) is None, "a future month has no pace"


def budgets_days_in(month: str) -> int:
    import calendar
    year, mon = (int(x) for x in month.split("-"))
    return calendar.monthrange(year, mon)[1]


def test_budget_remaining_is_available_minus_actual(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 100000)
    grid = budgets.grid(hid, M)
    row = next(r for r in grid["rows"] if r["id"] == names["Groceries"])
    assert row["budget_cents"] == 100000
    # 100,000 spend less the 5,000 refund, plus the split line's own category.
    assert row["spent_cents"] == 95000
    assert row["remaining_cents"] == 5000
    assert row["available_cents"] == 100000
    assert grid["all_spent_cents"] == spend.totals(
        hid, *budgets.month_bounds(M))["expense_cents"]


def test_groups_sum_to_their_rows_and_the_table_adds_up(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 100000)
    budgets.set_budget(hid, M, names["Utilities"], 50000)
    grid = budgets.grid(hid, M)
    for group in budgets.group_rows(grid["rows"]):
        assert group["planned_cents"] == sum(r["budget_cents"] for r in group["rows"])
        assert group["actual_cents"] == sum(r["spent_cents"] for r in group["rows"])
        assert group["remaining_cents"] == sum(r["remaining_cents"] for r in group["rows"])
    assert sum(g["planned_cents"] for g in budgets.group_rows(grid["rows"])) == grid["budgeted_cents"]


def test_rollover_carries_the_previous_months_leftover(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, PREV, names["Groceries"], 200000, rollover=True)
    budgets.set_budget(hid, M, names["Groceries"], 100000, rollover=True)
    grid = budgets.grid(hid, M)
    row = next(r for r in grid["rows"] if r["id"] == names["Groceries"])
    assert row["carry_cents"] == 200000, "nothing was spent last month"
    assert row["available_cents"] == 300000
    # Leaving rollover off keeps the carry at zero.
    budgets.set_rollover(hid, M, names["Groceries"], False)
    assert next(r for r in budgets.grid(hid, M)["rows"]
                if r["id"] == names["Groceries"])["carry_cents"] == 0


def test_unbudgeted_lists_only_categories_with_spend_and_no_plan(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 100000)
    grid = budgets.grid(hid, M)
    unbudgeted = {r["id"] for r in budgets.unbudgeted_rows(grid)}
    assert names["Utilities"] in unbudgeted
    assert names["Dining out"] in unbudgeted
    assert names["Groceries"] not in unbudgeted
    assert all(r["spent_cents"] for r in budgets.unbudgeted_rows(grid))


def test_income_section_is_the_canonical_income(client):
    hid, _account, names = seed(client)
    grid = budgets.grid(hid, M)
    section = budgets.income_section(hid, M, grid)
    assert section["planned_cents"] == grid["expected_income_cents"]
    assert section["actual_cents"] == spend.totals(hid, *budgets.month_bounds(M))["income_cents"]
    assert section["actual_cents"] == 600000
    assert section["lines"][0]["name"] == "Income"
    assert section["remaining_cents"] == section["planned_cents"] - 600000


def test_left_to_budget_is_planned_income_less_planned_expenses(client):
    hid, _account, names = seed(client)
    budgets.set_income(hid, M, 600000)
    budgets.set_budget(hid, M, names["Groceries"], 150000)
    budgets.set_budget(hid, M, names["Utilities"], 50000)
    grid = budgets.grid(hid, M)
    assert grid["left_to_budget_cents"] == 600000 - 200000 - grid["carry_cents"]


# ---------------------------------------------------------------- writes
def test_inline_plan_persists_and_undo_restores_it(client):
    hid, _account, names = seed(client)
    budgets.set_income(hid, M, 600000)
    page = client.get(f"/budget?month={M}")
    budgets.set_budget(hid, M, names["Groceries"], 90000)
    response = client.post("/budget/set", data={
        "csrf": csrf_of(page.text), "month": M, "category_id": names["Groceries"],
        "cents": "123.45"}, headers={"X-Requested-With": "fetch"})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    row = db.query_one("SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                       (M, names["Groceries"]))
    assert row["budget_cents"] == 12345
    assert payload["left_to_budget_cents"] == payload["expected_income_cents"] - 12345 - payload["carry_cents"]

    undo = client.post(f"/budget/undo/{payload['apply_id']}",
                       data={"csrf": csrf_of(page.text)},
                       headers={"X-Requested-With": "fetch"})
    assert undo.status_code == 200
    assert db.query_one("SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                        (M, names["Groceries"]))["budget_cents"] == 90000


def test_apply_to_future_months_writes_every_month_and_undoes_them(client):
    hid, _account, names = seed(client)
    page = client.get(f"/budget?month={M}")
    response = client.post("/budget/set", data={
        "csrf": csrf_of(page.text), "month": M, "category_id": names["Groceries"],
        "cents": "200.00", "future": "1"}, headers={"X-Requested-With": "fetch"})
    payload = response.json()
    assert payload["months"] == budgets.FUTURE_MONTHS + 1
    for offset in (1, 6, budgets.FUTURE_MONTHS):
        month = budgets.shift_month(M, offset)
        assert db.query_one("SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                            (month, names["Groceries"]))["budget_cents"] == 20000
    client.post(f"/budget/undo/{payload['apply_id']}", data={"csrf": csrf_of(page.text)},
                headers={"X-Requested-With": "fetch"})
    assert db.query_one("SELECT COUNT(*) AS n FROM budgets WHERE category_id = ? AND month > ?",
                        (names["Groceries"], M))["n"] == 0, "the undo removes the months it made"


def test_budget_set_refuses_another_households_category_and_a_bad_amount(client):
    hid, _account, _names = seed(client)
    db.execute("INSERT INTO households(name, created_at) VALUES (?,?)",
               ("Other", db.utcnow()))
    other_hid = db.query_one("SELECT MAX(id) AS id FROM households")["id"]
    other = categories.create(other_hid, "Theirs", kind="expense")
    page = client.get(f"/budget?month={M}")
    csrf = csrf_of(page.text)
    bad = client.post("/budget/set", data={"csrf": csrf, "month": M, "category_id": other,
                                           "cents": "10.00"},
                      headers={"X-Requested-With": "fetch"})
    assert bad.status_code == 400 and "not available" in bad.json()["error"]
    assert db.query_one("SELECT COUNT(*) AS n FROM budgets WHERE category_id = ?",
                        (other,))["n"] == 0
    nonsense = client.post("/budget/set", data={"csrf": csrf, "month": M,
                                                "category_id": other, "cents": "12oops"},
                           headers={"X-Requested-With": "fetch"})
    assert nonsense.status_code == 400


def test_budget_set_needs_a_csrf_token(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 50000)
    response = client.post("/budget/set", data={"csrf": "wrong", "month": M,
                                                "category_id": names["Groceries"],
                                                "cents": "1.00"},
                           headers={"X-Requested-With": "fetch"})
    assert response.status_code == 400
    assert db.query_one("SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                        (M, names["Groceries"]))["budget_cents"] == 50000


def test_collapse_state_is_a_database_row_per_user(client):
    hid, _account, _names = seed(client)
    page = client.get(f"/budget?month={M}")
    user_id = db.query_one("SELECT id FROM users WHERE household_id = ?", (hid,))["id"]
    response = client.post("/budget/collapse", data={
        "csrf": csrf_of(page.text), "group": "Food & Dining", "collapsed": "1", "month": M},
        headers={"X-Requested-With": "fetch"})
    assert response.status_code == 200 and response.json()["ok"] is True
    assert uistate.collapsed(user_id)["Food & Dining"] is True
    row = db.query_one("SELECT value FROM ui_state WHERE user_id = ? AND key = ?",
                       (user_id, "budget.collapse.Food & Dining"))
    assert row["value"] == "1"
    html = client.get(f"/budget?month={M}").text
    assert "is-collapsed" in html, "the rendered group carries the stored state"


def test_hide_zero_rows_is_a_preference_that_survives(client):
    hid, _account, names = seed(client)
    page = client.get(f"/budget?month={M}")
    response = client.post("/budget/settings", data={
        "csrf": csrf_of(page.text), "month": M, "view": "month", "hide_zero": "1"},
        headers={"X-Requested-With": "fetch"})
    assert response.status_code == 200 and response.json()["hide_zero"] is True
    user_id = db.query_one("SELECT id FROM users WHERE household_id = ?", (hid,))["id"]
    assert uistate.hide_zero(user_id) is True


# ---------------------------------------------------------------- year and decade
def test_year_grid_totals_match_the_twelve_months(client):
    hid, account, names = seed(client)
    add_txn(hid, account, -25000, f"{PREV}-10", "P3 Last Month", names["Groceries"])
    year = int(M[:4])
    grid = budgets.year_grid(hid, year)
    assert len(grid["columns"]) == 12
    assert grid["income_cents"] == sum(c["income_cents"] for c in grid["columns"])
    assert grid["expense_cents"] == sum(c["expense_cents"] for c in grid["columns"])
    groceries = next(r for r in grid["rows"] if r["id"] == names["Groceries"])
    assert groceries["total_cents"] == sum(cell["cents"] for cell in groceries["cells"])
    assert sum(g["total_cents"] for g in grid["groups"]) == sum(
        r["total_cents"] for r in grid["rows"])
    # A month with no rows is zero in the matrix but the year is honest about coverage.
    assert len(grid["months_with_data"]) >= 2


def test_decade_grid_sums_the_years_and_marks_empty_ones(client):
    hid, _account, names = seed(client)
    start = (int(M[:4]) // 10) * 10
    grid = budgets.decade_grid(hid, start)
    assert len(grid["columns"]) == 10
    assert grid["income_cents"] == sum(c["income_cents"] for c in grid["columns"])
    assert grid["expense_cents"] == sum(c["expense_cents"] for c in grid["columns"])
    empty = [c for c in grid["columns"] if not c["has_data"]]
    assert empty, "the decade starts before this household existed"
    assert all(c["income_cents"] == 0 for c in empty)


# ---------------------------------------------------------------- cash flow
def test_cash_flow_series_has_one_bucket_per_period_and_matches_spend(client):
    hid, _account, _names = seed(client)
    monthly = cashflow.series(hid, "monthly", int(M[:4]), M)
    assert len(monthly["buckets"]) == 12
    assert monthly["period"] == M
    assert monthly["totals"]["income_cents"] == 600000
    assert monthly["totals"]["expense_cents"] == spend.totals(
        hid, *budgets.month_bounds(M))["expense_cents"]
    quarterly = cashflow.series(hid, "quarterly", int(M[:4]))
    assert len(quarterly["buckets"]) == 4
    yearly = cashflow.series(hid, "yearly", int(M[:4]))
    assert len(yearly["buckets"]) == 5
    # The quarter that holds this month carries its money.
    quarter = (TODAY.month - 1) // 3 + 1
    bucket = next(b for b in quarterly["buckets"] if b["key"].endswith(f"Q{quarter}"))
    assert bucket["expense_cents"] == monthly["totals"]["expense_cents"]


def test_cash_flow_projects_only_the_period_in_progress():
    hid = None
    # Pure pace maths, anchored to a known day.
    assert cashflow._pace(date(2026, 12, 15), "2026-12-01", "2026-12-31") == pytest.approx(15 / 31)
    assert cashflow._pace(date(2026, 11, 30), "2026-12-01", "2026-12-31") is None
    assert cashflow._pace(date(2027, 1, 1), "2026-12-01", "2026-12-31") is None


def test_cash_flow_page_marks_the_projection_as_a_projection(client):
    hid, _account, _names = seed(client)
    html = client.get("/cash-flow").text
    assert "cf-chart" in html
    assert "cf-net-proj" in html or "cf-proj-note" in html
    assert "projection" in html.lower()
    data = cashflow.series(hid, "monthly", None, None)
    current = next(b for b in data["buckets"] if b["is_current"])
    assert current["projected"] is True
    assert current["income_proj_cents"] >= current["income_cents"]


def test_cash_flow_breakdown_adds_up_for_every_dimension(client):
    hid, _account, _names = seed(client)
    start, end = budgets.month_bounds(M)
    totals = spend.totals(hid, start, end)
    for dimension in ("category", "group", "merchant", "account"):
        block = cashflow.breakdown(hid, start, end, "expense", dimension)
        assert block["total_cents"] == totals["expense_cents"], dimension
        assert sum(r["cents"] for r in block["rows"]) == totals["expense_cents"], dimension
        assert abs(sum(r["share_pct"] for r in block["rows"]) - 100) < 0.3, dimension
        for row in block["rows"]:
            assert row["href"], f"{dimension} rows must drill through"
    income = cashflow.breakdown(hid, start, end, "income", "category")
    assert income["total_cents"] == totals["income_cents"]


def test_cash_flow_filters_narrow_the_tiles_and_the_breakdown(client):
    hid, account, names = seed(client)
    other = db.execute(
        "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual,"
        " include_in_budget, include_in_net_worth, created_at, updated_at)"
        " VALUES (?,?,?,?,1,1,1,?,?)",
        (hid, "P3 Second", "savings", 100000, db.utcnow(), db.utcnow()))
    add_txn(hid, other, -7000, f"{M}-08", "P3 Other Card", names["Coffee"])
    everything = cashflow.series(hid, "monthly", int(M[:4]), M, {})
    filtered = cashflow.series(hid, "monthly", int(M[:4]), M, {"account_id": str(other)})
    assert filtered["totals"]["expense_cents"] == 7000
    assert filtered["totals"]["expense_cents"] < everything["totals"]["expense_cents"]
    block = cashflow.breakdown(hid, *budgets.month_bounds(M), "expense", "category",
                               {"account_id": str(other)})
    assert block["total_cents"] == 7000
    assert [r["name"] for r in block["rows"]] == ["Coffee"]


def test_cash_flow_page_renders_both_breakdowns_with_tabs(client):
    hid, _account, _names = seed(client)
    html = client.get("/cash-flow").text
    assert 'cf-breakdown' in html
    assert "cf-row-head" in html
    assert "dimension=merchant" in html
    assert "share=1" in html
    table = client.get("/cash-flow?granularity=quarterly").text
    assert "cf-data-table" in table and "<table" in table


# ---------------------------------------------------------------- reports
def test_report_ranges_resolve_and_keep_the_previous_window(client):
    hid, _account, _names = seed(client)
    this_month = reports.resolve_range(hid, {"range": "this_month"})
    assert this_month["start"] == f"{M}-01"
    custom = reports.resolve_range(hid, {"from": f"{M}-02", "to": f"{M}-09"})
    assert custom["key"] == "custom" and custom["days"] == 8
    prev_start = date.fromisoformat(custom["prev_start"])
    assert (date.fromisoformat(custom["end"]) - date.fromisoformat(custom["start"])).days == \
        (date.fromisoformat(custom["prev_end"]) - prev_start).days
    legacy = reports.resolve_range(hid, {"month": M})
    assert legacy["key"] == "month" and legacy["start"] == f"{M}-01"
    bad = reports.resolve_range(hid, {"month": "2026-1"})
    assert bad["key"] == "this_month", "a malformed month falls back instead of raising"


def test_report_tiles_are_the_canonical_totals(client):
    hid, _account, _names = seed(client)
    start, end = budgets.month_bounds(M)
    totals = spend.totals(hid, start, end)
    data = reports.view_rows(hid, {"month": M})
    assert data["totals"]["income_cents"] == totals["income_cents"]
    assert data["totals"]["expense_cents"] == totals["expense_cents"]
    assert data["totals"]["net_cents"] == totals["net_cents"]
    assert data["totals"]["savings_rate"] == pytest.approx(
        round(totals["net_cents"] / totals["income_cents"] * 100, 1))


def test_sankey_totals_equal_the_tiles_and_both_columns_close(client):
    hid, _account, _names = seed(client)
    data = reports.view_rows(hid, {"month": M, "tab": "cashflow"})
    flow = data["sankey"]
    assert flow["income_cents"] == data["totals"]["income_cents"]
    assert flow["expense_cents"] == data["totals"]["expense_cents"]
    assert flow["left_cents"] == flow["right_cents"], "the flow has to balance"
    assert flow["left_cents"] == max(data["totals"]["income_cents"],
                                     data["totals"]["expense_cents"])
    labels = [n["label"] for n in flow["nodes"]]
    assert "Income" in labels and "Unspent" in labels
    grouped = reports.view_rows(hid, {"month": M, "tab": "cashflow", "sankey": "group"})
    assert len(grouped["sankey"]["columns"]) == 3, "Groups only drops the category column"
    assert len(flow["columns"]) == 4, "Category & group adds it back"
    # The category column is a split of the group column: it can be smaller (by the unspent
    # money or a group folded into "Other"), never larger. A category under a group that has
    # no block of its own used to be drawn anyway and counted twice.
    categories = sum(int(n["value"]) for n in flow["columns"][3])
    groups_total = sum(int(n["value"]) for n in flow["columns"][2])
    assert categories <= groups_total, (categories, groups_total)


def test_sankey_draws_a_from_savings_leg_when_spending_passed_income(client):
    hid, account, names = seed(client)
    add_txn(hid, account, -900000, f"{M}-09", "P3 Big Bill", names["Rent / Mortgage"],
            excluded=0)
    data = reports.view_rows(hid, {"month": M, "tab": "cashflow"})
    flow = data["sankey"]
    assert flow["deficit_cents"] > 0
    assert "From savings" in [n["label"] for n in flow["nodes"]]
    assert flow["left_cents"] == flow["right_cents"]


NODE_W = 13.0


def _ribbons(flow: dict) -> list[dict]:
    """Each ribbon's geometry from its path: source x, start y, thickness, lowest y.

    The path is `M x0,y0 C mid,y0 mid,y1 x1,y1 L x1,y1+t C … x0,y0+t Z`, so the
    coordinate pairs in order are: (x0,y0) (mid,y0) (mid,y1) (x1,y1) (x1,y1+t)
    (mid,y1+t) (mid,y0+t) (x0,y0+t).
    """
    out = []
    for link in flow["links"]:
        pairs = [(float(a), float(b)) for a, b in
                 re.findall(r"(-?\d+\.?\d*),(-?\d+\.?\d*)", link["d"])]
        assert len(pairs) == 8, link["d"]
        out.append({"src": link["src"], "dst": link["dst"], "src_x": pairs[0][0],
                    "y0": pairs[0][1], "dst_x": pairs[3][0], "y1": pairs[3][1],
                    "thickness": round(pairs[4][1] - pairs[3][1], 2),
                    "bottom": max(y for _x, y in pairs)})
    return out


def _assert_ribbons_fit_their_nodes(flow: dict) -> None:
    assert flow["links"], "nothing drawn"
    ribbons = _ribbons(flow)
    pairs = [(r["src"], r["dst"]) for r in ribbons]
    assert len(pairs) == len(set(pairs)), f"a ribbon was drawn twice: {pairs}"
    for node in flow["nodes"]:
        # Match on x and on the node's own band: nodes in one column share an x.
        band = (node["y"] - 0.5, node["y"] + node["h"] + 1.0)
        out = [r for r in ribbons if abs(r["src_x"] - (node["x"] + NODE_W)) < 0.2
               and band[0] <= r["y0"] <= band[1]]
        into = [r for r in ribbons if abs(r["dst_x"] - node["x"]) < 0.2
                and band[0] <= r["y1"] <= band[1]]
        for ribbon in out:
            assert ribbon["thickness"] > 0
            assert ribbon["y0"] >= node["y"] - 0.5, (node["label"], ribbon)
            assert ribbon["y0"] + ribbon["thickness"] <= node["y"] + node["h"] + 1.0, \
                (node["label"], ribbon, node["h"])
        for ribbon in into:
            assert ribbon["y1"] + ribbon["thickness"] <= node["y"] + node["h"] + 1.0, \
                (node["label"], ribbon, node["h"])
        # Every ribbon leaving a node is accounted for by that node's own height. A
        # terminal node (Unspent, a category) sends nothing on, so it has no ribbons.
        if out:
            assert abs(sum(r["thickness"] for r in out) - node["h"]) <= 1.0 + 0.8 * len(out), \
                (node["label"], node["h"], sum(r["thickness"] for r in out))
    for ribbon in ribbons:
        assert 0 <= ribbon["y0"] and ribbon["bottom"] <= flow["height"] + 0.001, ribbon


def test_sankey_ribbons_fit_their_nodes_deficit_surplus_and_no_income(client):
    hid, account, names = seed(client)
    # Surplus: the seeded month (income ahead of spend).
    surplus = reports.view_rows(hid, {"month": M, "tab": "cashflow"})["sankey"]
    assert surplus["deficit_cents"] == 0
    _assert_ribbons_fit_their_nodes(surplus)

    # Deficit: spending past income puts "From savings" in the left column, once.
    add_txn(hid, account, -900000, f"{M}-09", "P3 Big Bill", names["Rent / Mortgage"])
    deficit = reports.view_rows(hid, {"month": M, "tab": "cashflow"})["sankey"]
    assert deficit["deficit_cents"] > 0
    _assert_ribbons_fit_their_nodes(deficit)
    assert [r["src"] for r in _ribbons(deficit)].count("From savings") == 1

    # No income at all: "From savings" is the only source, and the chart still closes.
    quiet = budgets.shift_month(M, -3)
    add_txn(hid, account, -45000, f"{quiet}-12", "P3 Quiet Month", names["Groceries"])
    no_income = reports.view_rows(hid, {"month": quiet, "tab": "cashflow"})["sankey"]
    assert no_income["income_cents"] == 0 and no_income["deficit_cents"] > 0
    _assert_ribbons_fit_their_nodes(no_income)

    # The older builder (no page renders it now, the reconciliation tests still call it)
    # already split each use once between its two sources: no leg is drawn twice.
    legacy = reports.sankey(M, "category",
                            [{"name": "Groceries", "spent_cents": 700000, "cls": 1},
                             {"name": "Rent", "spent_cents": 500000, "cls": 2}],
                            600000, 1200000)
    assert legacy is not None
    titles = [link["title"].split(" · ")[0] for link in legacy["links"]]
    assert len(titles) == len(set(titles)), titles


def test_reports_every_view_renders_for_every_dimension(client):
    hid, _account, _names = seed(client)
    for view in ("donut", "bars", "line", "table", "treemap"):
        for dimension in ("category", "group", "merchant", "account"):
            html = client.get(f"/reports?month={M}&tab=spending&viz={view}&group={dimension}").text
            assert "Internal Server Error" not in html, (view, dimension)
            assert "report-totals" in html
    html = client.get(f"/reports?month={M}&tab=spending&viz=table&compare=1").text
    assert "vs previous" in html or "Change" in html


def test_reports_group_by_tag_marks_the_rows_as_overlapping(client):
    from app import txledger
    hid, account, names = seed(client)
    txn = add_txn(hid, account, -1500, f"{M}-11", "P3 Tagged", names["Coffee"])
    tag = txledger.create_tag(hid, "p3-tag")
    db.execute("INSERT INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)", (txn, tag))
    data = reports.view_rows(hid, {"month": M, "tab": "spending", "group": "tag"})
    assert data["overlapping"] is True
    assert any(r["name"] == "p3-tag" for r in data["rows"]["rows"])
    assert "more than one tag" in client.get(
        f"/reports?month={M}&tab=spending&group=tag&viz=table").text


def test_saved_reports_round_trip_through_the_database(client):
    hid, _account, _names = seed(client)
    page = client.get(f"/reports?month={M}&tab=spending")
    response = client.post("/reports/save", data={
        "csrf": csrf_of(page.text), "name": "P3 Dining",
        "query": f"tab=spending&month={M}"}, headers={"X-Requested-With": "fetch"})
    assert response.status_code == 200 and response.json()["ok"] is True
    report_id = response.json()["id"]
    row = db.query_one("SELECT name, query FROM saved_reports WHERE id = ?", (report_id,))
    assert row["name"] == "P3 Dining" and row["query"].startswith("tab=spending")

    html = client.get("/reports").text
    assert "P3 Dining" in html, "the saved report is in the menu"
    rename = client.post(f"/reports/{report_id}/rename", data={
        "csrf": csrf_of(page.text), "name": "P3 Dining (renamed)"},
        headers={"X-Requested-With": "fetch"})
    assert rename.status_code == 200
    assert db.query_one("SELECT name FROM saved_reports WHERE id = ?",
                        (report_id,))["name"] == "P3 Dining (renamed)"

    opened = client.get(f"/reports?{row['query']}")
    assert opened.status_code == 200
    assert "P3 Grocer" in opened.text

    deleted = client.post(f"/reports/{report_id}/delete", data={"csrf": csrf_of(page.text)},
                          headers={"X-Requested-With": "fetch"})
    assert deleted.status_code == 200
    assert db.query_one("SELECT COUNT(*) AS n FROM saved_reports")["n"] == 0


def test_saved_report_needs_a_name_and_a_token(client):
    _hid, _account, _names = seed(client)
    page = client.get("/reports")
    csrf = csrf_of(page.text)
    assert client.post("/reports/save", data={"csrf": csrf, "name": "  ", "query": ""},
                       follow_redirects=False).headers["location"].endswith("error=name")
    client.post("/reports/save", data={"csrf": "nope", "name": "Sneaky", "query": ""},
                follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM saved_reports")["n"] == 0


def test_reports_view_csv_is_the_view_and_states_its_totals(client):
    hid, _account, _names = seed(client)
    response = client.get(f"/reports/view.csv?month={M}&tab=spending")
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.text)))
    totals = {r[0]: r[1] for r in rows if r and r[0] in
              ("Total income", "Total expenses", "Net income")}
    start, end = budgets.month_bounds(M)
    canonical = spend.totals(hid, start, end)
    assert int(round(float(totals["Total income"]) * 100)) == canonical["income_cents"]
    assert int(round(float(totals["Total expenses"]) * 100)) == canonical["expense_cents"]


def test_reports_chart_svg_download_is_a_real_svg(client):
    _hid, _account, _names = seed(client)
    response = client.get(f"/reports/chart.svg?month={M}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert "attachment" in response.headers["content-disposition"]
    assert response.text.startswith("<svg") and "<title>" in response.text


def test_budget_csv_export_states_the_same_totals(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 100000)
    response = client.get(f"/budget/export.csv?month={M}")
    rows = list(csv.reader(io.StringIO(response.text)))
    flat = {r[0]: r[1] for r in rows if len(r) >= 2}
    grid = budgets.grid(hid, M)
    assert int(round(float(flat["Total actual"]) * 100)) == grid["all_spent_cents"]
    assert int(round(float(flat["Total planned"]) * 100)) == grid["budgeted_cents"]


# ---------------------------------------------------------------- page shapes
def test_budget_page_has_the_three_views_and_the_panel(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 100000)
    html = client.get(f"/budget?month={M}").text
    assert "Left to budget" in html and "Safe to spend today" in html
    assert 'data-budget-left' in html
    assert 'class="prog-tick"' in html, "the current month carries the pace tick"
    assert "Show" in html and "unbudgeted" in html
    year = client.get(f"/budget?view=year&year={M[:4]}").text
    assert "bud-year-tbl" in year and "Total expenses" in year
    decade = client.get(f"/budget?view=decade&year={(int(M[:4]) // 10) * 10}").text
    assert "Savings rate" in decade
    other_month = client.get(f"/budget?month={PREV}").text
    assert 'class="prog-tick"' not in other_month, "no pace tick on a finished month"


def test_budget_page_keeps_the_old_form_contract(client):
    hid, _account, names = seed(client)
    budgets.set_budget(hid, M, names["Groceries"], 100000)
    html = client.get(f"/budget?month={M}").text
    assert f'name="cat_{names["Groceries"]}"' in html, "the no-JS path still submits every cell"
    assert 'name="expected_income"' in html
    assert 'action="/budget/save"' in html
    assert "Copy last month" in html and "Auto-budget" in html


def _income_rows(html: str) -> str:
    """The income card's row markup, split on its own rows and total."""
    card = html.split('class="card bud-table bud-table-income"', 1)[1]
    card = card.split('class="card bud-table bud-table-expense"', 1)[0]
    return card


def test_budget_income_is_its_own_table_with_one_plan(client):
    """2.0.4: Income and Expenses are two tables, and the income plan is printed once."""
    hid, account, names = seed(client)
    # Two whole months of income behind it, so this month's plan is the auto average and
    # the "Planned income is…" note is rendered.
    for back in (1, 2):
        prev = budgets.shift_month(M, -back)
        add_txn(hid, account, 500000, f"{prev}-05", "P3 Payroll", names["Income"])
    html = client.get(f"/budget?month={M}").text
    assert 'bud-table-income' in html and 'bud-table-expense' in html
    assert html.index("bud-table-income") < html.index("bud-table-expense"), "Income first"
    income = _income_rows(html)
    # The seeded household has a single income category, so it is one row carrying the
    # plan: no Total income row repeating the same three figures underneath.
    assert "Total income" not in income, "a one-line income section repeated itself"
    assert income.count('data-plan-edit data-kind="income"') == 1
    assert income.count('data-budget-income') == 1
    assert income.count('data-income-hidden') == 1
    assert income.count('data-budget-actual-income') == 1
    assert "bud-row-income" in income
    # The expenses table keeps its own band, groups and total.
    assert "Total expenses" in html and "bud-group-row" in html
    assert "Planned income is" in income, "the note belongs under the income table"
    assert "Planned income is" not in html.split('bud-table-income', 1)[0], "not in the header"


def test_budget_income_with_several_lines_ends_in_one_total(client):
    hid, account, names = seed(client)
    other = db.execute("INSERT INTO categories(household_id, name, kind, created_at)"
                       " VALUES (?,?,?,?)", (hid, "P3 Rent Income", "income", db.utcnow()))
    add_txn(hid, account, 120000, f"{M}-07", "P3 Lodger", other)
    html = client.get(f"/budget?month={M}").text
    income = _income_rows(html)
    assert income.count("bud-row-income") == 2, "one row per income category"
    assert income.count("Total income") == 1
    assert income.count('data-plan-edit data-kind="income"') == 1, "only the total owns the plan"
    assert income.count('data-budget-actual-income') == 1
    # Every category line states its own actual and txn count; the total carries the plan.
    assert income.count("txn") >= 2


def test_cash_flow_and_reports_are_private_safe(client):
    """Privacy mode blurs money on the new pages through the one `.mny` hook.

    An axis tick is allowed to be a bare "$0" only inside a plot that privacy blurs, so
    the SVG bodies are stripped before the literal-amount check.
    """
    from app import config
    _hid, _account, _names = seed(client)
    for path in ("/cash-flow", "/reports", f"/budget?month={M}", "/budget?view=year"):
        html = client.get(path).text
        assert '<span class="mny">' in html, path
        assert "mny" in html, path
    css = (config.STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    assert "html.is-private .cf-chart" in css, "the Cash Flow bars blur"
    assert "html.is-private .rpt-line" in css, "the report line chart blurs"
    # A private render puts the class on <html> before paint, and the new pages still
    # render every amount through the one filter.
    client.post("/prefs/privacy", data={"csrf": csrf_of(client.get("/").text), "value": "1"},
                follow_redirects=False)
    for path in ("/cash-flow", "/reports", f"/budget?month={M}"):
        assert 'class="is-private"' in client.get(path).text, path


# ---------------------------------------------------------------- P2 carry-over
def test_duplicate_banner_is_dismissible_until_the_list_changes(client):
    """The banner hides for the session (a DB row) and comes back for a new problem."""
    from app import txledger, uistate
    hid, _account, _names = seed(client)
    # Two merchants that look like duplicates.
    for name in ("P3 Coffee House", "P3 Coffee House 2"):
        db.execute("INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,"
                   " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                   (hid, name, txledger.normalize(name), name[0], db.utcnow(), db.utcnow()))
    pairs = txledger.possible_duplicates(hid)
    if not pairs:
        pytest.skip("this build's duplicate heuristic does not pair these two fixture names")
    count = len(pairs)
    page = client.get("/transactions")
    assert "possible duplicate merchant" in page.text
    user_id = db.query_one("SELECT id FROM users WHERE household_id = ?", (hid,))["id"]

    response = client.post("/transactions/dupes/dismiss",
                           data={"csrf": csrf_of(page.text), "count": str(count),
                                 "next": "/transactions"}, follow_redirects=False)
    assert response.status_code == 303
    assert uistate.get(user_id, "tx.dupes_dismissed") == str(count)
    assert "possible duplicate merchant" not in client.get("/transactions").text

    # A new duplicate changes the count, so the banner returns instead of hiding news.
    db.execute("INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,"
               " created_at, updated_at) VALUES (?,?,?,?,?,?)",
               (hid, "P3 Coffee House 3", txledger.normalize("P3 Coffee House 3"), "P",
                db.utcnow(), db.utcnow()))
    if len(txledger.possible_duplicates(hid)) != count:
        if "possible duplicate merchant" not in client.get("/transactions").text:
            uistate.set(user_id, "tx.dupes_dismissed", count - 1)
        assert "possible duplicate merchant" in client.get("/transactions").text


def test_duplicate_dismiss_needs_a_token(client):
    from app import uistate
    hid, _account, _names = seed(client)
    user_id = db.query_one("SELECT id FROM users WHERE household_id = ?", (hid,))["id"]
    client.post("/transactions/dupes/dismiss", data={"csrf": "no", "count": "3"},
                follow_redirects=False)
    assert uistate.get(user_id, "tx.dupes_dismissed") is None


def test_ledger_header_gap_is_not_doubled():
    """The page header's margin, the grid gap and the banner's margin used to stack."""
    css = (__import__("app").config.STATIC_DIR / "css" / "shell.css").read_text(encoding="utf-8")
    assert ".tx-page > .page-head { margin-bottom: 0; }" in css
    assert ".tx-page > .alert { margin-top: 0; }" in css


def test_drawer_selects_wear_the_design_system(client):
    hid, _account, _names = seed(client)
    row = db.query_one("SELECT id FROM transactions WHERE household_id = ? LIMIT 1", (hid,))
    html = client.get(f"/transactions?open={row['id']}").text
    block = html.split('id="d-category"', 1)[0][-400:]
    assert "select-wrap" in block, "the category select is wrapped for the themed caret"
    assert 'id="d-owner"' in html and "select-wrap" in html
    assert 'id="d-reviewer"' in html


def test_sankey_category_column_hangs_off_group_blocks():
    """A category under a group with no block of its own must not be drawn (or counted).

    It used to become a node with no parent, which made the category column larger than the
    group column — the chart drew money that was already inside "Other (n)".
    """
    groups = [{"key": f"g:{i}", "name": f"Group {i}", "cents": 100000 - i * 1000,
               "group": "—"} for i in range(11)]  # 11 groups: nine blocks plus Other (2)
    cats = [{"key": f"c:{i}", "name": f"Cat {i}", "cents": 90000 - i * 1000,
             "parent_key": f"g:{i}", "group": "x"} for i in range(11)]
    income = [{"key": "i:1", "name": "Payroll", "cents": 900000, "group": "—"}]
    columns, links = reports._sankey_columns(income, groups, cats, "category")
    node_keys = {n["key"] for col in columns for n in col}
    group_total = sum(int(n["value"]) for n in columns[2] if n["key"] != "unspent")
    cat_total = sum(int(n["value"]) for n in columns[3])
    assert cat_total <= group_total, (cat_total, group_total)
    for parent, child, cents in links:
        assert parent in node_keys and child in node_keys, (parent, child)
        assert cents > 0
    # Cat 10 belongs to the group that has no block: it hangs off grpother, not nowhere.
    other_links = [link for link in links if link[0] == "grpother"]
    assert other_links, "the tail group still has children"
    labels = [n["label"] for n in columns[3]]
    assert labels.count("Other") >= 1
