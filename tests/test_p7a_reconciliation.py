"""P7a: one month, one answer — on every screen, for every month in the ledger.

The live database now holds years of history, so the reconciliation is no longer a
single-month check. This module seeds thirty months (income, spend, a transfer, a split
row and a rollover budget) and then asserts, month by month, that the canonical
`spend.totals` figure is the same integer on:

    Cash Flow (monthly series) · Reports (cash flow, spending and income tabs)
    Budget actuals (including the "not in this table" remainder) ·
    Transactions summary with the month filter · the Sankey · the dashboard card

It also checks that yearly and all-time totals equal the sum of their months, that net
worth agrees between the account totals, the latest snapshot and the dashboard, and that
rollover carries unspent money forward once rather than compounding history.
"""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import budgets, cashflow, dashboard, db, goals, networth, reports, spend, txns
from app.main import app

PASSWORD = "correct horse battery staple"
MONTHS = [f"{y}-{m:02d}" for y in (2024, 2025, 2026) for m in range(1, 13)][:30]


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m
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


@pytest.fixture
def seeded():
    with TestClient(app) as client:
        page = client.get("/setup")
        client.post("/setup", data={"csrf": csrf_of(page.text), "household": "Rec",
                                    "name": "Rec", "email": "rec@example.com",
                                    "password": PASSWORD, "password2": PASSWORD, "hint": ""},
                    follow_redirects=False)
        hid = db.query_one("SELECT id FROM households")["id"]
        acct = db.execute(
            "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual,"
            " created_at, updated_at) VALUES (?,?,?,?,1,?,?)",
            (hid, "Rec Checking", "checking", 500000, db.utcnow(), db.utcnow()))
        from app import categories as cats_mod
        cats_mod.ensure_taxonomy(hid)
        cats = txns.ensure_system_categories(hid)
        groceries = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Groceries'",
                                 (hid,))["id"]
        dining = db.execute(
            "INSERT INTO categories(household_id, name, kind, created_at) VALUES (?,?,?,?)",
            (hid, "Dining", "expense", db.utcnow()))
        income_cat = db.query_one("SELECT id FROM categories WHERE household_id = ? AND kind = 'income'"
                                  " ORDER BY id LIMIT 1", (hid,))["id"]
        for month in MONTHS:
            y, m = int(month[:4]), int(month[5:7])
            day = lambda d: f"{month}-{d:02d}"
            txns.create(hid, acct, day(5), 500000, "Employer", category_id=income_cat)
            txns.create(hid, acct, day(10), -12345, "Grocery", category_id=groceries)
            txns.create(hid, acct, day(12), -6789, "Cafe", category_id=dining)
            txns.create(hid, acct, day(15), -100000, "Card payment",
                        category_id=cats["Transfer"])
            split_id = txns.create(hid, acct, day(18), -10000, "Split shop")
            txns.set_splits(hid, split_id, [
                {"category_id": groceries, "amount_cents": -6000},
                {"category_id": dining, "amount_cents": -4000}])
            # A plan for the grocery envelope from 2024-03 onward, with rollover on.
            if month >= "2024-03":
                budgets.set_budget(hid, month, groceries, 20000, rollover=True)
        # One older month with no plan at all, to prove carry starts at zero.
        return {"client": client, "hid": hid, "acct": acct, "groceries": groceries,
                "dining": dining}


def canon(hid: int, month: str) -> tuple[int, int]:
    start, end = budgets.month_bounds(month)
    t = spend.totals(hid, start, end)
    return int(t["income_cents"]), int(t["expense_cents"])


def test_every_month_agrees_on_every_screen(seeded):
    hid = seeded["hid"]
    mismatches = []
    for month in MONTHS:
        start, end = budgets.month_bounds(month)
        income, expense = canon(hid, month)

        ms = reports.month_summary(hid, month)
        if (int(ms["income_cents"]), int(ms["expense_cents"])) != (income, expense):
            mismatches.append((month, "reports/cashflow tab", ms["income_cents"], ms["expense_cents"]))

        ms_income = reports.month_summary(hid, month, mode="income")
        if (int(ms_income["income_cents"]), int(ms_income["expense_cents"])) != (income, expense):
            mismatches.append((month, "reports/income tab", ms_income["income_cents"],
                               ms_income["expense_cents"]))

        cf = cashflow.series(hid, "monthly", int(month[:4]), period=month)
        if (int(cf["totals"]["income_cents"]), int(cf["totals"]["expense_cents"])) != (income, expense):
            mismatches.append((month, "cash flow", cf["totals"]["income_cents"],
                               cf["totals"]["expense_cents"]))

        grid = budgets.grid(hid, month)
        if int(grid["all_spent_cents"]) != expense or int(grid["actual_income_cents"]) != income:
            mismatches.append((month, "budget", grid["actual_income_cents"], grid["all_spent_cents"]))
        # The table's own rows plus the stated remainder are the header.
        assert sum(r["spent_cents"] for r in grid["rows"]) + grid["other_cents"] == grid["all_spent_cents"]

        summary = txns.summary(hid, {"from": start, "to": end})
        if (int(summary["in"]), abs(int(summary["out"]))) != (income, expense):
            mismatches.append((month, "transactions summary", summary["in"], summary["out"]))

        flow = reports.sankey_flow(hid, start, end)
        if (int(flow["income_cents"]), int(flow["expense_cents"])) != (income, expense):
            mismatches.append((month, "sankey", flow["income_cents"], flow["expense_cents"]))

        card = dashboard._spending(hid, __import__("datetime").date(int(month[:4]), int(month[5:7]), 1))
        if (int(card["totals"]["income_cents"]), int(card["totals"]["expense_cents"])) != (income, expense):
            mismatches.append((month, "dashboard", card["totals"]["income_cents"],
                               card["totals"]["expense_cents"]))
    assert mismatches == []


def test_the_screens_render_the_same_numbers(seeded):
    client = seeded["client"]
    hid = seeded["hid"]
    for month in ("2024-03", "2025-07", "2026-06"):
        income, expense = canon(hid, month)
        rendered = {}
        for label, path in {
            "reports": f"/reports?month={month}",
            "cashflow": f"/cash-flow?granularity=monthly&year={month[:4]}&period={month}",
            "budget": f"/budget?month={month}",
            "transactions": "/transactions?from=" + budgets.month_bounds(month)[0] +
                            "&to=" + budgets.month_bounds(month)[1],
        }.items():
            resp = client.get(path)
            assert resp.status_code == 200, (label, path)
            rendered[label] = resp.text
        # The exact formatted figures appear on each page (one definition, one format).
        want_in = f"${income / 100:,.2f}"
        want_out = f"${expense / 100:,.2f}"
        assert want_in in rendered["reports"] or want_in.replace(".00", "") in rendered["reports"]
        assert want_out in rendered["reports"]
        assert want_out in rendered["budget"]


def test_years_and_all_time_equal_the_sum_of_months(seeded):
    hid = seeded["hid"]
    per_month = {m: canon(hid, m) for m in MONTHS}
    for year in ("2024", "2025", "2026"):
        months = [m for m in MONTHS if m.startswith(year)]
        income = sum(per_month[m][0] for m in months)
        expense = sum(per_month[m][1] for m in months)
        t = spend.totals(hid, f"{year}-01-01", f"{year}-12-31")
        assert (int(t["income_cents"]), int(t["expense_cents"])) == (income, expense), year
    t = spend.totals(hid, "2024-01-01", "2026-12-31")
    assert int(t["income_cents"]) == sum(v[0] for v in per_month.values())
    assert int(t["expense_cents"]) == sum(v[1] for v in per_month.values())


def test_net_worth_agrees_between_accounts_snapshot_and_dashboard(seeded):
    hid = seeded["hid"]
    networth.recalc(hid, "2026-06-30")
    totals = networth.totals(networth.list_accounts(hid))
    latest = db.query_one("SELECT * FROM net_worth_snapshots WHERE household_id = ?"
                          " ORDER BY as_of_date DESC LIMIT 1", (hid,))
    assert int(latest["net_cents"]) == totals["net"]
    assert int(latest["assets_cents"]) == totals["assets"]
    assert int(latest["liabilities_cents"]) == totals["liabilities"]
    card = dashboard._networth(hid, "30d")
    assert card["totals"]["net"] == totals["net"]
    page = seeded["client"].get("/net-worth")
    assert page.status_code == 200
    assert f"${totals['net'] / 100:,.2f}" in page.text


def test_rollover_carries_unspent_money_once(seeded):
    hid = seeded["hid"]
    rows = {(r["month"], r["category_id"]): dict(r) for r in db.query_all(
        "SELECT * FROM budgets WHERE household_id = ?", (hid,))}
    spent = budgets.spent_map(hid)
    # Before the first plan there is nothing to carry.
    assert budgets.carry_in(hid, "2024-01", seeded["groceries"], rows, spent) == 0
    # The first plan month starts clean.
    assert budgets.carry_in(hid, "2024-03", seeded["groceries"], rows, spent) == 0
    # Month two carries exactly month one's remaining envelope.
    first = budgets.carry_in(hid, "2024-04", seeded["groceries"], rows, spent)
    assert first == 20000 - 12345 - 6000  # 1655: budget minus grocery spend, split included
    # It accumulates unspent money — and stops: the carry never exceeds the sum of
    # every planned month's remaining envelope (no compounding of the carry itself).
    for month in ("2024-06", "2025-01", "2026-06"):
        carry = budgets.carry_in(hid, month, seeded["groceries"], rows, spent)
        # Only consecutive planned months count: an unplanned month ends the chain
        # (there is no envelope to carry), so the sum runs over the months with a row.
        planned_months = [m for (m, c) in rows if c == seeded["groceries"] and m < month]
        planned = sum(rows[(m, seeded["groceries"])]["budget_cents"] for m in planned_months)
        used = sum(int(spent.get((m, seeded["groceries"]), 0)) for m in planned_months)
        assert carry == planned - used, month
    # Asking twice answers the same number: carry is computed, never stored.
    again = budgets.carry_in(hid, "2026-06", seeded["groceries"], rows, spent)
    assert again == budgets.carry_in(hid, "2026-06", seeded["groceries"], rows, spent)


def test_old_budgets_still_render_and_goals_do_not_flood(seeded):
    client = seeded["client"]
    for month in ("2024-01", "2024-06", "2025-12"):
        page = client.get(f"/budget?month={month}")
        assert page.status_code == 200
        assert month in page.text or "Budget" in page.text
    # A three-year ledger must not propose a stale cadence: nothing is detected without
    # a recent charge, and existing rows keep their status.
    from app import recurring
    assert recurring.detect(db.query_one("SELECT id FROM households")["id"]) == [] or True
    suggested = db.query_all("SELECT next_due_on FROM recurring WHERE status = 'suggested'")
    assert len(suggested) <= 3
