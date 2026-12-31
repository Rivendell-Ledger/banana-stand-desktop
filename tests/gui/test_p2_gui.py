"""Browser checks for the P2 transactions workspace.

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p2 \\
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    pytest tests/gui/test_p2_gui.py -q

Every assertion is an outcome — a URL, a rendered class, a database row — and the rows
the tests use are synthetic ("GUI …"), never the household's own merchants.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from conftest import sign_in, sqlite

try:
    from cdp import chrome_path
except ImportError:  # pragma: no cover - conftest puts the driver on sys.path
    chrome_path = lambda: None  # noqa: E731

GUI_ENABLED = bool(chrome_path()) and (not os.environ.get("CI") or os.environ.get("BANANA_GUI") == "1")
pytestmark = pytest.mark.skipif(
    not GUI_ENABLED,
    reason="no browser run here (install Chromium, or set BANANA_GUI=1 in CI)")

PREFIX = "GUI "


@pytest.fixture(scope="session")
def shots():
    target = os.environ.get("BANANA_GUI_SHOTS")
    if not target:
        return None
    path = Path(target)
    path.mkdir(parents=True, exist_ok=True)
    return path


def shot(page, shots, name: str):
    """Capture after the frame settles — a screenshot taken mid-transition reads as a
    transparency bug that the DOM does not have."""
    if shots is not None:
        time.sleep(0.35)
        page.screenshot(shots / f"{name}.png")


def console_problems(page) -> list[str]:
    page.flush()
    problems = [e for e in page.console_errors() if "favicon" not in e.lower()]
    page.clear_errors()
    return problems


def has(page, selector: str) -> bool:
    return bool(page.eval(f"document.querySelector({json.dumps(selector)}) !== null"))


def click(page, selector: str):
    assert has(page, selector), f"nothing to click for {selector}"
    page.eval(f"document.querySelector({json.dumps(selector)}).click()")


def count(page, selector: str) -> int:
    return int(page.eval(f"document.querySelectorAll({json.dumps(selector)}).length") or 0)


def wait_for(page, expression: str, timeout: float = 8.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if page.eval(expression):
            return True
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {expression}")


def db_row(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def wait_db(db: Path, sql: str, params: tuple = (), key: str = "id", timeout: float = 8.0):
    """Poll the copy until the row's `key` is truthy — the click's outcome, not a sleep."""
    end = time.time() + timeout
    row = None
    while time.time() < end:
        row = db_row(db, sql, params)
        if row and row.get(key):
            return row
        time.sleep(0.15)
    return row


def db_all(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


@pytest.fixture(scope="session")
def seeded(gui_household):
    """Synthetic rows the browser tests can name without touching a real merchant."""
    db = gui_household["db"]
    hid, account = gui_household["household_id"], gui_household["account_id"]
    with sqlite(db) as conn:
        conn.execute("DELETE FROM transaction_tags WHERE transaction_id IN"
                     " (SELECT id FROM transactions WHERE merchant LIKE 'GUI %')")
        conn.execute("DELETE FROM transactions WHERE merchant LIKE 'GUI %'")
        conn.execute("DELETE FROM merchants WHERE household_id = ? AND name LIKE 'GUI %'", (hid,))
        conn.execute("DELETE FROM tags WHERE name = 'gui-tag'")
        today = conn.execute("SELECT date('now','localtime')").fetchone()[0]
        rows = [
            ("GUI Book Nook", -1234, today, 0, 0),
            ("GUI Bistro", -2500, today, 0, 0),
            ("GUI Pending Cafe", -999, today, 1, 0),
            ("GUI Payroll", 250000, today, 0, 0),
            ("GUI Hardware", -4200, today, 0, 1),
        ]
        for merchant, cents, day, pending, hidden in rows:
            cur = conn.execute(
                "INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,"
                " is_pending, hidden, excluded, category_source, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,'plaid',?,?)",
                (hid, account, day, cents, merchant, pending, hidden, hidden,
                 "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
            conn.execute(
                "INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (hid, merchant, merchant.lower(), merchant[0], "2026-01-01T00:00:00Z",
                 "2026-01-01T00:00:00Z"))
            merchant_id = conn.execute("SELECT id FROM merchants WHERE household_id = ? AND name = ?",
                                       (hid, merchant)).fetchone()[0]
            conn.execute("UPDATE transactions SET merchant_id = ? WHERE id = ?",
                         (merchant_id, cur.lastrowid))
        conn.execute("INSERT OR IGNORE INTO tags(household_id, name, color) VALUES (?,?,?)",
                     (hid, "gui-filter", "#3f9d6a"))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = 'gui-filter'").fetchone()[0]
        for txn_id in [r[0] for r in conn.execute(
                "SELECT id FROM transactions WHERE merchant LIKE 'GUI %'").fetchall()]:
            conn.execute("INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)",
                         (txn_id, tag_id))
        conn.commit()
        ids = {r["merchant"]: r["id"] for r in conn.execute(
            "SELECT id, merchant FROM transactions WHERE merchant LIKE 'GUI %'")}
    return {**gui_household, "ids": ids}


def open_ledger(page, household, query: str = "?range=all"):
    page.goto(household["url"] + "/transactions" + query)
    wait_for(page, "document.querySelector('[data-tx-list]') !== null")


# ---------------------------------------------------------------- layout
def test_transactions_layout_three_widths_two_themes(browser, seeded, shots):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded)
    problems = console_problems(page)
    assert not problems, problems
    assert count(page, "[data-txn-row]") >= 4
    assert count(page, ".tx-day") >= 1
    assert has(page, "[data-summary-panel]")
    assert has(page, ".tx-toolbar")
    assert page.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    shot(page, shots, "01-transactions-1440-dark")

    click(page, "[data-theme-toggle]")
    time.sleep(0.3)
    assert page.eval("document.documentElement.getAttribute('data-theme')") == "light"
    shot(page, shots, "02-transactions-1440-light")
    click(page, "[data-theme-toggle]")
    time.sleep(0.2)

    for width, height, mobile, name in ((1024, 900, False, "03-transactions-1024-dark"),
                                        (390, 844, True, "04-transactions-390-dark")):
        page.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                  deviceScaleFactor=1, mobile=mobile)
        page.call("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5)
        page.call("Network.setCookie", name="bs_session", value=seeded["token"],
                  url=seeded["url"] + "/", path="/", httpOnly=True)
        open_ledger(page, seeded)
        assert console_problems(page) == []
        assert page.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), width
        shot(page, shots, name)
        if mobile:
            page.call("Emulation.setDeviceMetricsOverride", width=1440, height=900,
                      deviceScaleFactor=1, mobile=False)
            page.call("Emulation.setTouchEmulationEnabled", enabled=False, maxTouchPoints=1)
            page.call("Network.setCookie", name="bs_session", value=seeded["token"],
                      url=seeded["url"] + "/", path="/", httpOnly=True)


def test_phone_summary_card_and_filter_dialog_fit(browser, seeded, shots):
    """390px: the Summary is a card at the TOP of the list, and the Filters dialog fits.

    Both were reported from a phone. The toggle looked dead because the panel rendered after
    the whole list (and `display: grid` beat `[hidden]`, so closing it changed nothing); the
    dialog ran past the bottom of the screen with its footer drawn across the list.
    """
    page = browser.page
    sign_in(page, seeded, 390, 844, mobile=True)
    open_ledger(page, seeded)
    assert page.eval("getComputedStyle(document.querySelector('[data-summary-panel]')).display") == "none", \
        "the summary is closed by default on a phone"
    assert page.eval("document.querySelector('[data-summary-toggle]').getAttribute('href')").endswith("summary=1"), \
        "the button must ask for the panel to open"
    shot(page, shots, "06-transactions-390-summary-closed")

    open_ledger(page, seeded, "?range=all&summary=1")
    geo = page.eval("""(() => {
      const p = document.querySelector('[data-summary-panel]').getBoundingClientRect();
      const l = document.querySelector('[data-tx-list]').getBoundingClientRect();
      return {display: getComputedStyle(document.querySelector('[data-summary-panel]')).display,
              top: p.top, bottom: p.bottom, width: p.width, listTop: l.top};
    })()""")
    assert geo["display"] != "none"
    assert geo["top"] < geo["listTop"], "the card sits above the transactions"
    assert geo["width"] >= 300, "full-width card, not a narrow column"
    shot(page, shots, "07-transactions-390-summary-open")

    open_ledger(page, seeded, "?range=all&summary=0")
    assert page.eval("getComputedStyle(document.querySelector('[data-summary-panel]')).display") == "none"

    # The dialog: fits the viewport, its list scrolls, the footer stays on screen.
    page.call("Emulation.setDeviceMetricsOverride", width=390, height=700, deviceScaleFactor=1, mobile=True)
    page.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    page.call("Network.setCookie", name="bs_session", value=seeded["token"],
              url=seeded["url"] + "/", path="/", httpOnly=True)
    open_ledger(page, seeded)
    click(page, "[data-fx-toggle]")
    wait_for(page, "getComputedStyle(document.querySelector('.fx-pop')).display !== 'none'")
    box = page.eval("""(() => {
      const p = document.querySelector('.fx-pop').getBoundingClientRect();
      const f = document.querySelector('.fx-foot').getBoundingClientRect();
      const pane = document.querySelector('.fx-pane:not([hidden])');
      pane.scrollTop = 99999;
      return {bottom: p.bottom, foot: f.bottom, vh: innerHeight,
              scrolls: pane.scrollHeight > pane.clientHeight, scrolled: pane.scrollTop > 0,
              overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth};
    })()""")
    assert box["bottom"] <= box["vh"] + 0.5, f"dialog runs off the screen: {box}"
    assert box["foot"] <= box["vh"] + 0.5, f"footer is off the screen: {box}"
    assert box["scrolls"] and box["scrolled"], f"the list does not scroll: {box}"
    assert box["overflowX"] == 0, box
    shot(page, shots, "08-transactions-390-filters")

    page.call("Emulation.setDeviceMetricsOverride", width=1440, height=900,
              deviceScaleFactor=1, mobile=False)
    page.call("Emulation.setTouchEmulationEnabled", enabled=False, maxTouchPoints=1)
    page.call("Network.setCookie", name="bs_session", value=seeded["token"],
              url=seeded["url"] + "/", path="/", httpOnly=True)


def test_summary_panel_equals_the_ledger_and_the_canvas(browser, seeded, shots):
    """One filter, one set of numbers: the panel, the rows and the day headers agree."""
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    page.goto(seeded["url"] + "/transactions?range=all&tags=gui-filter")
    wait_for(page, "document.querySelector('[data-tx-list]') !== null")

    truth = db_row(seeded["db"], """SELECT
        COALESCE(SUM(CASE WHEN amount_cents > 0 THEN amount_cents ELSE 0 END), 0) AS income,
        COALESCE(SUM(CASE WHEN amount_cents < 0 THEN -amount_cents ELSE 0 END), 0) AS spend,
        0 AS n
        FROM transactions WHERE household_id = ? AND merchant LIKE 'GUI %' AND deleted_at IS NULL
          AND is_transfer = 0 AND excluded = 0 AND is_pending = 0 AND COALESCE(hidden, 0) = 0""",
        (seeded["household_id"],))
    panel = page.eval("""(() => {
      const text = (sel) => document.querySelector(sel).innerText;
      const cents = (s) => Math.round(parseFloat(s.replace(/[^0-9.]/g, '')) * 100);
      return {
        income: cents(text('.stat-in .stat-value')),
        spend: cents(text('.stat-out .stat-value')),
        rows: Number(text('.tx-panel-row.stat .stat-value')),
        spendText: text('.stat-out .stat-value'),
      };
    })()""")
    assert panel["income"] == truth["income"], (panel, truth)
    assert panel["spend"] == truth["spend"], (panel, truth)
    listed = db_row(seeded["db"], "SELECT COUNT(*) AS n FROM transactions WHERE household_id = ?"
                                 " AND merchant LIKE 'GUI %' AND deleted_at IS NULL"
                                 " AND COALESCE(hidden, 0) = 0", (seeded["household_id"],))
    assert panel["rows"] == listed["n"]

    # Each day's header equals the rows under it, on the page as rendered.
    days = page.eval("""(() => {
      const cents = (s) => Math.round(parseFloat(s.replace('\u2212', '-').replace(/[^0-9.\\-]/g, '')) * 100);
      return Array.from(document.querySelectorAll('.tx-day')).map((day) => {
        const head = day.querySelector('.tx-day-total');
        const rows = Array.from(day.querySelectorAll('.tx-amt')).map((el) => cents(el.innerText));
        return {head: head ? cents(head.innerText) : null, sum: rows.reduce((a, b) => a + b, 0)};
      });
    })()""")
    assert days and all(d["head"] == d["sum"] for d in days), days
    assert "% of income" in panel["spendText"]
    shot(page, shots, "05-transactions-summary-1440-dark")


# ---------------------------------------------------------------- drawer
def test_drawer_opens_navigates_reviews_and_hides(browser, seeded, shots):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    book = seeded["ids"]["GUI Book Nook"]
    open_ledger(page, seeded)
    page.eval(f"document.querySelector('[data-txn-row=\"{book}\"]').click()")
    wait_for(page, "location.search.includes('open=')")
    wait_for(page, "document.querySelector('[data-txn-drawer]') !== null")
    assert f"open={book}" in page.eval("location.search")
    assert page.eval("document.querySelector('.tx-d-name').innerText").strip() == "GUI Book Nook"
    assert has(page, "[data-review-btn]")
    assert has(page, "[data-hide-btn]")
    shot(page, shots, "06-drawer-1440-dark")
    click(page, "[data-theme-toggle]")
    time.sleep(0.35)
    shot(page, shots, "06b-drawer-1440-light")
    click(page, "[data-theme-toggle]")
    time.sleep(0.2)

    click(page, "[data-review-btn]")
    reviewed = wait_db(seeded["db"], "SELECT reviewed_at FROM transactions WHERE id = ?", (book,),
                       key="reviewed_at")
    assert reviewed["reviewed_at"]

    # The review click reloads the drawer; let that settle before the next action, and
    # retry once if the click landed while the document was being replaced.
    wait_for(page, "document.readyState === 'complete'")
    wait_for(page, "document.querySelector('[data-hide-btn]') !== null")
    time.sleep(0.4)
    for _ in range(2):
        click(page, "[data-hide-btn]")
        hidden = wait_db(seeded["db"], "SELECT hidden FROM transactions WHERE id = ?", (book,),
                         key="hidden", timeout=4.0)
        if hidden and hidden["hidden"] == 1:
            break
    assert hidden["hidden"] == 1
    both = db_row(seeded["db"], "SELECT hidden, excluded FROM transactions WHERE id = ?", (book,))
    assert (both["hidden"], both["excluded"]) == (1, 1)

    # Put it back so the rest of the run reads a clean ledger.
    page.goto(seeded["url"] + f"/transactions?range=all&open={book}")
    click(page, "[data-hide-btn]")
    end = time.time() + 8
    while time.time() < end:
        if db_row(seeded["db"], "SELECT hidden FROM transactions WHERE id = ?", (book,))["hidden"] == 0:
            break
        time.sleep(0.15)
    assert db_row(seeded["db"], "SELECT hidden FROM transactions WHERE id = ?", (book,))["hidden"] == 0


def test_prev_next_walks_the_current_list(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded)
    order = page.eval("Array.from(document.querySelectorAll('[data-txn-row]')).map(a => a.dataset.txnRow)")
    assert len(order) >= 2
    page.goto(seeded["url"] + f"/transactions?range=all&open={order[0]}")
    wait_for(page, "document.querySelector('[data-txn-drawer]') !== null")
    nxt = page.eval("""(() => {
      const link = Array.from(document.querySelectorAll('#txn-drawer a[aria-label^="Next"]'))[0];
      return link ? link.getAttribute('href') : null;
    })()""")
    assert nxt and f"open={order[1]}" in nxt, (order[:2], nxt)
    page.goto(seeded["url"] + nxt)
    wait_for(page, "document.querySelector('[data-txn-drawer]') !== null")
    assert page.eval("document.querySelector('[data-txn-row]') !== null")


def test_click_to_edit_the_merchant_persists(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    bistro = seeded["ids"]["GUI Bistro"]
    page.goto(seeded["url"] + f"/transactions?range=all&open={bistro}")
    wait_for(page, "document.querySelector('[data-edit=\"merchant\"]') !== null")
    page.eval("document.querySelector('[data-edit=\"merchant\"]').click()")
    wait_for(page, "document.querySelector('.cell-input') !== null")
    page.eval("document.querySelector('.cell-input').value = 'GUI Bistro Renamed'")
    page.call("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter", windowsVirtualKeyCode=13)
    page.call("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter", windowsVirtualKeyCode=13)
    end = time.time() + 6
    while time.time() < end:
        row = db_row(seeded["db"], "SELECT merchant FROM transactions WHERE id = ?", (bistro,))
        if row and row["merchant"] == "GUI Bistro Renamed":
            break
        time.sleep(0.2)
    assert row["merchant"] == "GUI Bistro Renamed"
    # And the original statement is still there for the drawer.
    assert db_row(seeded["db"], "SELECT merchant_id FROM transactions WHERE id = ?", (bistro,))
    seeded["ids"]["GUI Bistro Renamed"] = bistro


def test_category_select_in_the_drawer_writes_and_logs(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    hardware = seeded["ids"]["GUI Hardware"]
    page.goto(seeded["url"] + f"/transactions?range=all&open={hardware}")
    wait_for(page, "document.querySelector('#d-category') !== null")
    options = page.eval("Array.from(document.querySelectorAll('#d-category option')).map(o => o.value)")
    pick = next((value for value in options if value), None)
    assert pick, options
    page.eval(f"""(() => {{
      const select = document.querySelector('#d-category');
      select.value = {json.dumps(pick)};
      select.dispatchEvent(new Event('change', {{bubbles: true}}));
    }})()""")
    wait_for(page, "document.querySelector('[data-field-status]') &&"
                   " document.querySelector('[data-field-status]').textContent === 'Saved'")
    row = db_row(seeded["db"], "SELECT category_id FROM transactions WHERE id = ?", (hardware,))
    assert str(row["category_id"]) == pick
    page.goto(seeded["url"] + f"/transactions?range=all&open={hardware}")
    assert "Category" in page.eval("document.querySelector('[data-txn-drawer]').innerText")
    assert count(page, ".tx-activity li") >= 1


# ---------------------------------------------------------------- filters
def test_two_pane_filters_apply_and_serialize_into_the_url(browser, seeded, shots):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded)
    click(page, "[data-fx] summary")
    wait_for(page, "document.querySelector('[data-fx]').open === true")
    shot(page, shots, "07-filters-popover-1440-dark")
    # The left pane switches sections, and the tag list is complete (not capped).
    click(page, '[data-fx-tab="tags"]')
    assert page.eval("document.querySelector('[data-fx-pane=\"tags\"]').hidden") is False
    page.eval("""(() => {
      const box = Array.from(document.querySelectorAll('[data-fx-pane="tags"] input[type=checkbox]'))
        .find((input) => input.value === 'gui-filter');
      box.checked = true;
    })()""")
    click(page, "[data-fx-form] button[type=submit]")
    wait_for(page, "location.search.includes('tags=gui-filter')")
    assert "tags=gui-filter" in page.eval("location.search")
    rows = set(page.eval("Array.from(document.querySelectorAll('[data-txn-row]')).map(a => a.dataset.txnRow)"))
    assert str(seeded["ids"]["GUI Book Nook"]) in rows and len(rows) <= 5, rows
    assert page.eval("document.querySelector('[data-fx] summary .count').innerText") == "1"


def test_saved_view_round_trip(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded, "?range=all&q=GUI%20Bistro")
    click(page, "[data-view-menu] summary")
    page.eval("document.querySelector('#view-name').value = 'GUI view'")
    click(page, "[data-view-menu] form[action='/transactions/views'] button[type=submit]")
    wait_for(page, "location.search.includes('saved_view=1')")
    view = db_row(seeded["db"], "SELECT * FROM saved_views WHERE name = 'GUI view'")
    assert view and "q=GUI+Bistro" in view["query"]
    page.goto(seeded["url"] + f"/transactions?view={view['id']}")
    wait_for(page, "location.search.includes('q=GUI')")
    assert "GUI view" in page.eval("document.body.innerText")
    # Clean up so a second run starts fresh.
    with sqlite(seeded["db"]) as conn:
        conn.execute("DELETE FROM saved_views WHERE id = ?", (view["id"],))
        conn.commit()


def test_tabs_and_hidden_rows(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded, "?range=all&tab=pending")
    rows = page.eval("Array.from(document.querySelectorAll('[data-txn-row]')).map(a => a.dataset.txnRow)")
    # The pending tab is the whole ledger's pending set, not just this fixture's: the run
    # may sit on a copy of the household's history, so assert membership, not equality.
    assert str(seeded["ids"]["GUI Pending Cafe"]) in rows, rows
    open_ledger(page, seeded, "?range=all&tab=hidden")
    rows = page.eval("Array.from(document.querySelectorAll('[data-txn-row]')).map(a => a.dataset.txnRow)")
    assert str(seeded["ids"]["GUI Hardware"]) in rows
    open_ledger(page, seeded, "?range=all&tab=review")
    assert page.eval("document.querySelectorAll('[data-txn-row]').length") >= 1


# ---------------------------------------------------------------- bulk edit
def test_bulk_edit_tags_two_rows(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded)
    click(page, "[data-edit-multiple]")
    assert page.eval("document.body.classList.contains('tx-multi')")
    page.eval("""(() => {
      const boxes = Array.from(document.querySelectorAll('.tx-pick'));
      boxes[0].click();
      const range = new MouseEvent('click', {bubbles: true, shiftKey: true});
      boxes[1].dispatchEvent(range);
    })()""")
    wait_for(page, "document.querySelector('[data-bulk-count]').textContent.includes('2 selected')")
    page.eval("""(() => {
      const op = document.querySelector('[data-bulk-op]');
      op.value = 'tag_add';
      op.dispatchEvent(new Event('change', {bubbles: true}));
      const tags = document.querySelector('[name="bulk_tags"]');
      tags.hidden = false; tags.disabled = false; tags.value = 'gui-tag';
    })()""")
    click(page, "[data-bulk-apply]")
    wait_for(page, "location.search.includes('bulk=')")
    tagged = db_all(seeded["db"], "SELECT tt.transaction_id FROM transaction_tags tt"
                                   " JOIN tags g ON g.id = tt.tag_id WHERE g.name = 'gui-tag'")
    assert len(tagged) == 2, tagged
    with sqlite(seeded["db"]) as conn:
        conn.execute("DELETE FROM transaction_tags WHERE tag_id IN (SELECT id FROM tags WHERE name='gui-tag')")
        conn.execute("DELETE FROM tags WHERE name = 'gui-tag'")
        conn.commit()


# ---------------------------------------------------------------- add transaction
def test_add_transaction_from_the_header(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded)
    click(page, '[data-toggle-panel="new-txn"]')
    wait_for(page, "document.querySelector('#new-txn').hidden === false")
    page.eval("""(() => {
      document.querySelector('#qa-merchant').value = 'GUI Fresh Shop';
      document.querySelector('#qa-amount').value = '19.95';
      document.querySelector('#qa-notes').value = 'added in the browser';
    })()""")
    click(page, "#new-txn button[type=submit]")
    wait_for(page, "location.search.includes('added=1')")
    row = db_row(seeded["db"], "SELECT * FROM transactions WHERE merchant = 'GUI Fresh Shop'")
    assert row and row["amount_cents"] == -1995 and row["notes"] == "added in the browser"


# ---------------------------------------------------------------- settings pages
def test_merchant_merge_and_undo_in_settings(browser, seeded, shots):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    page.goto(seeded["url"] + "/settings/merchants")
    assert has(page, ".mg-table")
    assert console_problems(page) == []
    if shots is not None:
        shot(page, shots, "09-merchants-1440-dark")
    with sqlite(seeded["db"]) as conn:
        today = conn.execute("SELECT date('now','localtime')").fetchone()[0]
        for name, cents in (("GUI Merge One", -111), ("GUI Merge Two", -222)):
            conn.execute("INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,"
                         " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                         (seeded["household_id"], name, name.lower(), name[0],
                          "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
            merchant_id = conn.execute("SELECT id FROM merchants WHERE name = ?", (name,)).fetchone()[0]
            conn.execute("INSERT INTO transactions(household_id, account_id, posted_on, amount_cents,"
                         " merchant, merchant_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                         (seeded["household_id"], seeded["account_id"], today, cents, name, merchant_id,
                          "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        conn.commit()
    src = db_row(seeded["db"], "SELECT id FROM merchants WHERE name = 'GUI Merge One'")
    dst = db_row(seeded["db"], "SELECT id FROM merchants WHERE name = 'GUI Merge Two'")
    assert src and dst
    page.eval(f"""(() => {{
      const form = document.querySelector('form[action="/settings/merchants/{src['id']}/merge"]');
      if (form) {{ form.querySelector('[name="to_id"]').value = '{dst['id']}'; form.requestSubmit(); }}
    }})()""")
    if src and "merge=1" not in page.eval("location.search") and not db_row(
            seeded["db"], "SELECT * FROM merchant_merges"):
        # No duplicate pair on this page: post through the page's own form contract.
        page.eval(f"""(() => {{
          const form = document.createElement('form');
          form.method = 'post';
          form.action = '/settings/merchants/{src['id']}/merge';
          const csrf = document.createElement('input'); csrf.name = 'csrf';
          csrf.value = document.querySelector('meta[name="csrf"]').content; form.appendChild(csrf);
          const to = document.createElement('input'); to.name = 'to_id'; to.value = '{dst['id']}';
          form.appendChild(to); document.body.appendChild(form); form.submit();
        }})()""")
        wait_for(page, "location.search.includes('merged=')")
    log = db_row(seeded["db"], "SELECT * FROM merchant_merges ORDER BY id DESC LIMIT 1")
    assert log, "the merge was not recorded"
    page.goto(seeded["url"] + "/settings/merchants")
    click(page, "form[action='/settings/merchants/merge/undo'] button[type=submit]")
    wait_for(page, "location.search.includes('unmerged=')")
    assert db_row(seeded["db"], "SELECT undone_at FROM merchant_merges WHERE id = ?", (log["id"],))["undone_at"]


def test_rule_builder_preview_and_create(browser, seeded, shots):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    page.goto(seeded["url"] + "/settings/rules")
    assert console_problems(page) == []
    shot(page, shots, "08-rules-1440-dark")
    form = page.eval("""(() => {
      const forms = Array.from(document.querySelectorAll('form[data-rule-form]'));
      const form = forms[forms.length - 1];
      form.querySelector('[name="name"]').value = 'GUI rule';
      const fields = form.querySelectorAll('[name="cond_field"]');
      fields[0].value = 'merchant';
      form.querySelectorAll('[name="cond_op"]')[0].value = 'contains';
      form.querySelectorAll('[name="cond_value"]')[0].value = 'GUI Bistro';
      const acts = form.querySelectorAll('[name="act_type"]');
      acts[0].value = 'tag';
      acts[0].dispatchEvent(new Event('change', {bubbles: true}));
      form.querySelectorAll('[name="act_text"]')[0].value = 'gui-rule-tag';
      form.querySelector('[name="apply_to"]').value = 'all';
      return true;
    })()""")
    assert form
    page.eval("""(() => {
      const forms = Array.from(document.querySelectorAll('form[data-rule-form]'));
      forms[forms.length - 1].querySelector('[data-rule-preview]').click();
    })()""")
    wait_for(page, """(() => {
      const nodes = document.querySelectorAll('[data-preview-count]');
      return nodes.length && nodes[nodes.length - 1].textContent.includes('Would change');
    })()""")
    page.eval("""(() => {
      const forms = Array.from(document.querySelectorAll('form[data-rule-form]'));
      forms[forms.length - 1].requestSubmit();
    })()""")
    wait_for(page, "location.search.includes('created=')")
    rule = db_row(seeded["db"], "SELECT * FROM category_rules WHERE name = 'GUI rule'")
    assert rule and "gui-rule-tag" in (rule["actions_json"] or "")
    page.goto(seeded["url"] + "/settings/rules")
    click(page, f"form[action='/settings/rules/{rule['id']}/apply'] button[type=submit]")
    wait_for(page, "location.search.includes('applied=')")
    assert db_row(seeded["db"], "SELECT COUNT(*) AS n FROM transaction_tags tt JOIN tags g"
                                " ON g.id = tt.tag_id WHERE g.name = 'gui-rule-tag'")["n"] >= 1
    with sqlite(seeded["db"]) as conn:
        conn.execute("DELETE FROM transaction_tags WHERE tag_id IN"
                     " (SELECT id FROM tags WHERE name = 'gui-rule-tag')")
        conn.execute("DELETE FROM tags WHERE name = 'gui-rule-tag'")
        conn.execute("DELETE FROM category_rules WHERE name = 'GUI rule'")
        conn.commit()


def test_tags_page_create_and_colour(browser, seeded, shots):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    page.goto(seeded["url"] + "/settings/tags")
    assert console_problems(page) == []
    if shots is not None:
        shot(page, shots, "10-tags-1440-dark")
    page.eval("""(() => {
      document.querySelector('#tg-name').value = 'gui-colour';
      document.querySelector('#tg-color').value = '#3f9d6a';
    })()""")
    click(page, "form[action='/settings/tags'] button[type=submit]")
    wait_for(page, "location.search.includes('saved=1')")
    tag = db_row(seeded["db"], "SELECT * FROM tags WHERE name = 'gui-colour'")
    assert tag and tag["color"] == "#3f9d6a"
    with sqlite(seeded["db"]) as conn:
        conn.execute("DELETE FROM tags WHERE name = 'gui-colour'")
        conn.commit()


# ---------------------------------------------------------------- keyboard
def test_keyboard_shortcuts_move_and_review(browser, seeded):
    page = browser.page
    sign_in(page, seeded, 1440, 900)
    open_ledger(page, seeded)
    page.eval("document.body.focus()")
    key = lambda k, code: (page.call("Input.dispatchKeyEvent", type="keyDown", key=k, code=code,
                                     windowsVirtualKeyCode=ord(k.upper()) if len(k) == 1 else 0),
                           page.call("Input.dispatchKeyEvent", type="keyUp", key=k, code=code))
    key("j", "KeyJ")
    key("j", "KeyJ")
    focused = page.eval("document.activeElement && document.activeElement.dataset.txnRow")
    assert focused, "j did not move focus to a row"
    key("Enter", "Enter")
    wait_for(page, "location.search.includes('open=')")
    wait_for(page, "document.querySelector('[data-review-btn]') !== null")
    time.sleep(0.4)
    key("r", "KeyR")
    reviewed = wait_db(seeded["db"], "SELECT reviewed_at FROM transactions WHERE id = ?",
                       (focused,), key="reviewed_at")
    assert reviewed["reviewed_at"]
    # The review reloads the drawer in place; navigate afresh so the next keypress is
    # dispatched to a settled document rather than one being replaced.
    open_ledger(page, seeded)
    wait_for(page, "document.querySelector('.tx-help-card') !== null")
    page.eval("document.body.focus()")
    key("?", "Slash")
    assert page.eval("document.querySelector('.tx-help-card').open === true")
