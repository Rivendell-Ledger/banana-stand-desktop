"""P5 — Dashboard (card grid, layout in the DB), the needs-attention tray, the month
recap, notification thresholds/dedupe and the keyboard map.

Every fixture is synthetic (`P5 …`); no live merchant, balance or household detail is in
this repo. Dates are anchored inside the current month so the suite passes on any day.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import (cashflow, dashboard, db, goals, money, networth, notify, prefs,
                 spend, txns)
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()
M = f"{TODAY.year}-{TODAY.month:02d}"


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


def sign_up(client, name="P5 Tester"):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P5 Household",
                                "name": name, "email": "p5@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p5@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def add_account(client, name="P5 Checking", type="checking", balance="5,000.00"):
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": type, "name": name,
                                   "institution": "P5 Bank", "mask": "0005", "balance": balance,
                                   "credit_limit": "", "include_net": "on",
                                   "include_budget": "on"}, follow_redirects=False)
    return db.query_one("SELECT * FROM accounts ORDER BY id DESC LIMIT 1")


def add_txn(hid, account_id, cents, day, merchant="P5 Merchant", category_id=None,
            pending=0, needs_review=0):
    day = day.isoformat() if hasattr(day, "isoformat") else day
    return db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,
               amount_cents, merchant, raw_merchant, category_id, is_pending, needs_review,
               is_transfer, excluded, category_source, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,0,0,'import',?,?)""",
        (hid, account_id, day, day, cents, merchant, merchant, category_id, pending,
         needs_review, db.utcnow(), db.utcnow()))


def seed(client):
    hid = sign_up(client)
    account = add_account(client)
    aid = account["id"]
    cats = txns.ensure_system_categories(hid)
    groceries = cats.get("Groceries") or db.execute(
        "INSERT INTO categories(household_id, name, kind, created_at) VALUES (?,?,?,?)",
        (hid, "Groceries", "expense", db.utcnow()))
    first = TODAY.replace(day=1)
    last_month_day = first - timedelta(days=10)
    add_txn(hid, aid, 500000, last_month_day, "P5 Employer")
    add_txn(hid, aid, 500000, first + timedelta(days=1), "P5 Employer")
    add_txn(hid, aid, -12000, first + timedelta(days=2), "P5 Grocer", groceries)
    add_txn(hid, aid, -3000, first + timedelta(days=3), "P5 Café", groceries)
    add_txn(hid, aid, -2500, first + timedelta(days=3), "P5 Books")
    add_txn(hid, aid, -9000, first + timedelta(days=4), "P5 Big Store", groceries,
            needs_review=1)
    networth.record_balance(aid, 500000, first.isoformat(), source="manual")
    networth.record_balance(aid, 490000, TODAY.isoformat(), source="manual")
    return hid, aid


# ---------------------------------------------------------------- layout
def test_default_layout_covers_every_card_and_hides_chat_on_desktop(monkeypatch):
    home = dashboard.default_layout("home")
    desktop = dashboard.default_layout("desktop")
    assert {c["key"] for c in home} == {c["key"] for c in dashboard.CARDS}
    assert "chat" not in {c["key"] for c in desktop}
    assert [c["key"] for c in home][:2] == ["networth", "spending"]


def test_layout_is_saved_per_user_in_the_database(client):
    hid, _aid = seed(client)
    user = db.query_one("SELECT id FROM users")
    body = [{"key": "spending", "size": "l", "hidden": 0},
            {"key": "networth", "size": "s", "hidden": 1},
            {"key": "bogus", "size": "xx", "hidden": 0}]
    saved = dashboard.save_layout(user["id"], body, "home")
    assert [c["key"] for c in saved][:2] == ["spending", "networth"]
    assert saved[1]["hidden"] == 1 and saved[1]["size"] == "s"
    assert "bogus" not in {c["key"] for c in saved}
    # A new card from a later release is appended instead of lost.
    assert len(saved) == len(dashboard.cards_for("home"))
    row = db.query_one("SELECT layout_json FROM dashboard_layout WHERE user_id = ?", (user["id"],))
    assert json.loads(row["layout_json"])[0]["key"] == "spending"
    assert dashboard.load_layout(user["id"], "home")[0]["key"] == "spending"
    page = client.get("/").text
    assert page.index('data-card="spending"') < page.index('data-card="networth"')
    assert 'data-card="networth"' in page
    assert re.search(r'data-card="networth"[^>]*\bhidden\b', page)


def test_layout_endpoint_validates_and_resets(client):
    seed(client)
    page = client.get("/")
    token = csrf_of(page.text)
    bad = client.post("/dashboard/layout", data={"csrf": token, "layout": "not json"})
    assert bad.status_code == 400 and bad.json()["ok"] is False
    out = client.post("/dashboard/layout", data={
        "csrf": token,
        "layout": json.dumps([{"key": "recap", "size": "l", "hidden": 0}]),
    })
    assert out.status_code == 200 and out.json()["layout"][0]["key"] == "recap"
    reset = client.post("/dashboard/layout/reset", data={"csrf": token}, follow_redirects=False)
    assert reset.status_code in (303, 307)
    user = db.query_one("SELECT id FROM users")
    assert dashboard.load_layout(user["id"], "home")[0]["key"] == "networth"


# ---------------------------------------------------------------- numbers
def test_dashboard_net_worth_equals_accounts_hero(client):
    hid, _aid = seed(client)
    accounts = networth.list_accounts(hid)
    total = networth.totals(accounts)["net"]
    home = client.get("/").text
    accounts_page = client.get("/accounts").text
    assert money.format_money(total) in home
    assert money.format_money(total) in accounts_page


def test_dashboard_spend_equals_cash_flow(client):
    hid, _aid = seed(client)
    data = cashflow.series(hid, "monthly", TODAY.year, today=TODAY)
    want = data["totals"]["expense_cents"]
    home = client.get("/").text
    assert want == spend.totals(hid, *[f"{M}-01", f"{M}-{TODAY.day:02d}"])["expense_cents"]
    assert re.search(r'data-spend-value>\s*<span class="mny">' + re.escape(money.format_money(want)), home)
    cash = client.get("/cash-flow").text
    assert money.format_money(want) in cash


def test_dashboard_budget_left_and_safe_to_spend_match_the_budget_panel(client):
    from app import budgets
    hid, _aid = seed(client)
    grid = budgets.grid(hid, M)
    budgets.set_budget(hid, M, int(db.query_one(
        "SELECT id FROM categories WHERE household_id = ? AND name = 'Groceries'", (hid,))["id"]),
        30000)
    grid = budgets.grid(hid, M)
    home = client.get("/").text
    left = grid["left_to_budget_cents"]
    assert left is not None
    assert f'data-budget-left>\n            {money.format_money(left)}' in home or money.format_money(left) in home
    budget_page = client.get(f"/budget?month={M}").text
    assert money.format_money(left) in budget_page


def test_dashboard_recurring_and_goals_match_their_pages(client):
    hid, aid = seed(client)
    from app import recurring
    rid = recurring.create(hid, "P5 Rent", 150000, "monthly",
                           (TODAY + timedelta(days=3)).isoformat(), kind="bill")
    goal_id = goals.create(hid, "P5 Emergency", 100000, target_date=None)
    home = client.get("/").text
    assert "P5 Rent" in home
    assert "P5 Emergency" in home
    assert "P5 Rent" in client.get("/recurring").text
    assert "P5 Emergency" in client.get("/goals").text


def test_month_recap_numbers_come_from_spend(client):
    hid, _aid = seed(client)
    recap = dashboard.month_recap(hid, TODAY)
    assert recap["spent_cents"] == 12000 + 3000 + 2500 + 9000
    assert [r["name"] for r in recap["top"]][0] == "Groceries"
    assert recap["top"][0]["cents"] == 24000
    assert recap["largest"]["cents"] == 12000
    assert recap["streak"] >= 0
    assert 'data-card="recap"' in client.get("/").text


def test_no_card_carries_a_header_subtitle(client):
    """2.0.4: the card is its title. The descriptions survive only in the gallery."""
    seed(client)
    home = client.get("/").text
    assert "dash-card-sub" not in home
    for card in dashboard.CARDS:
        assert card["desc"] not in home, card["desc"]
    gallery = client.get("/settings/dashboard").text
    assert dashboard.BY_KEY["recap"]["desc"] in gallery


def test_recap_and_retirement_print_no_note_under_the_figure(client):
    seed(client)
    home = client.get("/").text
    for gone in ("longest no-spend streak", "Savings rate", "No income recorded this month",
                 "left at age", "Spending outruns the portfolio"):
        assert gone not in home, gone
    # The figures and the functional lines around them stay.
    assert "Spent in" in home and "Top categories" in home
    assert "Biggest change" in home and "Largest transaction" in home
    assert "against" in home  # "... against <last month>" under Biggest change


def test_saved_layout_is_normalised_once_for_the_recap_row(client):
    """A household saved before 2.0.4 keeps its arrangement except for the recap row."""
    seed(client)
    user = db.query_one("SELECT id FROM users")
    legacy = [
        {"key": "networth", "size": "s", "hidden": 1},
        {"key": "spending", "size": "m", "hidden": 0},
        {"key": "recap", "size": "l", "hidden": 0},
        {"key": "review", "size": "s", "hidden": 0},
        {"key": "retirement", "size": "m", "hidden": 0},
    ]
    db.execute("INSERT INTO dashboard_layout(user_id, layout_json, norm_version, updated_at)"
               " VALUES (?,?,?,?)", (user["id"], json.dumps(legacy), 0, db.utcnow()))
    layout = dashboard.load_layout(user["id"], "home")
    keys = [c["key"] for c in layout]
    assert keys[:4] == ["networth", "spending", "recap", "retirement"]
    assert keys.index("retirement") == keys.index("recap") + 1
    sizes = {c["key"]: c["size"] for c in layout}
    assert sizes["recap"] == "m" and sizes["retirement"] == "s"
    assert sizes["spending"] == "m"      # other cards untouched
    assert layout[0]["hidden"] == 1      # hidden flags untouched
    row = db.query_one("SELECT layout_json, norm_version FROM dashboard_layout WHERE user_id = ?",
                       (user["id"],))
    assert row["norm_version"] == dashboard.LAYOUT_VERSION
    assert json.loads(row["layout_json"])[2]["key"] == "recap"

    # The shape change is one-shot: a household that resizes the recap keeps that size.
    saved = [dict(c) for c in layout]
    saved[[c["key"] for c in saved].index("recap")]["size"] = "l"
    dashboard.save_layout(user["id"], saved, "home")
    again = dashboard.load_layout(user["id"], "home")
    assert next(c for c in again if c["key"] == "recap")["size"] == "l"


def test_startup_normalises_a_saved_layout_without_a_page_load(client):
    """The live household is reshaped at the deploy's restart, not on someone's first visit."""
    seed(client)
    user = db.query_one("SELECT id FROM users")
    legacy = [{"key": "recap", "size": "l", "hidden": 0},
              {"key": "review", "size": "s", "hidden": 1},
              {"key": "retirement", "size": "m", "hidden": 0}]
    db.execute("INSERT INTO dashboard_layout(user_id, layout_json, norm_version, updated_at)"
               " VALUES (?,?,?,?)", (user["id"], json.dumps(legacy), 0, db.utcnow()))
    assert dashboard.normalise_saved_layouts() == 1
    row = db.query_one("SELECT layout_json, norm_version FROM dashboard_layout WHERE user_id = ?",
                       (user["id"],))
    items = json.loads(row["layout_json"])
    keys = [item["key"] for item in items]
    assert keys.index("retirement") == keys.index("recap") + 1
    assert {item["key"]: item["size"] for item in items}["recap"] == "m"
    assert {item["key"]: item["hidden"] for item in items}["review"] == 1
    assert row["norm_version"] == dashboard.LAYOUT_VERSION
    # Running it again changes nothing.
    assert dashboard.normalise_saved_layouts() == 0


# ---------------------------------------------------------------- tray
def test_tray_counts_equal_the_filtered_pages(client):
    hid, _aid = seed(client)
    tray = {item["key"]: item for item in dashboard.tray_items(hid, 1, TODAY)}
    filters = {"needs_review": "1", "hidden": "0"}
    review_rows = txns.list_transactions(hid, filters, per_page=200)
    assert tray["review"]["count"] == review_rows["total"]
    uncat = txns.list_transactions(hid, {"uncategorized": "1", "hidden": "0"}, per_page=200)
    assert tray["uncategorized"]["count"] == uncat["total"]
    assert tray["review"]["href"] == "/transactions?needs_review=1"
    assert tray["uncategorized"]["href"] == "/transactions?uncategorized=1"


def test_tray_dismiss_and_snooze_are_rows(client):
    hid, aid = seed(client)
    page = client.get("/")
    token = csrf_of(page.text)
    item = dashboard.tray_items(hid, 1, TODAY)[0]
    out = client.post("/dashboard/tray", data={"csrf": token, "key": item["key"],
                                               "signature": item["signature"],
                                               "action": "dismiss"},
                      follow_redirects=False)
    assert out.status_code in (303, 307)
    row = db.query_one("SELECT state, signature FROM tray_state WHERE user_id = 1 AND item_key = ?",
                       (item["key"],))
    assert row["state"] == "dismissed" and row["signature"] == item["signature"]
    assert item["key"] not in {i["key"] for i in dashboard.tray_items(hid, 1, TODAY)}
    # The count moves: the same dismissal must not keep hiding a bigger queue.
    add_txn(hid, aid, -1000, TODAY, "P5 Another", needs_review=1)
    returned = {i["key"]: i for i in dashboard.tray_items(hid, 1, TODAY)}
    assert item["key"] in returned and returned[item["key"]]["signature"] != item["signature"]
    # A snooze has an end date; an expired one is visible again.
    dashboard.set_tray_state(1, item["key"], "snooze", returned[item["key"]]["signature"], 7)
    assert item["key"] not in {i["key"] for i in dashboard.tray_items(hid, 1, TODAY)}
    db.execute("UPDATE tray_state SET until_date = ? WHERE user_id = 1 AND item_key = ?",
               ((TODAY - timedelta(days=1)).isoformat(), item["key"]))
    assert item["key"] in {i["key"] for i in dashboard.tray_items(hid, 1, TODAY)}
    # Restore is a delete, not a hidden row.
    client.post("/dashboard/tray", data={"csrf": token, "key": item["key"], "action": "restore"})
    assert db.query_one("SELECT 1 FROM tray_state WHERE user_id = 1 AND item_key = ?",
                        (item["key"],)) is None


# ---------------------------------------------------------------- notifications
def test_notification_thresholds_are_integer_cents_and_gated(client):
    hid, aid = seed(client)
    notify.save(hid, {"deposit": "1", "deposit_min_cents": 400000,
                      "expense": "1", "expense_min_cents": 5000,
                      "needs_review": "1", "bill_due": "1", "over_budget": "1",
                      "large_txn": "0", "account_disconnected": "1",
                      "bill_days": 7})
    saved = notify.get(hid)
    assert saved["deposit_min_cents"] == 400000 and isinstance(saved["deposit_min_cents"], int)
    assert saved["bill_days"] == 7
    add_txn(hid, aid, 500000, TODAY, "P5 Recent Deposit")
    add_txn(hid, aid, -20000, TODAY, "P5 Recent Charge")
    kinds = {e["kind"] for e in notify.events(hid, TODAY)}
    assert "notify_deposit" in kinds          # the 5,000.00 paycheck clears 4,000
    assert "notify_expense" in kinds          # the 120.00 charge clears 50
    # Raising the expense floor above every charge silences it, without touching deposits.
    notify.save(hid, {"expense": "1", "expense_min_cents": 1_000_000})
    kinds = {e["kind"] for e in notify.events(hid, TODAY)}
    assert "notify_expense" not in kinds and "notify_deposit" in kinds
    # A switched-off stream produces nothing even with a zero floor.
    notify.save(hid, {"deposit": "0", "deposit_min_cents": 0})
    assert not any(e["kind"] == "notify_deposit" for e in notify.events(hid, TODAY))
    # An old caller that posts only the numeric fields must not switch the toggles off.
    page = client.get("/settings/notifications")
    client.post("/alerts/settings", data={"csrf": csrf_of(page.text), "bill_days": "4"})
    assert notify.get(hid)["deposit"] == 0 and notify.get(hid)["over_budget"] == 1
    assert notify.get(hid)["bill_days"] == 4


def test_notification_dedupe_logs_each_event_once(client):
    hid, _aid = seed(client)
    add_txn(hid, _aid, 500000, TODAY, "P5 Recent Deposit")
    add_txn(hid, _aid, -20000, TODAY, "P5 Recent Charge")
    notify.save(hid, {"deposit": "1", "deposit_min_cents": 100000,
                      "expense": "1", "expense_min_cents": 1000, "needs_review": "1"})
    first = notify.evaluate(hid, TODAY)
    assert first, "the fixture has events"
    before = db.query_one("SELECT COUNT(*) AS n FROM notification_log WHERE household_id = ?",
                          (hid,))["n"]
    second = notify.evaluate(hid, TODAY)
    after = db.query_one("SELECT COUNT(*) AS n FROM notification_log WHERE household_id = ?",
                         (hid,))["n"]
    assert second == [] and after == before
    # A fresh transaction is a new event, not a duplicate of the old one.
    add_txn(hid, _aid, -25000, TODAY, "P5 New Charge")
    fresh = notify.evaluate(hid, TODAY)
    assert any(e["kind"] == "notify_expense" for e in fresh)
    assert db.query_one("SELECT COUNT(*) AS n FROM notification_log WHERE household_id = ?",
                        (hid,))["n"] == after + 1


def test_notification_toggles_gate_the_bell(client):
    hid, _aid = seed(client)
    add_txn(hid, _aid, -9000, TODAY, "P5 Review Me", needs_review=1)
    notify.save(hid, {"needs_review": "0", "over_budget": "0", "bill_due": "0",
                      "large_txn": "0", "account_disconnected": "0"})
    texts = " ".join(item["title"] for item in app.state_alerts) if hasattr(app, "state_alerts") else ""
    from app import alerts
    titles = " ".join(a["title"] for a in alerts.evaluate(hid, TODAY))
    assert "to review" not in titles.lower()
    notify.save(hid, {"needs_review": "1"})
    titles = " ".join(a["title"] for a in alerts.evaluate(hid, TODAY))
    assert "to review" in titles.lower()


# ---------------------------------------------------------------- shell bits
def test_shortcuts_overlay_and_no_inline_handlers(client):
    seed(client)
    page = client.get("/").text
    assert "data-shortcuts-panel" in page
    assert "Keyboard shortcuts" in page
    assert "g</kbd><kbd>d" in page.replace("\n", "")
    assert not re.search(r"\son(click|change|submit)=", page)
    assert not re.search(r'style="', page)


def test_privacy_mode_renders_before_paint(client):
    seed(client)
    user = db.query_one("SELECT id FROM users")
    prefs.set(user["id"], privacy=1)
    page = client.get("/").text
    assert 'class="is-private"' in page
    assert "dash-spark" in page


def test_first_run_dashboard_has_empty_states(client):
    sign_up(client)
    page = client.get("/").text
    assert "Getting started" in page
    assert "No accounts yet" in page
    assert "No transactions yet" in page
    assert "No goals yet" in page
    assert "All clear" in page or "Needs attention" in page


def test_the_assistant_is_not_a_dashboard_card(client):
    """2.0.2 removed the Ask Dobby card from both editions; the panel and the sidebar
    entry are the assistant's home, so no saved layout can bring a hole back."""
    seed(client)
    page = client.get("/").text
    assert 'data-card="chat"' not in page
    # No card, and no assistant-shaped hole in the grid: the chat panel (when the
    # extension is installed) and the sidebar entry live outside the card grid.
    assert "Ask Dobby" not in page.split('class="dash-grid"')[1].split("</section>")[0]
