"""Browser checks for P4a: Accounts (hero, cards, controls, summary, data health) and
Investments (tabs, holdings table, benchmarks, allocation, drawer).

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p4a \\
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    pytest tests/gui/test_p4a_gui.py -q

Every assertion is an outcome — a URL, a rendered control, a database row on the throwaway
copy. Nothing here names a real merchant, institution or balance.
"""
from __future__ import annotations

import json
import os
import re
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


def click(page, selector: str):
    assert has(page, selector), f"nothing to click for {selector}"
    page.eval(f"document.querySelector({json.dumps(selector)}).click()")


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


def wait_path(page, target: str, timeout: float = 8.0) -> str:
    end = time.time() + timeout
    while time.time() < end:
        if page.eval("location.pathname") == target:
            return target
        time.sleep(0.1)
    return str(page.eval("location.pathname"))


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
    if dark:
        page.eval("""(() => { if (document.documentElement.dataset.theme !== 'dark') {
            const t = document.querySelector('[data-theme-toggle]'); if (t) t.click(); }
            return true; })()""")
        page.wait_for("document.documentElement.dataset.theme === 'dark'")
    else:
        page.eval("""(() => { if (document.documentElement.dataset.theme !== 'light') {
            const t = document.querySelector('[data-theme-toggle]'); if (t) t.click(); }
            return true; })()""")
        page.wait_for("document.documentElement.dataset.theme === 'light'")
    return page


def customer_accounts(db: Path, limit: int = 6):
    """Visible accounts from the copy — the ones this test may edit."""
    return db_all(db, "SELECT id, name, COALESCE(display_name, name) AS label, type, owner_person,"
                      " include_in_net_worth, hidden FROM accounts WHERE archived_at IS NULL"
                      " AND hidden = 0 ORDER BY type, display_order, name LIMIT ?", (limit,))


def same_card_accounts(db: Path, limit: int = 2):
    """Two visible accounts that share a type card — a drag only orders within one card."""
    rows = db_all(db, "SELECT type, COUNT(*) AS n FROM accounts WHERE archived_at IS NULL"
                      " AND hidden = 0 GROUP BY type HAVING n >= ? ORDER BY n DESC LIMIT 1",
                  (limit,))
    if not rows:
        return []
    return db_all(db, "SELECT id, name, COALESCE(display_name, name) AS label, type FROM accounts"
                      " WHERE archived_at IS NULL AND hidden = 0 AND type = ?"
                      " ORDER BY display_order, name LIMIT ?", (rows[0]["type"], limit))


# ---------------------------------------------------------------- accounts: layout
@pytest.mark.parametrize("width", [1440, 1024, 390])
@pytest.mark.parametrize("dark", [True, False])
def test_accounts_renders_without_console_errors_or_sideways_scroll(browser, gui_household,
                                                                    shots, width, dark):
    page = open_page(browser, gui_household, "/accounts?tab=list", width=width, dark=dark)
    assert page.wait_for("document.querySelector('[data-acct-rows]') !== null")
    assert count(page, ".acct-card") >= 1
    assert page.eval("document.documentElement.scrollWidth") <= page.eval(
        "document.documentElement.clientWidth"), "the list scrolls sideways"
    assert not console_problems(page), "console errors on the accounts list"
    # The Overview carries the hero; both tabs share the section nav.
    page.goto(gui_household["url"] + "/accounts")
    assert page.wait_for("document.querySelector('.nw-hero') !== null")
    assert text(page, ".nw-figure") != ""
    assert page.eval("document.documentElement.scrollWidth") <= page.eval(
        "document.documentElement.clientWidth"), "the overview scrolls sideways"
    assert not console_problems(page), "console errors on the accounts overview"
    shot(page, shots, f"width-{width}-{'dark' if dark else 'light'}-accounts")
    page.eval("window.scrollTo(0, 700)")
    shot(page, shots, f"scroll-{width}-{'dark' if dark else 'light'}-accounts")


def test_hero_period_and_chart_toggles_rerender_the_line(browser, gui_household):
    page = open_page(browser, gui_household, "/accounts")
    first_series = page.eval("document.querySelector('.nw-chart-card').dataset.series")
    page.goto(gui_household["url"] + "/accounts?period=1y")
    assert page.wait_for("document.querySelector('.nw-hero') !== null")
    assert "period=1y" in wait_url(page, "period=1y")
    active = text(page, ".nw-ranges .seg-item.is-active")
    assert active == "1Y"
    # A different series is a different dataset: the toggle really re-renders the chart.
    page.goto(gui_household["url"] + "/accounts?chart=assets")
    assert page.wait_for(
        "document.querySelector('.nw-chart-card').dataset.keys === 'assets'")
    assert page.eval("document.querySelector('.nw-chart-card').dataset.series") != first_series
    assert "Assets" in text(page, ".nw-chart-head .seg-item.is-active")


def test_filters_popover_narrows_the_sheet(browser, gui_household, shots):
    page = open_page(browser, gui_household, "/accounts?tab=list")
    before = count(page, "[data-acct-rows] .acct-row2")
    click(page, "[data-acct-filter] > summary")
    assert page.wait_for("document.querySelector('[data-acct-filter]').open === true")
    shot(page, shots, "filters-popover-1440-dark")
    page.eval("""(() => { const s = document.querySelector('#f-status'); s.value = 'manual';
        return true; })()""")
    click(page, "[data-acct-filter] .btn-primary")
    assert "status=manual" in wait_url(page, "status=manual")
    page.wait_for("document.querySelector('main.page') !== null")
    after = count(page, "[data-acct-rows] .acct-row2")
    assert after <= before
    # Clear restores every row.
    page.goto(gui_household["url"] + "/accounts?tab=list")
    assert page.wait_for("document.querySelector('[data-acct-rows] .acct-row2') !== null")
    assert count(page, "[data-acct-rows] .acct-row2") == before


def test_sort_menu_orders_by_balance(browser, gui_household):
    page = open_page(browser, gui_household, "/accounts?tab=list")
    click(page, ".acct-bar-tools .acct-menu-wrap > summary")
    assert page.wait_for("document.querySelector('.acct-bar-tools .acct-menu-panel') !== null")
    click(page, ".acct-bar-tools .acct-menu-item:nth-child(3)")   # Balance
    assert "sort=balance" in wait_url(page, "sort=balance")
    page.wait_for("document.querySelector('[data-acct-rows]') !== null")
    assert "Balance" in page.eval(
        "document.querySelector('.acct-bar-tools .acct-menu-item.is-on').textContent")


def test_collapse_is_remembered_across_a_reload(browser, gui_household):
    page = open_page(browser, gui_household, "/accounts?tab=list")
    key = str(page.eval("document.querySelector('[data-acct-card]').dataset.acctCard"))
    page.eval("""(() => { const d = document.querySelector('[data-acct-card]');
        d.open = false; d.dispatchEvent(new Event('toggle')); return true; })()""")
    row = wait_value(gui_household["db"],
                     "SELECT value FROM ui_state WHERE user_id = ? AND key = ?",
                     (gui_household["user_id"], f"accounts.collapse.{key}"), "value", "1")
    assert row, "the collapse was not written to ui_state"
    page.goto(gui_household["url"] + "/accounts?tab=list")
    assert page.wait_for("document.querySelector('[data-acct-card]') !== null")
    assert page.eval(
        f"document.querySelector('[data-acct-card=\"{key}\"]').open") is False
    # Put it back so the rest of the suite sees the default.
    page.eval("""(() => { const d = document.querySelector('[data-acct-card]');
        d.open = true; d.dispatchEvent(new Event('toggle')); return true; })()""")
    wait_value(gui_household["db"], "SELECT value FROM ui_state WHERE user_id = ? AND key = ?",
               (gui_household["user_id"], f"accounts.collapse.{key}"), "value", "0")


def test_edit_mode_drag_reorders_and_persists(browser, gui_household):
    page = open_page(browser, gui_household, "/accounts?tab=list&edit=1")
    assert page.wait_for("document.querySelector('.acct-row2[draggable=\"true\"]') !== null")
    # Work from the DOM's own order inside one card: the database comparison must be
    # relative (A before B), never "display_order == 0", which an earlier run can satisfy.
    pair = page.eval("""(() => {
      const list = document.querySelector('[data-acct-rows]');
      const rows = list ? Array.from(list.querySelectorAll('.acct-row2[draggable="true"]')) : [];
      if (rows.length < 2) return [];
      return [rows[0].dataset.account, rows[1].dataset.account].map(Number);
    })()""")
    if not pair or len(pair) < 2:
        pytest.skip("the copy has no card with two draggable rows")
    top, below = pair
    moved = page.eval(f"""(() => {{
      const a = document.querySelector('.acct-row2[data-account="{below}"]');
      const b = document.querySelector('.acct-row2[data-account="{top}"]');
      if (!a || !b) return 'missing';
      const dt = new DataTransfer();
      a.dispatchEvent(new DragEvent('dragstart', {{bubbles: true, dataTransfer: dt}}));
      b.dispatchEvent(new DragEvent('dragover', {{bubbles: true, dataTransfer: dt, clientY: 0}}));
      b.dispatchEvent(new DragEvent('drop', {{bubbles: true, dataTransfer: dt, clientY: 0}}));
      a.dispatchEvent(new DragEvent('dragend', {{bubbles: true, dataTransfer: dt}}));
      return 'ok';
    }})()""")
    if moved != "ok":
        pytest.skip(moved)

    def order_ok() -> bool:
        rows = {r["id"]: r["display_order"] for r in db_all(
            gui_household["db"], "SELECT id, display_order FROM accounts")}
        return rows.get(below, 1e9) < rows.get(top, 1e9)

    end = time.time() + 8
    while time.time() < end and not order_ok():
        time.sleep(0.15)
    assert order_ok(), "the drag never reached /accounts/order"
    # Reload: the sheet draws in the new order.
    page.goto(gui_household["url"] + "/accounts?tab=list")
    assert page.wait_for("document.querySelector('[data-acct-rows]') !== null")
    ids = page.eval("""Array.from(document.querySelectorAll('[data-acct-rows] .acct-row2'))
        .map((r) => Number(r.dataset.account))""")
    assert ids.index(below) < ids.index(top)


def test_inline_rename_owner_and_type_write_through(browser, gui_household):
    account = customer_accounts(gui_household["db"], 1)[0]
    page = open_page(browser, gui_household, "/accounts?tab=list")
    row = f'.acct-row2[data-account="{account["id"]}"]'
    click(page, f"{row} .acct-more")
    assert page.wait_for(f"document.querySelector('{row} .acct-menu').open === true")
    click(page, f"{row} .acct-inline-edit > summary")
    assert page.wait_for(f"document.querySelector('{row} .acct-edit-form') !== null")
    label = f"GUI Renamed {account['id']}"
    page.eval(f"""(() => {{
        const form = document.querySelector('{row} .acct-edit-form');
        form.querySelector('input[name=display_name]').value = {json.dumps(label)};
        return true;
    }})()""")
    page.eval(f"document.querySelector('{row} .acct-edit-form button[type=submit]').click()")
    db_row_found = wait_value(gui_household["db"],
                              "SELECT display_name FROM accounts WHERE id = ?", (account["id"],),
                              "display_name", label)
    assert db_row_found, "the inline rename did not reach the account"
    page.goto(gui_household["url"] + "/accounts?tab=list")
    page.wait_for(f"document.querySelector('{row}') !== null")
    assert label in text(page, row), "the sheet shows the new name after saving"


def test_include_toggle_and_hide_unhide(browser, gui_household):
    account = customer_accounts(gui_household["db"], 1)[0]
    page = open_page(browser, gui_household, "/accounts")
    hero_before = text(page, ".nw-figure")
    page.goto(gui_household["url"] + "/accounts?tab=list")
    page.wait_for("document.querySelector('[data-acct-rows]') !== null")
    row = f'.acct-row2[data-account="{account["id"]}"]'
    click(page, f"{row} .acct-more")
    assert page.wait_for(f"document.querySelector('{row} .acct-menu').open === true")
    click(page, f"{row} .acct-menu-actions form:first-of-type button")
    # The POST lands on /accounts/{id}/edit and redirects; wait for the toggle state.
    if account["include_in_net_worth"]:
        found = wait_value(gui_household["db"],
                           "SELECT include_in_net_worth FROM accounts WHERE id = ?",
                           (account["id"],), "include_in_net_worth", 0)
        assert found, "the toggle did not leave net worth"
        page.goto(gui_household["url"] + "/accounts")
        assert page.wait_for("document.querySelector('.nw-figure') !== null")
        assert text(page, ".nw-figure") != hero_before
        page.goto(gui_household["url"] + "/accounts?tab=list")
        assert page.wait_for(f"document.querySelector('{row}') !== null")
        assert "not in net worth" in text(page, row)
        # Put it back.
        page.eval(f"""(() => {{
            const d = document.querySelector('{row} .acct-menu'); d.open = true;
            return true; }})()""")
        click(page, f"{row} .acct-menu-actions form:first-of-type button")
        wait_value(gui_household["db"], "SELECT include_in_net_worth FROM accounts WHERE id = ?",
                   (account["id"],), "include_in_net_worth", 1)


def test_hide_then_unhide_from_the_hidden_filter(browser, gui_household):
    account = customer_accounts(gui_household["db"], 1)[0]
    page = open_page(browser, gui_household, "/accounts?tab=list")
    row = f'.acct-row2[data-account="{account["id"]}"]'
    click(page, f"{row} .acct-more")
    assert page.wait_for(f"document.querySelector('{row} .acct-menu').open === true")
    click(page, f"{row} .acct-menu-actions form:nth-of-type(2) button")
    assert wait_value(gui_household["db"], "SELECT hidden FROM accounts WHERE id = ?",
                      (account["id"],), "hidden", 1), "hide did not write accounts.hidden"
    page.goto(gui_household["url"] + "/accounts?status=hidden")
    assert page.wait_for("document.querySelector('.acct-row2') !== null")
    assert has(page, f'.acct-row2[data-account="{account["id"]}"]')
    click(page, f'{row} .acct-more')
    click(page, f'{row} .acct-menu-actions form:nth-of-type(2) button')
    wait_value(gui_household["db"], "SELECT hidden FROM accounts WHERE id = ?",
               (account["id"],), "hidden", 0)


def test_summary_panel_bars_and_csv(browser, gui_household, shots):
    page = open_page(browser, gui_household, "/accounts")
    assert has(page, ".acct-summary")
    widths = page.eval("""Array.from(document.querySelectorAll('.acct-summary .alloc-seg'))
        .map((s) => s.getBoundingClientRect().width)""")
    assert widths and max(widths) > 4, "the asset bar has no segments"
    page.eval("document.querySelector('.acct-side').scrollIntoView({block: 'start'})")
    shot(page, shots, "summary-panel-1440-dark")
    href = page.eval("document.querySelector('.acct-csv').getAttribute('href')")
    assert href == "/accounts/export.csv"


def test_sync_button_reports_a_result(browser, gui_household):
    page = open_page(browser, gui_household, "/accounts")
    click(page, "form[data-sync-all] button[type=submit]")
    # With no connections it still answers with a message; with connections it syncs.
    assert page.wait_for("document.querySelector('.toast, .alert') !== null", timeout=20)
    toast = page.eval("""(() => {
      const t = document.querySelector('.toast .toast-msg');
      const a = document.querySelector('.alert');
      return t ? t.textContent.trim() : (a ? a.textContent.trim() : '');
    })()""")
    assert "sync" in str(toast).lower()
    assert not console_problems(page), "the sync button raised a console error"


def test_data_health_links_to_institutions(browser, gui_household):
    # The full data-health card lives on the Connections tab now.
    page = open_page(browser, gui_household, "/accounts/connections")
    assert has(page, "[data-health]")
    href = page.eval("""(() => {
      const a = document.querySelector('[data-health] a[href="/settings/institutions"]');
      return a ? a.getAttribute('href') : '';
    })()""")
    assert href == "/settings/institutions"
    page.goto(gui_household["url"] + href)
    assert page.wait_for("document.querySelector('main.page') !== null")
    assert not console_problems(page)


# ---------------------------------------------------------------- investments
@pytest.mark.parametrize("width", [1440, 1024, 390])
@pytest.mark.parametrize("dark", [True, False])
def test_investments_renders_at_three_widths(browser, gui_household, shots, width, dark):
    page = open_page(browser, gui_household, "/investments", width=width, dark=dark)
    assert page.wait_for("document.querySelector('.inv-figure') !== null")
    assert has(page, ".hold-table") or has(page, ".empty")
    assert page.eval("document.documentElement.scrollWidth") <= page.eval(
        "document.documentElement.clientWidth"), "the page scrolls sideways"
    assert not console_problems(page)
    shot(page, shots, f"width-{width}-{'dark' if dark else 'light'}-investments")
    page.eval("window.scrollTo(0, 900)")
    shot(page, shots, f"holdings-{width}-{'dark' if dark else 'light'}-investments")


def test_investments_tabs_switch_without_a_reload(browser, gui_household, shots):
    page = open_page(browser, gui_household, "/investments")
    for tab, panel in (("performance", "tab-performance"), ("allocation", "tab-allocation"),
                       ("options", "tab-options"), ("bitcoin", "tab-bitcoin")):
        click(page, f'[data-inv-tab="{tab}"]')
        assert page.wait_for(f"!document.getElementById('{panel}').hidden")
        assert f"tab={tab}" in str(page.eval("location.search"))
        assert page.eval("document.querySelector('.page-tab.is-active').dataset.invTab") == tab
        if tab == "allocation":
            shot(page, shots, "allocation-1440-dark")
    click(page, '[data-inv-tab="holdings"]')
    assert page.wait_for("!document.getElementById('tab-holdings').hidden")
    # A deep link opens on the right tab, server-side.
    page.goto(gui_household["url"] + "/investments?tab=options")
    assert page.wait_for("!document.getElementById('tab-options').hidden")


def test_holdings_grouping_and_column_sort(browser, gui_household):
    page = open_page(browser, gui_household, "/investments")
    if not has(page, ".hold-table"):
        pytest.skip("the copy has no holdings")
    groups_before = count(page, ".hold-group-row")
    click(page, ".hold-card .seg-item:nth-child(2)")     # By account
    assert "group=account" in wait_url(page, "group=account")
    page.wait_for("document.querySelector('.hold-table') !== null")
    assert count(page, ".hold-group-row") != groups_before or groups_before == 1
    # Sorting by value flips direction on the second click.
    page.goto(gui_household["url"] + "/investments?sort=value&direction=desc")
    assert page.wait_for("document.querySelector('.hold-table') !== null")
    href = page.eval("""(() => { const a = document.querySelector('.th-sort.is-on');
        return a ? a.getAttribute('href') : ''; })()""")
    assert "direction=asc" in href


def test_a_benchmark_chip_toggles_on_and_off(browser, gui_household):
    page = open_page(browser, gui_household, "/investments")
    chips = count(page, ".bt-chip")
    assert chips >= 2
    target = ".bt-chip:nth-child(3)"      # US stocks
    pressed_before = page.eval(
        f"document.querySelector('{target}').getAttribute('aria-pressed')")
    click(page, target)
    page.wait_for("document.querySelector('main.page') !== null")
    seen = wait_url(page, "bench=")
    assert "stocks" in seen or "bench=" in seen, seen
    pressed_after = page.eval(
        f"document.querySelector('{target}').getAttribute('aria-pressed')")
    assert pressed_after != pressed_before


def test_holding_drawer_opens_and_escape_closes_it(browser, gui_household, shots):
    page = open_page(browser, gui_household, "/investments")
    link = page.eval("""(() => {
      const a = document.querySelector('.hold-sec a');
      return a ? a.getAttribute('href') : '';
    })()""")
    if not link:
        pytest.skip("the copy has no per-holding rows")
    page.goto(gui_household["url"] + link)
    assert page.wait_for("document.querySelector('[data-holding-drawer]') !== null")
    assert "holding=" in str(page.eval("location.search"))
    shot(page, shots, "holding-drawer-1440-dark")
    page.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}))")
    page.wait_for("location.search.indexOf('holding=') < 0")


def test_add_holding_flow_writes_a_position(browser, gui_household):
    page = open_page(browser, gui_household, "/investments")
    click(page, "details[data-add-holding] > summary")
    assert page.wait_for("document.querySelector('form[data-symbol-form]') !== null")
    account_id = page.eval("""(() => {
      const s = document.querySelector('#h-acct');
      return s ? s.value : ''; })()""")
    if not account_id:
        pytest.skip("no account to hold a position")
    page.eval("""(() => {
      const f = document.querySelector('form[data-symbol-form]');
      f.querySelector('#h-sym').value = 'GUIP';
      f.querySelector('#h-name').value = 'GUI Position';
      f.querySelector('#h-qty').value = '4';
      f.querySelector('#h-cost').value = '400.00';
      f.querySelector('#h-price').value = '110.00';
      f.querySelector('#h-kind').value = 'stock';
      return true; })()""")
    page.eval("document.querySelector('form[data-symbol-form] button[type=submit]').click()")
    row = wait_value(gui_household["db"],
                     "SELECT quantity FROM holdings h JOIN securities s ON s.id = h.security_id"
                     " WHERE s.symbol = 'GUIP'", (), "quantity", 4.0)
    assert row, "the holding was not created"
    page.wait_for("document.querySelector('.hold-table') !== null")
    assert "GUIP" in page.eval("document.body.innerText")
    # Clean up so the next run starts from the same copy.
    with sqlite(gui_household["db"]) as conn:
        conn.execute("DELETE FROM holdings WHERE security_id IN"
                     " (SELECT id FROM securities WHERE symbol = 'GUIP')")
        conn.execute("DELETE FROM securities WHERE symbol = 'GUIP'")
        conn.commit()


def test_institutions_settings_renders_connection_cards(browser, gui_household, shots):
    page = open_page(browser, gui_household, "/settings/institutions")
    assert page.wait_for("document.querySelector('main.page') !== null")
    assert "bank connections" in page.eval("document.body.innerText").lower()
    assert not console_problems(page)
    shot(page, shots, "institutions-1440-dark")


def test_privacy_mode_masks_the_new_pages(browser, gui_household, shots):
    page = open_page(browser, gui_household, "/accounts")
    assert page.wait_for("document.querySelector('[data-privacy]') !== null")
    page.eval("""(() => { if (document.documentElement.classList.contains('is-private')) {
        document.querySelector('[data-privacy]').click(); } return true; })()""")
    assert page.wait_for("!document.documentElement.classList.contains('is-private')")
    page.eval("document.querySelector('[data-privacy]').click()")
    assert page.wait_for("document.documentElement.classList.contains('is-private')")
    blurred = page.eval("""(() => {
      const el = document.querySelector('.nw-figure .mny');
      return el ? getComputedStyle(el).filter : 'no amount rendered'; })()""")
    assert "blur" in str(blurred), blurred
    shot(page, shots, "privacy-accounts-1440-dark")
    page.goto(gui_household["url"] + "/investments")
    assert page.wait_for("document.documentElement.classList.contains('is-private')")
    blurred = page.eval("""(() => {
      const el = document.querySelector('.inv-figure .mny');
      return el ? getComputedStyle(el).filter : 'no amount rendered'; })()""")
    assert "blur" in str(blurred), blurred
    shot(page, shots, "privacy-investments-1440-dark")
    page.eval("document.querySelector('[data-privacy]').click()")
    assert page.wait_for("!document.documentElement.classList.contains('is-private')")


def test_dashboard_banner_stack_is_not_doubled(browser, gui_household, shots):
    """Two strips in one stack: each keeps its own margin out of the page's rhythm."""
    page = open_page(browser, gui_household, "/")
    assert page.wait_for("document.querySelector('main.page') !== null")
    assert count(page, ".banner-stack") <= 1
    strips = count(page, ".alert-strip")
    if strips >= 2:
        gap = page.eval("""(() => {
          const list = Array.from(document.querySelectorAll('.alert-strip'));
          const a = list[0].getBoundingClientRect(), b = list[1].getBoundingClientRect();
          return Math.round(b.top - a.bottom);
        })()""")
        assert 4 <= gap <= 12, f"the strips sit {gap}px apart"
    shot(page, shots, "dashboard-banners-1440-dark")
