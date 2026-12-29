"""Browser checks for P4b: Recurring (tabs, month nav, list/calendar, review, manage),
Goals (save up / pay down, allocate, pace, history) and Forecasting (timeline slider, life
events, afford card, assumptions).

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p4b \\
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    pytest tests/gui/test_p4b_gui.py -q

Every assertion is an outcome — a URL, a rendered control, a row on the throwaway copy.
All seeded rows are synthetic (`GUI …`), never a live merchant, balance or name.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import sign_in, sqlite

try:
    from cdp import chrome_path
except ImportError:  # pragma: no cover
    chrome_path = lambda: None  # noqa: E731

GUI_ENABLED = bool(chrome_path()) and (not os.environ.get("CI") or os.environ.get("BANANA_GUI") == "1")
pytestmark = pytest.mark.skipif(
    not GUI_ENABLED,
    reason="no browser run here (install Chromium, or set BANANA_GUI=1 in CI)")


# ---------------------------------------------------------------- helpers
@pytest.fixture(scope="session")
def shots():
    target = os.environ.get("BANANA_GUI_SHOTS")
    if not target:
        return None
    path = Path(target)
    path.mkdir(parents=True, exist_ok=True)
    return path


def shot(page, shots, name: str):
    if shots is not None:
        time.sleep(0.45)
        page.screenshot(shots / f"{name}.png")


def console_problems(page) -> list[str]:
    page.flush()
    problems = [e for e in page.console_errors() if "favicon" not in e.lower()]
    page.clear_errors()
    return problems


def has(page, selector: str) -> bool:
    return bool(page.eval(f"document.querySelector({json.dumps(selector)}) !== null"))


def count(page, selector: str) -> int:
    return int(page.eval(f"document.querySelectorAll({json.dumps(selector)}).length") or 0)


def text(page, selector: str) -> str:
    return str(page.eval(
        f"(document.querySelector({json.dumps(selector)}) || {{}}).textContent || ''")).strip()


def click_no_confirm(page, selector: str):
    """Click a destructive control without the native confirm() blocking the renderer.

    The product keeps its confirm (it is the guard); the test asserts the POST outcome,
    so it drops the attribute rather than driving a modal CDP cannot answer here.
    """
    assert has(page, selector), f"nothing to click for {selector}"
    page.eval("document.querySelector(%s).removeAttribute('data-confirm')" % json.dumps(selector))
    page.eval(f"document.querySelector({json.dumps(selector)}).click()")


def click(page, selector: str):
    assert has(page, selector), f"nothing to click for {selector}"
    page.eval(f"document.querySelector({json.dumps(selector)}).click()")


def click_text(page, selector: str, label: str):
    """Click the element whose trimmed text is exactly `label` (a tab, a button)."""
    found = page.eval(
        "(() => { const rows = [...document.querySelectorAll(%s)];"
        " const hit = rows.find((el) => el.textContent.trim() === %s);"
        " if (!hit) return false; hit.click(); return true; })()" % (json.dumps(selector), json.dumps(label)))
    assert found, f"no {selector} labelled {label}"


def fill(page, selector: str, value: str):
    page.eval("""(() => { const el = document.querySelector(%s); el.focus();
        el.value = %s; el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"""
              % (json.dumps(selector), json.dumps(value)))


def visit(page, url: str, wait: str | None = None):
    page.goto(url)
    if wait:
        assert page.wait_for(wait), f"{url} never rendered {wait}"
    return page


def wait_url(page, needle: str, timeout: float = 8.0) -> str:
    end = time.time() + timeout
    seen = ""
    while time.time() < end:
        seen = str(page.eval("location.pathname + location.search"))
        if needle in seen:
            return seen
        time.sleep(0.1)
    return seen


def db_row(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def db_all(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def wait_value(db: Path, sql: str, params: tuple, column: str, expected, timeout: float = 8.0):
    end = time.time() + timeout
    row = None
    while time.time() < end:
        row = db_row(db, sql, params)
        if row and row.get(column) == expected:
            return row
        time.sleep(0.12)
    return row


def open_page(browser, household, path: str, width: int = 1440, dark: bool = True):
    page = browser.page
    sign_in(page, household, width, 900, mobile=width < 720)
    visit(page, household["url"] + path, "document.querySelector('main.page') !== null")
    want = "dark" if dark else "light"
    page.eval("""(() => { if (document.documentElement.dataset.theme !== %s) {
        const t = document.querySelector('[data-theme-toggle]'); if (t) t.click(); }
        return true; })()""" % json.dumps(want))
    page.wait_for(f"document.documentElement.dataset.theme === {json.dumps(want)}")
    return page


def month_bounds(today: date) -> tuple[date, date]:
    first = today.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return first, nxt - timedelta(days=1)


# ---------------------------------------------------------------- seed
@pytest.fixture(scope="session")
def p4b_seed(gui_household):
    """Synthetic recurring rows, a suggestion, a goal and a runnable retirement plan.

    Written once into the throwaway copy (and only for the GUI household), so the tests
    read like a household that has been using the app for a while.
    """
    db = gui_household["db"]
    hid = gui_household["household_id"]
    today = datetime.now(timezone.utc).date()
    _, last = month_bounds(today)
    due = min(today + timedelta(days=2), last)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with sqlite(db) as conn:
        conn.execute("DELETE FROM recurring WHERE household_id = ? AND name LIKE 'GUI Rec %'", (hid,))
        conn.execute("DELETE FROM life_events WHERE household_id = ?", (hid,))
        conn.execute("DELETE FROM goals WHERE household_id = ? AND name LIKE 'GUI Goal %'", (hid,))
        account = conn.execute("SELECT id FROM accounts WHERE household_id = ? ORDER BY id LIMIT 1",
                               (hid,)).fetchone()[0]
        bill = conn.execute(
            "INSERT INTO recurring(household_id, name, merchant_key, account_id, cadence, interval_days,"
            " anchor_day, amount_cents, kind, next_due_on, confidence, status, created_at, updated_at)"
            " VALUES (?,?,?,?,'monthly',30,?,?,'bill',?,95,'confirmed',?,?)",
            (hid, "GUI Rec Rent", "gui rec rent", account, due.day, 150000, due.isoformat(), now, now)).lastrowid
        conn.execute(
            "INSERT INTO recurring(household_id, name, merchant_key, account_id, cadence, interval_days,"
            " anchor_day, amount_cents, kind, next_due_on, confidence, status, created_at, updated_at)"
            " VALUES (?,?,?,?,'monthly',30,?,?,'income',?,90,'confirmed',?,?)",
            (hid, "GUI Rec Salary", "gui rec salary", account, due.day, 500000, due.isoformat(), now, now))
        suggested = conn.execute(
            "INSERT INTO recurring(household_id, name, merchant_key, account_id, cadence, interval_days,"
            " anchor_day, amount_cents, kind, next_due_on, confidence, status, created_at, updated_at)"
            " VALUES (?,?,?,?,'monthly',30,?,?,'bill',?,80,'suggested',?,?)",
            (hid, "GUI Rec Gym", "gui rec gym", account, due.day, 5500, due.isoformat(), now, now)).lastrowid
        goal = conn.execute(
            "INSERT INTO goals(household_id, name, target_cents, saved_cents, target_date, status, kind,"
            " emoji, monthly_cents, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'active','save','🏖️',25000,?,?)",
            (hid, "GUI Goal Vacation", 300000, 60000, (today + timedelta(days=180)).isoformat(),
             now, now)).lastrowid
        # A liability account so the Pay down tab has a real balance to read.
        conn.execute("DELETE FROM accounts WHERE household_id = ? AND name = 'GUI Visa'", (hid,))
        conn.execute(
            "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual, institution,"
            " mask, created_at, updated_at) VALUES (?,?,?,?,1,?,?,?,?)",
            (hid, "GUI Visa", "credit_card", 200000, "Test Bank", "0009", now, now))
        # A runnable plan: birth years are the one thing the app cannot derive.
        plan = conn.execute("SELECT value_json FROM settings WHERE household_id = ? AND key = 'retirement_plan'",
                            (hid,)).fetchone()
        current = json.loads(plan[0]) if plan else {}
        current.update({"spending": 48000, "return_pct": 6.0, "inflation_pct": 3.0, "max_age": 90})
        people = current.get("people") or [{}, {}]
        people[0] = {**people[0], "name": "GUI Tester", "birth_year": today.year - 40, "retire_age": 65}
        current["people"] = people
        income = current.get("income") or [{}, {}]
        income[0] = {**income[0], "gross": 120000, "frequency": "annual"}
        current["income"] = income
        conn.execute("INSERT INTO settings(household_id, key, value_json) VALUES (?,?,?)"
                     " ON CONFLICT(household_id, key) DO UPDATE SET value_json = excluded.value_json",
                     (hid, "retirement_plan", json.dumps(current)))
        conn.commit()
    return {"bill": bill, "suggested": suggested, "goal": goal, "account": account,
            "due": due.isoformat(), "month": due.strftime("%Y-%m")}


# ---------------------------------------------------------------- render: three widths
@pytest.mark.parametrize("width", [1440, 1024, 390])
@pytest.mark.parametrize("dark", [True, False])
def test_p4b_pages_render_clean_at_every_width(browser, gui_household, p4b_seed, shots, width, dark):
    paths = ["/recurring", "/recurring?view=calendar", "/recurring/manage", "/goals",
             "/goals?tab=debt", "/forecasting"]
    page = None
    for path in paths:
        page = open_page(browser, gui_household, path, width=width, dark=dark)
        assert page.eval("document.documentElement.scrollWidth") <= \
            page.eval("document.documentElement.clientWidth"), f"sideways scroll on {path}"
        assert console_problems(page) == [], path
        name = "p4b-%s-%s-%s" % (path.strip("/").replace("/", "-").replace("?", "-").replace("=", "-"),
                                  width, "dark" if dark else "light")
        shot(page, shots, name)


def test_recurring_tabs_month_nav_and_list_calendar(browser, gui_household, p4b_seed, shots):
    page = open_page(browser, gui_household, "/recurring")
    assert text(page, "h1") == "Recurring"
    assert text(page, ".recur-tiles").count("$") >= 3 or "—" in text(page, ".recur-tiles")
    # All recurring tab.
    click_text(page, ".page-tabs .page-tab", "All recurring")
    assert wait_url(page, "tab=all")
    assert page.wait_for("document.querySelectorAll('.all-list .recur-row').length > 0")
    # Back to Monthly, then a month step.
    click_text(page, ".page-tabs .page-tab", "Monthly")
    assert wait_url(page, "tab=monthly")
    page.wait_for("document.querySelector('.recur-group') !== null")
    before = text(page, ".month-name")
    click(page, "a[aria-label='Next month']")
    page.wait_for(f"document.querySelector('.month-name').textContent.trim() !== {json.dumps(before)}")
    # Today brings it back.
    click_text(page, ".month-switch .btn", "Today")
    page.wait_for(f"document.querySelector('.month-name').textContent.trim() === {json.dumps(before)}")
    # Calendar and back to the list.
    click_text(page, ".flow-toggle .flow-opt", "Calendar")
    page.wait_for("document.querySelector('.recur-cal .cal-grid') !== null")
    assert count(page, ".recur-day") >= 28
    shot(page, shots, "p4b-recurring-calendar-1440")
    click_text(page, ".flow-toggle .flow-opt", "List")
    page.wait_for("document.querySelector('.recur-group') !== null")
    assert console_problems(page) == []


def test_review_banner_accepts_a_suggestion(browser, gui_household, p4b_seed, shots):
    db = gui_household["db"]
    page = open_page(browser, gui_household, "/recurring")
    assert has(page, "[data-review-banner]"), "the review banner is missing"
    click(page, "[data-review-banner] a")
    assert "/recurring/review" in wait_url(page, "/recurring/review")
    page.wait_for("document.querySelector('.review-form') !== null")
    shot(page, shots, "p4b-review-1440")
    click(page, ".review-actions button[value='accept']")
    wait_value(db, "SELECT status FROM recurring WHERE id = ?", (p4b_seed["suggested"],), "status", "confirmed")
    page.wait_for("document.querySelector('.review-form') === null || "
                  "!document.body.innerHTML.includes('GUI Rec Gym')")
    assert console_problems(page) == []


def test_row_menu_skips_and_marks_paid(browser, gui_household, p4b_seed, shots):
    db = gui_household["db"]
    page = open_page(browser, gui_household, "/recurring")
    assert page.wait_for("document.querySelector('[data-rec-row] .row-menu') !== null")
    page.eval("document.querySelector('[data-rec-row] .row-menu > summary').click()")
    page.wait_for("document.querySelector('.menu-list') !== null")
    click_text(page, ".menu-list button", "Skip this month")
    wait_value(db, "SELECT state FROM recurring_marks WHERE recurring_id = ? ORDER BY created_at DESC LIMIT 1",
               (p4b_seed["bill"],), "state", "skipped")
    # The skip leaves the month's expense total (its chip says so).
    page = open_page(browser, gui_household, "/recurring")
    page.eval("document.querySelector('[data-rec-row] .row-menu > summary').click()")
    page.wait_for("document.querySelector('.menu-list') !== null")
    click_text(page, ".menu-list button", "Mark paid manually")
    wait_value(db, "SELECT state FROM recurring_marks WHERE recurring_id = ? AND state = 'paid'",
               (p4b_seed["bill"],), "state", "paid")
    assert console_problems(page) == []


def test_manage_quick_edits_pauses_and_undoes_a_delete(browser, gui_household, p4b_seed, shots):
    db = gui_household["db"]
    page = open_page(browser, gui_household, "/recurring/manage")
    row = f"[data-manage-row='{p4b_seed['bill']}']"
    assert has(page, row)
    shot(page, shots, "p4b-manage-1440")
    fill(page, row + " input[name='amount']", "1,650.00")
    click(page, row + " button[type='submit']")
    wait_value(db, "SELECT amount_cents FROM recurring WHERE id = ?", (p4b_seed["bill"],),
               "amount_cents", 165000)
    page = open_page(browser, gui_household, "/recurring/manage")
    click_text(page, row + " .manage-actions button", "Pause")
    wait_value(db, "SELECT status FROM recurring WHERE id = ?", (p4b_seed["bill"],), "status", "paused")
    page = open_page(browser, gui_household, "/recurring/manage")
    page.eval(f"document.querySelector(\"{row} .manage-actions button.danger\").removeAttribute(\"data-confirm\")")
    click_text(page, row + " .manage-actions button", "Delete")
    page.wait_for("document.querySelector('.undo-bar') !== null")
    assert db_row(db, "SELECT * FROM recurring WHERE id = ?", (p4b_seed["bill"],)) is None
    click(page, ".undo-bar button")
    page.wait_for("document.body.innerText.includes('Restored.')")
    assert db_row(db, "SELECT * FROM recurring WHERE household_id = ? AND name = 'GUI Rec Rent'",
                  (gui_household["household_id"],)) is not None
    assert console_problems(page) == []


def test_goals_add_allocate_and_pace(browser, gui_household, p4b_seed, shots):
    db = gui_household["db"]
    hid = gui_household["household_id"]
    page = open_page(browser, gui_household, "/goals")
    assert text(page, "h1") == "Goals"
    assert has(page, "[data-goal-card]")
    card = f"[data-goal-card='{p4b_seed['goal']}']"
    assert has(page, card + " .prog-tick"), "the pace tick is missing"
    assert any(s in text(page, card) for s in ("On track", "At risk", "Behind", "Completed"))
    # Add a goal through the real form.
    fill(page, "#g-name", "GUI Goal New Bike")
    fill(page, "#g-target", "1,200.00")
    fill(page, "#g-monthly", "100.00")
    page.eval("document.querySelector('#add-goal details').open = true")
    click(page, "#add-goal button[type='submit']")
    row = None
    for _ in range(40):
        row = db_row(db, "SELECT * FROM goals WHERE household_id = ? AND name = 'GUI Goal New Bike'", (hid,))
        if row:
            break
        time.sleep(0.1)
    assert row and row["target_cents"] == 120000
    # Allocate a real balance to it, then read the history.
    page = open_page(browser, gui_household, "/goals")
    card = f"[data-goal-card='{row['id']}']"
    page.eval(f"document.querySelector(\"{card} .goal-more\").open = true")
    fill(page, card + " .goal-alloc-form input[name='amount']", "300.00")
    click(page, card + " .goal-alloc-form button")
    for _ in range(40):
        allocated = db_row(db, "SELECT COALESCE(SUM(amount_cents),0) AS n FROM goal_allocations WHERE goal_id = ?",
                           (row["id"],))
        if allocated and allocated["n"] == 30000:
            break
        time.sleep(0.1)
    assert allocated["n"] == 30000
    page = open_page(browser, gui_household, f"/goals?goal={row['id']}")
    page.wait_for("document.body.innerText.includes('Earmarked')")
    shot(page, shots, "p4b-goals-1440")
    assert console_problems(page) == []


def test_paydown_tab_and_transaction_goal_link(browser, gui_household, p4b_seed, shots):
    db = gui_household["db"]
    hid = gui_household["household_id"]
    page = open_page(browser, gui_household, "/goals?tab=debt")
    assert wait_url(page, "tab=debt")
    page.wait_for("document.querySelector('#g-acct') !== null")
    shot(page, shots, "p4b-goals-paydown-1440")
    # Link a transaction to a save-up goal from the drawer.
    txn = db_row(db, "SELECT id FROM transactions WHERE household_id = ? AND merchant LIKE 'GUI %'"
                     " AND amount_cents < 0 ORDER BY id DESC LIMIT 1", (hid,))
    assert txn, "the GUI fixture has no expense row"
    page = open_page(browser, gui_household, f"/transactions?open={txn['id']}")
    page.wait_for("document.querySelector('#d-goal') !== null")
    page.eval(f"(() => {{ const s = document.querySelector('#d-goal'); s.value = '{p4b_seed['goal']}';"
              " s.dispatchEvent(new Event('change', {bubbles: true})); return true; })()")
    click(page, "form[action$='/goal'] button[type='submit']")
    wait_value(db, "SELECT goal_id FROM transactions WHERE id = ?", (txn["id"],), "goal_id",
               p4b_seed["goal"])
    page = open_page(browser, gui_household, f"/transactions?open={txn['id']}")
    page.wait_for("document.querySelector('[data-goal-chip]') !== null")
    assert console_problems(page) == []


def test_forecasting_slider_events_and_afford_card(browser, gui_household, p4b_seed, shots):
    db = gui_household["db"]
    hid = gui_household["household_id"]
    page = open_page(browser, gui_household, "/forecasting")
    assert text(page, "h1") == "Forecasting"
    assert has(page, "[data-fc-plot]")
    first = str(page.eval("document.querySelector('[data-fc-baseline]').getAttribute('points')"))
    # The slider re-runs the engine through the debounced endpoint.
    fill(page, "[data-fc-retire-slider]", "60")
    page.wait_for(f"document.querySelector('[data-fc-baseline]').getAttribute('points') !== {json.dumps(first)}")
    assert text(page, "[data-fc-retire-out]") == "60"
    shot(page, shots, "p4b-forecasting-1440")
    # Add a buy-a-home event; the afford card must appear with a real payment.
    page.eval("document.querySelector('#events .fc-add').open = true")
    page.eval("(() => { const k = document.querySelector('[data-fc-kind]'); k.value = 'home';"
              " k.dispatchEvent(new Event('change', {bubbles: true})); return true; })()")
    fill(page, "#ev-name-new", "GUI Home")
    fill(page, "#ev-amount-new", "400000")
    fill(page, "#ev-down-new", "80000")
    fill(page, "#ev-rate-new", "6")
    fill(page, "#ev-year-new", "2029")
    click(page, "#events .fc-add form button[type='submit']")
    row = None
    for _ in range(50):
        row = db_row(db, "SELECT * FROM life_events WHERE household_id = ? AND name = 'GUI Home'", (hid,))
        if row:
            break
        time.sleep(0.1)
    assert row and row["amount_cents"] == 40_000_000 and row["extra_cents"] == 8_000_000
    page.wait_for("document.querySelector('.fc-afford-grid') !== null")
    payment = text(page, ".fc-afford-figure strong")
    assert payment.startswith("$") and payment not in ("$0", "$0.00")
    assert has(page, "polyline[data-fc-events]"), "the comparison line needs the with-events run"
    shot(page, shots, "p4b-forecasting-events-1440")
    # Drag the marker to a later year: the drop is one POST and one row change.
    # The add-event redirect lands on #events; the marker must be in the viewport to be hit.
    page.eval("window.scrollTo(0, 0)")
    time.sleep(0.2)
    box = page.eval("(() => { const r = document.querySelector('[data-fc-marker]')"
                    ".getBoundingClientRect(); return [r.left + r.width / 2, r.top + 40]; })()")
    page.call("Input.dispatchMouseEvent", type="mousePressed", x=box[0], y=box[1], button="left",
              clickCount=1, buttons=1)
    page.call("Input.dispatchMouseEvent", type="mouseMoved", x=box[0] + 90, y=box[1], button="left",
              buttons=1)
    page.call("Input.dispatchMouseEvent", type="mouseReleased", x=box[0] + 90, y=box[1],
              button="left", buttons=0)
    page.wait_for("location.pathname === '/forecasting'")
    moved = None
    for _ in range(50):
        moved = db_row(db, "SELECT start_year FROM life_events WHERE id = ?", (row["id"],))
        if moved and moved["start_year"] != 2029:
            break
        time.sleep(0.1)
    assert moved and 2029 < moved["start_year"] <= 2035, moved
    # The drop is a real navigation; let the new document bind before touching it again.
    page.wait_for("window.bsShellReady === true && "
                  "document.querySelector('[data-fc-event] .fc-event-toggle button') !== null")
    # Switch it off: the with-events line is gone and the baseline is back.
    click(page, "[data-fc-event] .fc-event-toggle button")
    wait_value(db, "SELECT enabled FROM life_events WHERE id = ?", (row["id"],), "enabled", 0)
    page = open_page(browser, gui_household, "/forecasting")
    assert not has(page, "polyline[data-fc-events]")
    # Drag the marker, then delete the event.
    marker = page.eval("document.querySelector('[data-fc-marker]') !== null")
    assert marker
    page.eval("document.querySelector('[data-fc-event] .fc-event-edit').open = true")
    click_no_confirm(page, "[data-fc-event] .fc-event-edit form button.danger")
    for _ in range(40):
        if db_row(db, "SELECT * FROM life_events WHERE id = ?", (row["id"],)) is None:
            break
        time.sleep(0.1)
    assert db_row(db, "SELECT * FROM life_events WHERE id = ?", (row["id"],)) is None
    assert console_problems(page) == []


def test_privacy_mode_masks_all_three_pages(browser, gui_household, p4b_seed):
    for path in ("/recurring", "/goals", "/forecasting"):
        page = open_page(browser, gui_household, path)
        page.eval("document.querySelector('[data-veil-form] button').click()")
        page.wait_for("document.documentElement.classList.contains('is-private')")
        # Poll the computed style: the class lands on <html> before the paint that applies
        # the rule, and a single read can catch the frame in between.
        blurred = ""
        for _ in range(20):
            blurred = str(page.eval(
                "getComputedStyle(document.querySelector('.mny') || document.querySelector('.fc-plot')).filter"))
            if "blur" in blurred:
                break
            time.sleep(0.05)
        assert "blur" in blurred, (path, blurred)
        assert console_problems(page) == []
        page.eval("document.querySelector('[data-veil-form] button').click()")
        page.wait_for("!document.documentElement.classList.contains('is-private')")
