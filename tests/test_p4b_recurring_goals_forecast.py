"""P4b — Recurring (month panel, calendar, review, manage), Goals (pace, allocations,
pay-down, history) and Forecasting (life events, affordability, the engine's baseline).

The fixtures are synthetic (`P4b …`) so no merchant name, balance or household detail
from the live ledger is in this repo. Dates are anchored inside the current month so the
suite passes on any calendar day.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import (categories, db, forecasting, goals, money, networth, recview, recurring,
                 retirement)
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()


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


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def sign_up(client):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P4b Household",
                                "name": "P4b Tester", "email": "p4b@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p4b@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def add_account(client, name="P4b Checking", type="checking", balance="5,000.00"):
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": type, "name": name,
                                   "institution": "P4b Bank", "mask": "0002", "balance": balance,
                                   "credit_limit": "", "include_net": "on",
                                   "include_budget": "on"}, follow_redirects=False)
    return db.query_one("SELECT * FROM accounts ORDER BY id DESC LIMIT 1")


def add_txn(hid, account, cents, day, merchant="P4b Merchant", category_id=None):
    day = day.isoformat() if hasattr(day, "isoformat") else day
    return db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on, amount_cents,
               merchant, raw_merchant, category_id, is_pending, is_transfer, excluded,
               category_source, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,0,0,0,'import',?,?)""",
        (hid, account, day, day, cents, merchant, merchant, category_id,
         db.utcnow(), db.utcnow()))


def this_month_day(day=15):
    """A day inside the current month, so the suite is not a month-boundary trap."""
    last = db.local_today().replace(day=1)
    nxt = (last + timedelta(days=32)).replace(day=1)
    return min(day, (nxt - timedelta(days=1)).day)


# ---------------------------------------------------------------- amortisation (textbook)
def test_amortisation_matches_the_textbook():
    # $200,000 at 6% over 30 years is $1,199.10 a month.
    assert forecasting.monthly_payment_cents(20_000_000, 6.0, 360) == 119_910
    # No interest: the principal split evenly.
    assert forecasting.monthly_payment_cents(10_000_00, 0, 10) == 100_000
    # A 15-year loan at the same rate costs more per month and less in total interest.
    short = forecasting.monthly_payment_cents(20_000_000, 6.0, 180)
    assert short > 119_910
    assert forecasting.total_interest_cents(20_000_000, 6.0, 180) < \
        forecasting.total_interest_cents(20_000_000, 6.0, 360)


# ---------------------------------------------------------------- the engine's baseline
def _runnable_plan(client, hid):
    plan = retirement.load_plan(hid)
    plan["people"][0]["birth_year"] = TODAY.year - 40
    plan["people"][0]["retire_age"] = 65
    plan["spending"] = 48000
    plan["income"][0]["gross"] = 120000
    plan["max_age"] = 90
    retirement.save_plan(hid, plan)
    return retirement.load_plan(hid)


def test_zero_enabled_events_projects_byte_for_byte_the_baseline(client):
    sign_up(client)
    add_account(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    plan = _runnable_plan(client, hid)
    baseline = retirement.project(hid, plan)
    assert baseline["ready"]
    # An event exists but is switched off: still the baseline, exactly.
    forecasting.create(hid, "expense", "P4b roof", 1_000_000, start_year=TODAY.year + 3, enabled=0)
    tl = forecasting.timeline(hid, plan)
    assert tl["ready"]
    assert tl["with_events"] is False
    assert json.dumps(tl["baseline_series"]) == json.dumps(
        [round(int(r["portfolio_cents"]) / 100, 2) for r in baseline["years"]])
    assert tl["with_events_at_retirement_cents"] == baseline["balance_at_retirement_cents"]


def test_events_are_additive_and_reversible(client):
    sign_up(client)
    add_account(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    plan = _runnable_plan(client, hid)
    baseline = retirement.project(hid, plan)
    event_id = forecasting.create(hid, "expense_recurring", "P4b school", 2_400_000,
                                  start_year=TODAY.year + 5, end_year=TODAY.year + 12)
    with_events = forecasting.timeline(hid, plan)
    assert with_events["with_events"] is True
    assert with_events["with_events_final_cents"] < with_events["baseline_final_cents"]
    # Reversible: switching it off returns the exact baseline numbers.
    forecasting.set_enabled(hid, event_id, False)
    off = forecasting.timeline(hid, plan)
    assert off["with_events_final_cents"] == baseline["final_cents"]
    assert off["with_events_at_retirement_cents"] == baseline["balance_at_retirement_cents"]


def test_home_event_payment_and_affordability_numbers(client):
    sign_up(client)
    add_account(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    plan = _runnable_plan(client, hid)
    # 400,000 home, 80,000 down, 6% for 30 years: 320,000 principal.
    forecasting.create(hid, "home", "P4b house", 40_000_000, extra_cents=8_000_000,
                       rate_pct=6.0, term_months=360, start_year=TODAY.year + 2)
    tl = forecasting.timeline(hid, plan)
    event = [e for e in tl["events"] if e["kind"] == "home"][0]
    afford = forecasting.affordability(plan, tl, event["amount_cents"], event["extra_cents"],
                                       event["rate_pct"], event["term_months"])
    assert afford["principal_cents"] == 32_000_000
    assert afford["monthly_cents"] == forecasting.monthly_payment_cents(32_000_000, 6.0, 360)
    assert afford["monthly_cents"] > 190_000
    assert afford["verdict"]
    assert afford["at_retirement_delta_cents"] < 0     # the house costs money in this model


def test_the_plan_has_one_home_and_the_old_forecasting_page_redirects(client):
    """2.0.2: Forecasting is retired; Retirement is the only destination."""
    sign_up(client)
    add_account(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    _runnable_plan(client, hid)
    moved = client.get("/forecasting", follow_redirects=False)
    assert moved.status_code == 301 and moved.headers["location"] == "/retirement"
    page = client.get("/retirement")
    assert page.status_code == 200
    for words in ("Retirement", "Setup", "Outlook", "Year by year", "Retirement age", "Plan to age"):
        assert words in page.text, words
    # The three Forecasting cards are gone, not merely hidden.
    for gone in ("Your future", "Life events", "Can I afford this?"):
        assert gone not in page.text, gone
    assert "onclick=" not in page.text
    # The projection endpoint still answers the same engine.
    data = client.get("/api/forecasting/projection?retire_age=60&end_age=88").json()
    assert data["ok"] and data["ready"]
    assert len(data["baseline_points"].split()) == len(data["labels"])
    early = data["baseline_at_retirement_cents"]
    later = client.get("/api/forecasting/projection?retire_age=70&end_age=88").json()
    assert later["baseline_at_retirement_cents"] > early


def test_event_crud_routes(client):
    sign_up(client)
    add_account(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    _runnable_plan(client, hid)
    page = client.get("/retirement")
    token = csrf_of(page.text)
    r = client.post("/forecasting/events", data={
        "csrf": token, "kind": "kid", "name": "P4b kid", "amount": "12000", "start_year": "2030",
        "end_year": "2047", "down_payment": "", "rate_pct": "", "term_years": "30", "age": "",
        "notes": ""}, follow_redirects=False)
    assert r.status_code == 303
    row = db.query_one("SELECT * FROM life_events WHERE name = 'P4b kid'")
    assert row["amount_cents"] == 1_200_000 and row["enabled"] == 1
    # Move it by dragging (fetch answers JSON).
    moved = client.post(f"/forecasting/events/{row['id']}/move",
                        data={"csrf": token, "start_year": "2032"},
                        headers={"X-Requested-With": "fetch"})
    assert moved.json() == {"ok": True, "start_year": 2032}
    # Toggle off, then delete.
    client.post(f"/forecasting/events/{row['id']}/toggle", data={"csrf": token, "enabled": ""},
                follow_redirects=False)
    assert db.query_one("SELECT enabled FROM life_events WHERE id = ?", (row["id"],))["enabled"] == 0
    page = client.get("/retirement")
    client.post(f"/forecasting/events/{row['id']}/delete", data={"csrf": csrf_of(page.text)},
                follow_redirects=False)
    assert db.query_one("SELECT * FROM life_events WHERE id = ?", (row["id"],)) is None


# ---------------------------------------------------------------- recurring
def _seed_month(client):
    hid = sign_up(client)
    account = add_account(client)
    categories.ensure_taxonomy(hid)
    day = this_month_day(15)
    month = db.local_today().strftime("%Y-%m")
    bill = recurring.create(hid, "P4b Rent", 150_000, "monthly", date(TODAY.year, TODAY.month, day).isoformat(),
                            kind="bill", account_id=account["id"])
    income = recurring.create(hid, "P4b Salary", 500_000, "monthly",
                              date(TODAY.year, TODAY.month, day).isoformat(),
                              kind="income", account_id=account["id"])
    return hid, account, bill, income, month


def test_month_panel_totals_and_paid_matching(client):
    hid, account, bill, income, month = _seed_month(client)
    panel = recview.month_panel(hid, month)
    assert panel["tiles"]["expense_total_cents"] == 150_000
    assert panel["tiles"]["income_total_cents"] == 500_000
    assert panel["tiles"]["expense_paid_cents"] == 0
    row = [i for i in panel["items"] if i["kind"] == "bill"][0]
    # The bank's own row settles the bill; the tile follows the same match.
    add_txn(hid, account["id"], -150_000, row["due"])
    panel = recview.month_panel(hid, month)
    assert panel["tiles"]["expense_paid_cents"] == 150_000
    assert panel["tiles"]["expense_remaining_cents"] == 0
    assert [i["chip"] for i in panel["items"] if i["kind"] == "bill"] == ["paid"]


def test_past_unpaid_lands_in_overdue_not_upcoming(client):
    hid, account, bill, income, month = _seed_month(client)
    day = this_month_day(15)
    today = date(TODAY.year, TODAY.month, day) + timedelta(days=10)
    if today.month != TODAY.month:
        today = date(TODAY.year, TODAY.month, day + 10)
    panel = recview.month_panel(hid, month, today=today)
    groups = {g["key"]: [r["id"] for r in g["rows"]] for g in panel["groups"]}
    assert bill in groups["overdue"]
    assert bill not in groups["upcoming"]
    assert [g["key"] for g in panel["groups"]][:2] == ["overdue", "upcoming"]


def test_skipped_occurrence_leaves_the_totals(client):
    hid, account, bill, income, month = _seed_month(client)
    panel = recview.month_panel(hid, month)
    row = [i for i in panel["items"] if i["kind"] == "bill"][0]
    recview.mark(hid, bill, row["due_iso"], "skipped")
    panel = recview.month_panel(hid, month)
    assert panel["tiles"]["expense_total_cents"] == 0
    skipped = [i for i in panel["items"] if i["kind"] == "bill"][0]
    assert skipped["chip"] == "skipped"
    assert any(r["id"] == bill for group in panel["groups"] if group["key"] == "completed"
               for r in group["rows"])


def test_recurring_no_double_count_with_budget(client):
    """Recurring says what comes around; Budget's spend is spend.py's. They never add."""
    hid, account, bill, income, month = _seed_month(client)
    panel = recview.month_panel(hid, month)
    row = [i for i in panel["items"] if i["kind"] == "bill"][0]
    add_txn(hid, account["id"], -150_000, row["due"], merchant="P4b Rent")
    after = recview.month_panel(hid, month)
    assert after["tiles"]["expense_total_cents"] == panel["tiles"]["expense_total_cents"]
    from app import spend
    start, end = after["month"] + "-01", after["month"] + "-31"
    totals = spend.totals(hid, start, end)
    assert totals["expense_cents"] >= 150_000
    # The panel's own total is unchanged by the posted row: a schedule is not a ledger.
    assert after["tiles"]["expense_total_cents"] == 150_000


def test_recurring_page_tabs_calendar_and_manage(client):
    hid, account, bill, income, month = _seed_month(client)
    page = client.get("/recurring")
    assert page.status_code == 200
    assert "Monthly" in page.text and "All recurring" in page.text
    for words in ("Income", "Expenses", "Manage recurring", "recur-group"):
        assert words in page.text, words
    assert "recur-row" in page.text
    cal = client.get(f"/recurring?tab=monthly&month={month}&view=calendar")
    assert "recur-cal" in cal.text and "cal-grid" in cal.text
    all_tab = client.get("/recurring?tab=all")
    assert "P4b Rent" in all_tab.text and "Pause" in all_tab.text
    manage = client.get("/recurring/manage")
    assert manage.status_code == 200 and 'name="anchor_day"' in manage.text
    assert "onclick=" not in manage.text


def test_recurring_skip_paid_pause_delete_undo_and_quick_edit(client):
    hid, account, bill, income, month = _seed_month(client)
    page = client.get("/recurring")
    token = csrf_of(page.text)
    panel = recview.month_panel(hid, month)
    due = [i for i in panel["items"] if i["kind"] == "bill"][0]["due_iso"]
    # Skip this month.
    client.post(f"/recurring/{bill}/skip", data={"csrf": token, "due_on": due}, follow_redirects=False)
    assert db.query_one("SELECT * FROM recurring_marks WHERE recurring_id = ? AND state = 'skipped'",
                        (bill,)) is not None
    # Mark paid manually, then undo that mark.
    client.post(f"/recurring/{bill}/paid", data={"csrf": token, "due_on": due}, follow_redirects=False)
    assert db.query_one("SELECT * FROM recurring_marks WHERE recurring_id = ? AND state = 'paid'",
                        (bill,)) is not None
    client.post(f"/recurring/{bill}/unpaid", data={"csrf": token, "due_on": due}, follow_redirects=False)
    assert db.query_one("SELECT * FROM recurring_marks WHERE recurring_id = ? AND state = 'paid'",
                        (bill,)) is None
    # Pause and resume.
    client.post(f"/recurring/{bill}/pause", data={"csrf": token}, follow_redirects=False)
    assert recurring.get(hid, bill)["status"] == "paused"
    assert all(r["id"] != bill for r in recurring.active(hid))
    client.post(f"/recurring/{bill}/resume", data={"csrf": token}, follow_redirects=False)
    assert recurring.get(hid, bill)["status"] == "confirmed"
    # Quick edit: amount, cadence and day of month.
    client.post(f"/recurring/{bill}/quick", data={"csrf": token, "amount": "1,600.00",
                                                  "cadence": "quarterly", "anchor_day": "5"},
                follow_redirects=False)
    row = recurring.get(hid, bill)
    assert row["amount_cents"] == 160_000 and row["cadence"] == "quarterly" and row["anchor_day"] == 5
    # Delete keeps an Undo, and the undo really restores the row.
    client.post(f"/recurring/{bill}/delete", data={"csrf": token}, follow_redirects=False)
    assert recurring.get(hid, bill) is None
    trash = db.query_one("SELECT * FROM recurring_trash ORDER BY id DESC LIMIT 1")
    client.post(f"/recurring/trash/{trash['id']}/restore", data={"csrf": token}, follow_redirects=False)
    restored = db.query_one("SELECT * FROM recurring WHERE household_id = ? AND name = 'P4b Rent'", (hid,))
    assert restored is not None and restored["amount_cents"] == 160_000


def test_review_flow_accept_ignore_and_cadence(client):
    hid = sign_up(client)
    account = add_account(client)
    rid = recurring.create(hid, "P4b Gym", 5_000, "monthly", TODAY.isoformat(), status="suggested")
    page = client.get("/recurring/review")
    assert page.status_code == 200 and "P4b Gym" in page.text
    token = csrf_of(page.text)
    client.post(f"/recurring/review/{rid}", data={"csrf": token, "action": "edit",
                                                  "cadence": "weekly", "amount": "55.00",
                                                  "kind": "bill"}, follow_redirects=False)
    row = recurring.get(hid, rid)
    assert row["status"] == "confirmed" and row["cadence"] == "weekly" and row["amount_cents"] == 5_500
    other = recurring.create(hid, "P4b False", 900, "monthly", TODAY.isoformat(), status="suggested")
    page = client.get("/recurring/review")
    client.post(f"/recurring/review/{other}", data={"csrf": csrf_of(page.text), "action": "ignore"},
                follow_redirects=False)
    assert recurring.get(hid, other)["status"] == "ignored"


def test_nav_badge_counts_suggestions(client):
    hid = sign_up(client)
    add_account(client)
    recurring.create(hid, "P4b Maybe", 2_000, "monthly", TODAY.isoformat(), status="suggested")
    page = client.get("/")
    assert 'class="nav-badge">1<' in page.text or ">1</span>" in page.text


# ---------------------------------------------------------------- goals
def test_goal_allocations_cannot_exceed_the_balance(client):
    hid = sign_up(client)
    account = add_account(client, balance="1,000.00")
    gid = goals.create(hid, "P4b Fund", 500_000)
    goals.allocate(hid, gid, account["id"], 60_000)
    with pytest.raises(ValueError):
        goals.allocate(hid, gid, account["id"], 50_000)      # only 40,000 left to earmark
    goals.allocate(hid, gid, account["id"], 40_000)
    assert goals.allocated_total(hid, gid) == 100_000
    card = goals.card(hid, goals.get(hid, gid))
    assert card["total_cents"] == 100_000 and card["pct"] == 20.0
    # A liability is not a savings source.
    with pytest.raises(ValueError):
        goals.allocate(hid, gid, add_account(client, name="P4b Card", type="credit_card",
                                             balance="500.00")["id"], 100)


def test_goal_pace_status_math():
    today = date(2026, 6, 30)
    goal = {"target_cents": 100_000, "saved_cents": 0, "target_date": "2026-12-31",
            "created_at": "2026-01-01T00:00:00Z", "kind": "save", "status": "active"}
    pace = goals.pace_pct(goal, today)
    assert 45 < pace < 55                      # six months of a twelve-month plan
    assert goals.status_for(False, 60.0, 50.0) == "on-track"
    assert goals.status_for(False, 48.0, 50.0) == "at-risk"
    assert goals.status_for(False, 20.0, 50.0) == "behind"
    assert goals.status_for(True, 100.0, 50.0) == "completed"
    assert goals.status_for(False, 10.0, None) == "no-deadline"


def test_goal_linked_spending_lowers_the_goal_amount(client):
    hid = sign_up(client)
    account = add_account(client)
    gid = goals.create(hid, "P4b Trip", 200_000)
    goals.contribute(hid, gid, 50_000, TODAY.isoformat())
    txn = add_txn(hid, account["id"], -12_000, TODAY, merchant="P4b Airline")
    db.execute("UPDATE transactions SET goal_id = ? WHERE id = ?", (gid, txn))
    card = goals.card(hid, goals.get(hid, gid))
    assert card["spent_cents"] == 12_000
    assert card["total_cents"] == 38_000
    assert any(a["kind"] == "spend" for a in goals.activity(hid, gid))


def test_paydown_goal_reads_the_liability_balance(client):
    hid = sign_up(client)
    card = add_account(client, name="P4b Visa", type="credit_card", balance="2,000.00")
    gid = goals.create(hid, "Pay off P4b Visa", 200_000, account_id=card["id"], kind="debt",
                       start_cents=200_000)
    view = goals.card(hid, goals.get(hid, gid))
    assert view["owed_cents"] == 200_000 and view["total_cents"] == 0
    db.execute("UPDATE accounts SET current_balance_cents = ? WHERE id = ?", (120_000, card["id"]))
    view = goals.card(hid, goals.get(hid, gid))
    assert view["owed_cents"] == 120_000
    assert view["total_cents"] == 80_000 and view["pct"] == 40.0


def test_goals_page_tabs_cards_allocate_and_history(client):
    hid = sign_up(client)
    account = add_account(client)
    page = client.get("/goals")
    token = csrf_of(page.text)
    for words in ("Save up", "Pay down", "Add goal", "Emergency fund", "Plan for your future"):
        assert words in page.text, words
    client.post("/goals", data={"csrf": token, "kind": "save", "name": "P4b Vacation",
                                "target": "3,000.00", "target_date": "", "monthly": "250.00",
                                "emoji": "🏖️", "account_id": "", "notes": ""}, follow_redirects=False)
    gid = db.query_one("SELECT id FROM goals WHERE name = 'P4b Vacation'")["id"]
    page = client.get("/goals")
    assert "P4b Vacation" in page.text and "On track" in page.text or "No deadline" in page.text
    client.post(f"/goals/{gid}/allocate", data={"csrf": csrf_of(page.text),
                                                "account_id": str(account["id"]),
                                                "amount": "500.00"}, follow_redirects=False)
    assert goals.allocated_total(hid, gid) == 50_000
    page = client.get(f"/goals?goal={gid}")
    assert "Earmarked" in page.text and "Activity" in page.text
    debt = client.get("/goals?tab=debt")
    assert debt.status_code == 200 and "Pay down" in debt.text


def test_goal_create_and_update_routes_keep_working(client):
    hid = sign_up(client)
    page = client.get("/goals")
    client.post("/goals", data={"csrf": csrf_of(page.text), "name": "P4b Old form",
                                "target": "1,000.00", "target_date": "", "account_id": "",
                                "notes": ""}, follow_redirects=False)
    row = db.query_one("SELECT * FROM goals WHERE name = 'P4b Old form'")
    assert row["target_cents"] == 100_000 and row["kind"] == "save"
    page = client.get("/goals")
    client.post(f"/goals/{row['id']}/update", data={"csrf": csrf_of(page.text),
                                                    "name": "P4b Renamed",
                                                    "target": "1,200.00", "monthly": "100.00"},
                follow_redirects=False)
    row = db.query_one("SELECT * FROM goals WHERE id = ?", (row["id"],))
    assert row["name"] == "P4b Renamed" and row["target_cents"] == 120_000
    assert row["monthly_cents"] == 10_000


def test_transaction_drawer_links_a_goal(client):
    hid = sign_up(client)
    account = add_account(client)
    gid = goals.create(hid, "P4b Save", 100_000)
    txn = add_txn(hid, account["id"], -5_000, TODAY, merchant="P4b Shop")
    page = client.get(f"/transactions?open={txn}")
    assert "Spend from a save-up goal" in page.text
    client.post(f"/transactions/{txn}/goal", data={"csrf": csrf_of(page.text), "goal_id": str(gid),
                                                   "next": f"/transactions?open={txn}"},
                follow_redirects=False)
    assert db.query_one("SELECT goal_id FROM transactions WHERE id = ?", (txn,))["goal_id"] == gid
    page = client.get(f"/transactions?open={txn}")
    assert "data-goal-chip" in page.text
    assert goals.card(hid, goals.get(hid, gid))["spent_cents"] == 5_000


# ---------------------------------------------------------------- privacy + CSP surface
def test_new_pages_have_no_inline_handlers_or_styles():
    root = os.path.join(os.path.dirname(__file__), "..", "app", "templates")
    for name in ("recurring.html", "recurring_manage.html", "recurring_review.html",
                 "goals.html"):
        text = open(os.path.join(root, name), encoding="utf-8").read()
        assert "onclick=" not in text, name
        assert not re.search(r'\sstyle="', text), name
