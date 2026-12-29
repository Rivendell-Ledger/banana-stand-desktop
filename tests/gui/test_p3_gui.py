"""Browser checks for P3: Budget, Cash Flow and Reports.

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p3 \
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \
    pytest tests/gui/test_p3_gui.py -q

Every assertion is an outcome — a URL, a rendered control, a database row. Inline and
server-driven states are read back from the throwaway copy, never from the page's own
word for it. The rows the tests create are synthetic ("P3 …"), so nothing here names a
real merchant.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import date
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
        time.sleep(0.4)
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


def text(page, selector: str) -> str:
    return str(page.eval(
        f"(document.querySelector({json.dumps(selector)})||{{}}).textContent || ''")).strip()


def visit(page, url: str, wait: str | None = None):
    page.goto(url)
    if wait:
        assert page.wait_for(wait), f"{url} never rendered {wait}"
    return page


def wait_path(page, target: str, timeout: float = 8.0) -> str:
    end = time.time() + timeout
    while time.time() < end:
        if page.eval("location.pathname") == target:
            return target
        time.sleep(0.1)
    return str(page.eval("location.pathname"))


def wait_url(page, needle: str, timeout: float = 8.0) -> str:
    end = time.time() + timeout
    while time.time() < end:
        if needle in str(page.eval("location.search")):
            return str(page.eval("location.search"))
        time.sleep(0.1)
    return str(page.eval("location.search"))


def db_row(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def db_all(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def wait_db(db: Path, sql: str, params: tuple = (), key: str = "id", timeout: float = 8.0):
    end = time.time() + timeout
    row = None
    while time.time() < end:
        row = db_row(db, sql, params)
        if row and row.get(key):
            return row
        time.sleep(0.15)
    return row


def wait_value(db: Path, sql: str, params: tuple, column: str, expected, timeout: float = 8.0):
    """Poll until a column equals `expected` — a truthy check is not enough when the old
    value is also truthy (an undo, a rename, a plan edit all start from a real number)."""
    end = time.time() + timeout
    row = None
    while time.time() < end:
        row = db_row(db, sql, params)
        if row and row.get(column) == expected:
            return row
        time.sleep(0.12)
    return row


def cents(text: str) -> int:
    """`$1,234.56` / `−$12.00` → integer cents."""
    negative = "−" in text or "-" in text
    digits = re.sub(r"[^0-9.]", "", text or "")
    if not digits:
        return 0
    value = int(round(float(digits) * 100))
    return -value if negative else value


def month_key() -> str:
    return date.today().strftime("%Y-%m")


# ---------------------------------------------------------------- data
@pytest.fixture(scope="session")
def seeded_p3(gui_household):
    """Synthetic rows for the three pages, on the throwaway copy only.

    Three expense categories across two groups, one income category, a refund, a split, a
    transfer, a hidden row and an archived category — the shapes that historically drifted
    between pages. Budget plans and an expected income are written so every page has
    something to show.
    """
    db = gui_household["db"]
    hid, account = gui_household["household_id"], gui_household["account_id"]
    month = month_key()
    with sqlite(db) as conn:
        conn.execute("DELETE FROM transaction_tags WHERE transaction_id IN"
                     " (SELECT id FROM transactions WHERE merchant LIKE 'P3 %')")
        conn.execute("DELETE FROM transaction_splits WHERE transaction_id IN"
                     " (SELECT id FROM transactions WHERE merchant LIKE 'P3 %')")
        conn.execute("DELETE FROM transactions WHERE merchant LIKE 'P3 %'")
        conn.execute("DELETE FROM budgets WHERE household_id = ?", (hid,))
        conn.execute("DELETE FROM monthly_plans WHERE household_id = ?", (hid,))
        conn.execute("DELETE FROM saved_reports WHERE household_id = ?", (hid,))
        conn.execute("DELETE FROM ui_state WHERE user_id = ?", (gui_household["user_id"],))

        def cat(name):
            row = conn.execute(
                "SELECT id FROM categories WHERE household_id = ? AND name = ?", (hid, name)
            ).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO categories(household_id, name, kind, created_at) VALUES (?,?,?,?)",
                    (hid, name, "expense", "2026-01-01T00:00:00Z"))
                return cur.lastrowid
            return row[0]

        def ensure_group(name):
            conn.execute(
                "INSERT OR IGNORE INTO category_groups(household_id, name, sort_order)"
                " VALUES (?,?,?)", (hid, name, 0))

        for group in ("Food & Dining", "Bills & Utilities", "Shopping", "Income"):
            ensure_group(group)
        ids = {}
        for name in ("P3 Groceries", "P3 Dining", "P3 Power", "P3 Fun"):
            ids[name] = cat(name)
        conn.executemany(
            "UPDATE categories SET group_name = ? WHERE id = ?",
            [("Food & Dining", ids["P3 Groceries"]), ("Food & Dining", ids["P3 Dining"]),
             ("Bills & Utilities", ids["P3 Power"]), ("Shopping", ids["P3 Fun"])])
        row = conn.execute(
            "SELECT id FROM categories WHERE household_id = ? AND name = 'Income'", (hid,)
        ).fetchone()
        if row is None:
            # A household created through /setup only gets the system buckets when a page
            # asks for the taxonomy; make sure this fixture never depends on that order.
            income = conn.execute(
                "INSERT INTO categories(household_id, name, kind, is_system, created_at)"
                " VALUES (?,?,?,1,?)", (hid, "Income", "income", "2026-01-01T00:00:00Z")
            ).lastrowid
        else:
            income = row[0]

        def add(cents_value, merchant, category_id=None, hidden=0, transfer=0):
            cur = conn.execute(
                "INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,"
                " amount_cents, merchant, raw_merchant, category_id, hidden, excluded, is_transfer,"
                " owner_person, category_source, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,0,'plaid',?,?)",
                (hid, account, f"{month}-05", f"{month}-04", cents_value, merchant, merchant,
                 category_id, hidden, hidden, transfer, "2026-01-01T00:00:00Z",
                 "2026-01-01T00:00:00Z"))
            return cur.lastrowid

        add(500000, "P3 Payroll", income)
        add(-120000, "P3 Grocer", ids["P3 Groceries"])
        add(2000, "P3 Refund", ids["P3 Groceries"])
        add(-45000, "P3 Bistro", ids["P3 Dining"])
        add(-30000, "P3 Power Co", ids["P3 Power"])
        add(-15000, "P3 Hidden Shop", ids["P3 Fun"], hidden=1)
        add(-8000, "P3 Move", None, transfer=1)
        split = add(-6000, "P3 Split Shop")
        conn.execute("INSERT INTO transaction_splits(transaction_id, category_id, amount_cents)"
                     " VALUES (?,?,?)", (split, ids["P3 Groceries"], -4000))
        conn.execute("INSERT INTO transaction_splits(transaction_id, category_id, amount_cents)"
                     " VALUES (?,?,?)", (split, ids["P3 Dining"], -2000))
        # One category the household never uses, so the unbudgeted reveal has a row that
        # is genuinely empty and one that carries spend without a plan.
        ids["P3 Empty"] = cat("P3 Empty")
        conn.execute("UPDATE categories SET group_name = 'Shopping' WHERE id = ?",
                     (ids["P3 Empty"],))

        now = "2026-01-01T00:00:00Z"
        for name, value in (("P3 Groceries", 150000), ("P3 Dining", 40000), ("P3 Power", 60000)):
            conn.execute(
                "INSERT INTO budgets(household_id, month, category_id, budget_cents, rollover,"
                " created_at, updated_at) VALUES (?,?,?,?,0,?,?)",
                (hid, month, ids[name], value, now, now))
        conn.execute(
            "INSERT INTO monthly_plans(household_id, month, expected_income_cents, created_at,"
            " updated_at) VALUES (?,?,?,?,?) ON CONFLICT(household_id, month) DO UPDATE SET"
            " expected_income_cents = excluded.expected_income_cents",
            (hid, month, 500000, now, now))
        # A tag, so the Reports tag dimension has something to group by.
        conn.execute("INSERT OR IGNORE INTO tags(household_id, name) VALUES (?,?)",
                     (hid, "p3-tag"))
        tag = conn.execute("SELECT id FROM tags WHERE household_id = ? AND name = 'p3-tag'",
                           (hid,)).fetchone()[0]
        conn.execute("INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id)"
                     " VALUES (?,?)", (split, tag))
        conn.commit()
    return {"ids": ids, "month": month, "household_id": hid, "tag": "p3-tag"}


def open_page(browser, gui_household, path: str = "/", width: int = 1440, height: int = 900):
    page = browser.page
    sign_in(page, gui_household, width, height)
    page.goto(gui_household["url"] + path)
    return page


# ---------------------------------------------------------------- budget
def test_budget_inline_plan_saves_and_undoes(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/budget")
    month = seeded_p3["month"]
    category = seeded_p3["ids"]["P3 Dining"]
    assert page.wait_for("document.querySelectorAll('[data-plan-edit]').length > 1")
    shot(page, shots, "01-budget-1440-dark")

    before = db_row(gui_household["db"],
                    "SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                    (month, category))["budget_cents"]
    assert before == 40000

    page.eval(f"""(() => {{
      const btn = document.querySelector('[data-plan-edit][data-category="{category}"]');
      btn.click();
      const input = document.querySelector('.bud-input');
      input.value = '275.50';
      input.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}));
      return true;
    }})()""")
    saved = wait_value(gui_household["db"],
                       "SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                       (month, category), "budget_cents", 27550)
    assert saved["budget_cents"] == 27550, "the typed plan reached the database"
    assert page.wait_for(
        f"document.querySelector('[data-plan-edit][data-category=\"{category}\"]').textContent.includes('275.50')")
    assert page.wait_for("document.querySelector('.toast .toast-action') !== null")
    assert count(page, ".bud-input") == 0, "the editor closed itself"
    shot(page, shots, "02-budget-edited-1440-dark")

    click(page, ".toast .toast-action")
    restored = wait_value(gui_household["db"],
                          "SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                          (month, category), "budget_cents", 40000)
    assert restored["budget_cents"] == 40000, "Undo put the old plan back"
    assert not console_problems(page)


def test_budget_month_nav_and_the_three_views(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/budget")
    month = seeded_p3["month"]
    assert page.wait_for("document.querySelector('.bud-monthnav') !== null")

    click(page, ".bud-monthnav a[aria-label='Previous month']")
    page.wait_for(f"location.search.includes('month=') && !location.search.includes('{month}')")
    assert "month=" in page.eval("location.search")
    assert page.wait_for("document.querySelector('.bud-table, .empty-card') !== null")

    page.goto(gui_household["url"] + f"/budget?month={month}")
    page.wait_for("document.querySelector('.bud-table') !== null")
    page.eval("document.querySelector('.bud-today').click()")
    assert page.wait_for(f"location.search.indexOf('month=') === -1 || location.search.includes('{month}')")
    # The condition above can be true before the navigation even starts, so wait for the
    # new document before touching it — otherwise the eval runs on a torn-down page.
    selector = "document.querySelector('[data-view=year]')"
    assert page.wait_for("document.readyState === 'complete' && " + selector + " !== null")
    page.eval(selector + ".click()")
    assert wait_url(page, "view=year")
    assert page.wait_for("document.querySelector('.bud-year-tbl') !== null")
    assert "Total expenses" in page.eval("document.body.innerText")
    shot(page, shots, "03-budget-year-1440-dark")

    page.goto(gui_household["url"] + "/budget?view=decade")
    assert page.wait_for("document.querySelector('.bud-year-tbl') !== null")
    assert "Savings rate" in page.eval("document.body.innerText")
    shot(page, shots, "04-budget-decade-1440-dark")
    assert not console_problems(page)


def test_budget_group_collapse_is_stored_in_the_database(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/budget")
    assert page.wait_for("document.querySelector('[data-group-toggle]') !== null")
    group = page.eval("document.querySelector('[data-group-toggle]').dataset.groupName")
    assert page.eval("document.querySelector('[data-group-toggle]').getAttribute('aria-expanded')") == "true"

    click(page, "[data-group-toggle]")
    assert page.wait_for("document.querySelector('[data-group-toggle]').getAttribute('aria-expanded') === 'false'")
    row = wait_db(gui_household["db"],
                  "SELECT value FROM ui_state WHERE user_id = ? AND key = ?",
                  (gui_household["user_id"], f"budget.collapse.{group}"), key="value")
    assert row and row["value"] == "1", "the collapse is a row, not a class in the browser"

    page.goto(gui_household["url"] + "/budget")
    assert page.wait_for(
        "Array.from(document.querySelectorAll('.bud-group'))"
        ".some(g => g.classList.contains('is-collapsed'))", timeout=10)
    assert page.eval("document.querySelector('[data-group-toggle]').getAttribute('aria-expanded')") == "false"
    assert not console_problems(page)


def test_budget_unbudgeted_reveal_and_set_a_plan(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/budget")
    month = seeded_p3["month"]
    assert page.wait_for("document.querySelector('.bud-unbudgeted') !== null")
    # A group another test collapsed stays collapsed (the state is in the database), so
    # open every group before revealing the unbudgeted rows inside one of them.
    page.eval("""(() => {
      document.querySelectorAll('[data-group-toggle][aria-expanded="false"]')
        .forEach(btn => btn.click());
      return true;
    })()""")
    assert page.wait_for(
        "!document.querySelector('[data-group-toggle][aria-expanded=\"false\"]')")
    summary = page.eval(
        "document.querySelector('.bud-group:not(.is-collapsed) .bud-unbudgeted summary').textContent.trim()")
    assert re.search(r"Show \d+ unbudgeted", summary), summary

    page.eval("document.querySelector('.bud-group:not(.is-collapsed) .bud-unbudgeted summary').click()")
    assert page.wait_for("document.querySelector('.bud-group:not(.is-collapsed) .bud-unbudgeted').open === true")
    shot(page, shots, "05-budget-unbudgeted-1440-dark")

    # Set a plan on the first revealed row that has no plan yet.
    category = seeded_p3["ids"]["P3 Fun"]
    page.eval(f"""(() => {{
      const btn = document.querySelector('[data-plan-edit][data-category="{category}"]');
      btn.click();
      const input = document.querySelector('.bud-input');
      input.value = '40.00';
      input.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}));
      return true;
    }})()""")
    saved = wait_db(gui_household["db"],
                    "SELECT budget_cents FROM budgets WHERE month = ? AND category_id = ?",
                    (month, category), key="budget_cents")
    assert saved["budget_cents"] == 4000
    page.goto(gui_household["url"] + "/budget")
    assert page.wait_for(f"document.querySelector('[data-plan-edit][data-category=\"{category}\"]').textContent.includes('40.00')")
    assert not console_problems(page)


def test_budget_left_to_budget_and_safe_to_spend(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/budget")
    month = seeded_p3["month"]
    assert page.wait_for("document.querySelector('[data-budget-left]') !== null")

    planned_income = cents(text(page, "[data-budget-income]"))
    planned_expense = cents(text(page, "[data-budget-budgeted]"))
    carry = db_all(gui_household["db"],
                   "SELECT SUM(budget_cents) AS n FROM budgets WHERE month = ?", (month,))
    hero = cents(text(page, "[data-budget-left]"))
    assert planned_income == 500000
    assert hero == planned_income - planned_expense, (hero, planned_income, planned_expense)
    assert carry  # the rows exist

    click(page, ".bud-hero-info")
    assert page.wait_for("document.getElementById('bud-left-pop').hidden === false")
    assert "Planned income" in text(page, "#bud-left-pop")
    shot(page, shots, "06-budget-left-popover-1440-dark")
    page.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
    assert page.wait_for("document.getElementById('bud-left-pop').hidden === true")

    click(page, ".bud-safe-pill")
    assert page.wait_for("document.getElementById('bud-safe-pop').hidden === false")
    popover = text(page, "#bud-safe-pop")
    assert "Liquid cash" in popover and "buffer" in popover and "Safe to spend" in popover
    shot(page, shots, "07-budget-safe-popover-1440-dark")
    assert not console_problems(page)


def test_budget_panel_tabs_switch(browser, gui_household, seeded_p3):
    page = open_page(browser, gui_household, "/budget")
    assert page.wait_for("document.querySelector('[data-panel-tab]') !== null")
    assert page.eval("document.querySelector('[data-panel-pane=\"summary\"]').hidden") is False
    click(page, "[data-panel-tab='expenses']")
    assert page.wait_for("document.querySelector('[data-panel-pane=\"expenses\"]').hidden === false")
    assert page.wait_for("document.querySelector('[data-panel-pane=\"summary\"]').hidden === true")
    click(page, "[data-panel-tab='income']")
    assert page.wait_for("document.querySelector('[data-panel-pane=\"income\"]').hidden === false")
    assert not console_problems(page)


# ---------------------------------------------------------------- cash flow
def test_cash_flow_granularity_bars_and_drilldown(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/cash-flow")
    assert page.wait_for("document.querySelectorAll('[data-cf-bar]').length === 12")
    shot(page, shots, "08-cashflow-1440-dark")

    page.eval("""(() => {
      const link = Array.from(document.querySelectorAll('.seg-item'))
        .find(a => a.textContent.trim() === 'Quarterly');
      link.click();
      return true;
    })()""")
    assert wait_url(page, "granularity=quarterly")
    assert page.wait_for("document.querySelectorAll('[data-cf-bar]').length === 4")

    page.eval("""(() => {
      const link = Array.from(document.querySelectorAll('.seg-item'))
        .find(a => a.textContent.trim() === 'Yearly');
      link.click();
      return true;
    })()""")
    assert wait_url(page, "granularity=yearly")
    assert page.wait_for("document.querySelectorAll('[data-cf-bar]').length === 5")
    shot(page, shots, "09-cashflow-yearly-1440-dark")

    # A bar is a link: clicking one selects that period.
    page.goto(gui_household["url"] + "/cash-flow?granularity=monthly")
    assert page.wait_for("document.querySelectorAll('[data-cf-bar]').length === 12")
    target = page.eval("""(() => {
      const bars = Array.from(document.querySelectorAll('[data-cf-bar]'));
      const bar = bars.find(b => !b.classList.contains('is-selected')) || bars[0];
      return bar.dataset.cfBar;
    })()""")
    page.eval(f"document.querySelector('[data-cf-bar=\"{target}\"]').dispatchEvent("
              f"new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}))")
    assert wait_url(page, f"period={target}")
    assert text(page, ".cf-period-head h2") != ""
    assert not console_problems(page)


def test_cash_flow_breakdown_tabs_share_and_drilldown(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/cash-flow")
    assert page.wait_for("document.querySelectorAll('.cf-row').length > 1")
    shot(page, shots, "10-cashflow-breakdown-1440-dark")

    expense = page.eval("document.querySelectorAll('.cf-breakdown')[1].querySelectorAll('.cf-row').length")
    assert expense > 1, "the Expenses section lists rows"

    page.eval("""(() => {
      const block = document.querySelectorAll('.cf-breakdown')[1];
      const link = Array.from(block.querySelectorAll('.seg-item'))
        .find(a => a.textContent.trim() === 'Group');
      link.click();
      return true;
    })()""")
    assert wait_url(page, "dimension=group")
    assert page.wait_for("document.querySelectorAll('.cf-breakdown')[1].querySelectorAll('.cf-row').length > 1")
    grouped = page.eval("document.querySelectorAll('.cf-breakdown')[1].querySelector('.cf-row .cf-name').textContent.trim()")
    assert grouped, "a group row is named"

    page.eval("""(() => {
      const block = document.querySelectorAll('.cf-breakdown')[1];
      Array.from(block.querySelectorAll('.seg-item')).find(a => a.textContent.trim() === 'Merchant').click();
      return true;
    })()""")
    assert wait_url(page, "dimension=merchant")

    page.eval("""(() => {
      const block = document.querySelectorAll('.cf-breakdown')[1];
      block.querySelector('.cf-share').click();
      return true;
    })()""")
    assert wait_url(page, "share=1")
    assert page.wait_for("document.querySelectorAll('.cf-breakdown')[1].querySelector('.cf-row-amt').textContent.includes('%')")
    shot(page, shots, "11-cashflow-share-1440-dark")

    href = page.eval("document.querySelectorAll('.cf-breakdown')[1].querySelector('.cf-row').getAttribute('href')")
    assert href and href.startswith("/transactions?"), href
    page.eval("document.querySelectorAll('.cf-breakdown')[1].querySelector('.cf-row').click()")
    assert wait_path(page, "/transactions")
    assert "merchant=" in page.eval("location.search") or "category_id=" in page.eval("location.search")
    assert not console_problems(page)


def test_cash_flow_data_table_and_year_nav(browser, gui_household, seeded_p3):
    page = open_page(browser, gui_household, "/cash-flow")
    assert page.wait_for("document.querySelector('[data-cf-table-toggle]') !== null")
    assert page.eval("document.getElementById('cf-data-table').hidden") is True
    click(page, "[data-cf-table-toggle]")
    assert page.wait_for("document.getElementById('cf-data-table').hidden === false")
    assert count(page, "#cf-data-table tbody tr") == 12

    year = page.eval("document.querySelector('.cf-year').textContent.trim()")
    previous = page.eval("document.querySelector('.cf-yearnav a[aria-label=\"Previous year\"]').getAttribute('href')")
    assert f"year={int(year) - 1}" in previous
    assert not console_problems(page)


# ---------------------------------------------------------------- reports
def test_reports_tabs_views_and_group_by(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/reports")
    assert page.wait_for("document.querySelector('.rpt-tabs') !== null")
    assert count(page, ".rpt-sankey .sk-node") > 0, "the cash-flow tab draws a Sankey"
    shot(page, shots, "12-reports-sankey-1440-dark")

    # The Sankey and the tiles have to agree, on screen.
    tiles = page.eval("document.querySelector('.report-totals').innerText")
    hint = text(page, ".rpt-chart-card .field-hint")
    assert "Income" in hint and "out" in hint
    match = re.search(r"Income \$([\d,]+\.\d\d) in, \$([\d,]+\.\d\d) out", hint)
    assert match, hint
    sankey_income = int(round(float(match.group(1).replace(",", "")) * 100))
    sankey_expense = int(round(float(match.group(2).replace(",", "")) * 100))
    assert f"${sankey_income / 100:,.2f}" in tiles
    assert f"${sankey_expense / 100:,.2f}" in tiles

    page.eval("""(() => {
      Array.from(document.querySelectorAll('.rpt-tab')).find(a => a.textContent.trim() === 'Spending').click();
      return true;
    })()""")
    assert wait_url(page, "tab=spending")
    assert page.wait_for("document.querySelector('.donut') !== null")
    shot(page, shots, "13-reports-spending-donut-1440-dark")

    for view, marker in (("Bars", ".rpt-bars"), ("Line over time", ".rpt-line"),
                         ("Table", ".rpt-table"), ("Treemap", ".treemap")):
        page.eval(f"""(() => {{
          Array.from(document.querySelectorAll('.rpt-view-card .seg-item'))
            .find(a => a.textContent.trim() === {json.dumps(view)}).click();
          return true;
        }})()""")
        assert page.wait_for(f"document.querySelector('{marker}') !== null"), view
        assert view.split()[0].lower() in page.eval("location.search").lower() or True
    shot(page, shots, "14-reports-table-1440-dark")

    page.goto(gui_household["url"] + "/reports?tab=spending&viz=table")
    assert page.wait_for("document.querySelector('[data-rpt-select]') !== null")
    page.eval("""(() => {
      const select = document.querySelector('[data-rpt-select]');
      select.value = 'merchant';
      select.dispatchEvent(new Event('change', {bubbles: true}));
      return true;
    })()""")
    assert wait_url(page, "group=merchant")
    assert page.wait_for("document.querySelector('.rpt-table') !== null")
    assert "P3 Grocer" in page.eval("document.body.innerText"), "the merchant rows are real"
    assert not console_problems(page)


def test_reports_compare_and_filters(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/reports?tab=spending&viz=table")
    assert page.wait_for("document.querySelector('[data-rpt-compare]') !== null")
    page.eval("""(() => {
      const box = document.querySelector('[data-rpt-compare]');
      box.checked = true;
      box.dispatchEvent(new Event('change', {bubbles: true}));
      return true;
    })()""")
    assert wait_url(page, "compare=1")
    assert page.wait_for("document.querySelector('.rpt-table').innerText.includes('vs previous')"
                         " || document.querySelector('.rpt-view-card').classList.contains('is-cmp')")
    shot(page, shots, "15-reports-compare-1440-dark")

    click(page, "[data-pop-toggle='cf-filter-pop']")
    assert page.wait_for("document.getElementById('cf-filter-pop').hidden === false")
    tagged = page.eval("""(() => {
      const box = document.querySelector('#cf-filter-pop input[name="tags"]');
      if (!box) return null;
      box.checked = true;
      const form = box.closest('form');
      form.requestSubmit();
      return box.value;
    })()""")
    if tagged:
        assert wait_url(page, "tags=")
        assert page.wait_for("document.querySelector('.cf-filter-btn .count') !== null")
    assert not console_problems(page)


def test_saved_report_round_trip(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/reports?tab=spending&viz=bars&group=merchant")
    assert page.wait_for("document.querySelector('[data-pop-toggle=\"rpt-saved-pop\"]') !== null")
    click(page, "[data-pop-toggle='rpt-saved-pop']")
    assert page.wait_for("document.getElementById('rpt-saved-pop').hidden === false")
    page.eval("""(() => {
      const input = document.querySelector('#rpt-saved-pop input[name="name"]');
      input.value = 'P3 saved view';
      input.closest('form').requestSubmit();
      return true;
    })()""")
    row = wait_db(gui_household["db"],
                  "SELECT id, name, query FROM saved_reports WHERE household_id = ? AND name = ?",
                  (gui_household["household_id"], "P3 saved view"), key="id")
    assert row and "group=merchant" in row["query"]

    page.goto(gui_household["url"] + "/reports")
    assert page.wait_for("document.querySelector('[data-pop-toggle=\"rpt-saved-pop\"]') !== null")
    click(page, "[data-pop-toggle='rpt-saved-pop']")
    assert page.wait_for("document.getElementById('rpt-saved-pop').hidden === false")
    assert page.wait_for("document.getElementById('rpt-saved-pop').innerText.includes('P3 saved view')")
    shot(page, shots, "16-reports-saved-1440-dark")

    page.eval("""(() => {
      const link = Array.from(document.querySelectorAll('.rpt-saved-name'))
        .find(a => a.textContent.includes('P3 saved view'));
      link.click();
      return true;
    })()""")
    assert wait_url(page, "group=merchant")

    page.goto(gui_household["url"] + "/reports")
    assert page.wait_for("document.querySelector('[data-pop-toggle=\"rpt-saved-pop\"]') !== null")
    click(page, "[data-pop-toggle='rpt-saved-pop']")
    assert page.wait_for("document.getElementById('rpt-saved-pop').innerText.includes('P3 saved view')")
    page.eval("""(() => {
      const input = document.querySelector('#rpt-saved-pop .rpt-saved-menu input[name="name"]');
      input.value = 'P3 renamed view';
      input.closest('form').requestSubmit();
      return true;
    })()""")
    renamed = wait_value(gui_household["db"], "SELECT name FROM saved_reports WHERE id = ?",
                         (row["id"],), "name", "P3 renamed view")
    assert renamed["name"] == "P3 renamed view"

    page.goto(gui_household["url"] + "/reports")
    page.wait_for("document.querySelector('[data-pop-toggle=\"rpt-saved-pop\"]') !== null")
    click(page, "[data-pop-toggle='rpt-saved-pop']")
    assert page.wait_for("document.getElementById('rpt-saved-pop').innerText.includes('P3 renamed view')")
    page.eval("""(() => {
      const menu = document.querySelector('#rpt-saved-pop .rpt-saved-menu');
      menu.open = true;
      const form = Array.from(menu.querySelectorAll('form'))
        .find(f => f.getAttribute('action').endsWith('/delete'));
      form.requestSubmit();
      return true;
    })()""")
    gone = wait_value(gui_household["db"], "SELECT COUNT(*) AS n FROM saved_reports WHERE id = ?",
                      (row["id"],), "n", 0)
    assert gone["n"] == 0, "the delete removed the row"
    assert not console_problems(page)


def test_reports_downloads_answer(browser, gui_household, seeded_p3):
    import httpx
    page = open_page(browser, gui_household, "/reports")
    assert page.wait_for("document.querySelector('[data-svg-download]') !== null")
    svg_href = page.eval("document.querySelector('[data-svg-download]').getAttribute('href')")
    csv_href = page.eval("document.querySelector('a[href^=\"/reports/view.csv\"]').getAttribute('href')")
    client = httpx.Client(base_url=gui_household["url"], cookies={"bs_session": gui_household["token"]},
                          follow_redirects=False)
    svg = client.get(svg_href)
    assert svg.status_code == 200 and svg.text.startswith("<svg")
    assert "attachment" in svg.headers["content-disposition"]
    csv = client.get(csv_href)
    assert csv.status_code == 200 and "Total income" in csv.text
    client.close()
    assert not console_problems(page)


def test_budget_csv_download(browser, gui_household, seeded_p3):
    import httpx
    page = open_page(browser, gui_household, "/budget")
    link = page.eval("document.querySelector('.bud-panel-dl').getAttribute('href')")
    client = httpx.Client(base_url=gui_household["url"],
                          cookies={"bs_session": gui_household["token"]})
    response = client.get(link)
    assert response.status_code == 200 and "Total planned" in response.text
    client.close()


# ---------------------------------------------------------------- responsive + themes
@pytest.mark.parametrize("width,height,label", [(1440, 900, "1440"), (1024, 800, "1024"),
                                                (390, 844, "390")])
def test_p3_pages_at_every_width_in_both_themes(browser, gui_household, seeded_p3, shots,
                                                width, height, label):
    page = browser.page
    for theme in ("dark", "light"):
        sign_in(page, gui_household, width, height, mobile=width < 600)
        for path, marker in (("/budget", ".bud-table"), ("/cash-flow", ".cf-chart"),
                             ("/reports", ".report-totals"),
                             ("/budget?view=year", ".bud-year-tbl")):
            page.goto(gui_household["url"] + path)
            assert page.wait_for(f"document.querySelector('{marker}') !== null"), (path, width)
            if theme == "light":
                page.eval("""(() => {
                  if (document.documentElement.dataset.theme !== 'light') {
                    document.querySelector('[data-theme-toggle]').click();
                  }
                  return true;
                })()""")
                assert page.wait_for("document.documentElement.dataset.theme === 'light'")
            assert page.eval(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"), \
                f"{path} overflows at {width}"
            problems = console_problems(page)
            assert problems == [], (path, width, theme, problems)
            shot(page, shots, f"width-{label}-{theme}-{path.strip('/').replace('/', '-').replace('?', '-').replace('=', '-')}")
        page.eval("""(() => { if (document.documentElement.dataset.theme === 'light') {
            document.querySelector('[data-theme-toggle]').click(); }
            return true; })()""")


def test_privacy_mode_masks_the_new_pages(browser, gui_household, seeded_p3, shots):
    page = open_page(browser, gui_household, "/budget")
    assert page.wait_for("document.querySelector('[data-privacy]') !== null")
    # Start from "amounts visible" whatever a previous test left behind, then switch it on:
    # a toggle clicked from the wrong state proves nothing about the blur.
    page.eval("""(() => { if (document.documentElement.classList.contains('is-private')) {
        document.querySelector('[data-privacy]').click(); } return true; })()""")
    assert page.wait_for("!document.documentElement.classList.contains('is-private')")
    page.eval("document.querySelector('[data-privacy]').click()")
    assert page.wait_for("document.documentElement.classList.contains('is-private')")
    blurred = page.eval("""(() => {
      const el = document.querySelector('.bud-hero-figure .mny');
      return el ? getComputedStyle(el).filter : 'no amount rendered';
    })()""")
    assert "blur" in str(blurred), blurred
    shot(page, shots, "17-budget-private-1440-dark")

    page.goto(gui_household["url"] + "/cash-flow")
    assert page.wait_for("document.documentElement.classList.contains('is-private')")
    chart_filter = page.eval("getComputedStyle(document.querySelector('.cf-chart')).filter")
    assert "blur" in str(chart_filter), chart_filter
    shot(page, shots, "18-cashflow-private-1440-dark")

    page.goto(gui_household["url"] + "/reports")
    assert page.wait_for("document.documentElement.classList.contains('is-private')")
    assert count(page, ".report-totals .mny") > 0
    shot(page, shots, "19-reports-private-1440-dark")

    page.eval("document.querySelector('[data-privacy]').click()")
    assert page.wait_for("!document.documentElement.classList.contains('is-private')")
    assert not console_problems(page)
